# 变更记录：S3 可恢复会话日志（只写 + 影子重建）

日期：2026-12-18

## 一、为什么要改

[解耦计划](2026-12-17-managed-agent-decoupling.md) S3 要求补齐可恢复会话：现有 JIT 上下文只把压缩后的状态写进检查点，缺少逐步、不可抵赖的事件日志，进程在两次检查点之间退出时无法知道哪些副作用已发生、哪些工具调用缺少结果、当前指令读到哪里。S5 同机接管与 S4 沙箱替换都需要一个可重放、可核对、按任务单调编号的日志；当前实现存在以下缺口：

1. 检查点没有会话游标、指令游标、工具/提示版本和快照/预算引用字段，无法判断日志是否被重放到正确位置。
2. 副作用意图、模型请求、可见回复、工具调用分组与结果、步骤提交、暂停和终止等事件没有统一持久化，跨进程无法重建对话与权限/预算状态。
3. 大输出和敏感字段若直接写日志，会破坏最小留存与脱敏约束；收件箱 ACK 若先于持久化，重启后会丢指令。
4. 同一事件重复写入、同事件摘要冲突、撕裂写入、损坏引用和跨项目读取缺少防护；老任务无游标的检查点必须继续按旧恢复路径工作。
5. 影子重建不得触发模型、工具或回执等外部副作用，否则验证过程本身会污染状态。

## 二、怎么改

### 持久化模型与存储

- `super_agent/runtime/context/storage.py`：`SCHEMA_VERSION` 升到 2，新增 `ctx_session_entries` 表，包含版本、任务修订、指派、epoch、轮次、步骤、事件类型、关联 ID、摘要和脱敏后的 payload。写入在与检查点相同的事务内分配任务内单调 `seq`，唯一约束 `(task_id, seq)` 与 `(task_id, event_id)`；重复事件 ID 摘要一致时返回既有 `seq` 并标记 duplicate，摘要不同则抛 `SessionLogConflict`。新增 `append_session_entry`、`session_entries`、`last_session_seq`、`prune_session_entries`。
- 新增 `super_agent/runtime/context/session_log.py`：封装会话日志的写入、读取与脱敏边界，大输出与敏感内容只保存受控引用，不内联原文。
- `super_agent/runtime/context/models.py`：`Checkpoint` 增加 `last_seq`、`assignment`、`epoch`、`tools_version`、`prompt_version` 等字段；旧检查点缺字段时按 legacy 恢复处理，不强制重写。

### 检查点与上下文管理

- `super_agent/runtime/context/manager.py`：`CheckpointManager.save` 校验租约，冲突抛 `LeaseConflict`；新增 `resume` 按最新有效检查点恢复。`JITContextManager` 增加 `_session` 及 `begin_side_effect`、`confirm_side_effect`、`pending_intents`、`shadow_rebuild`、`prune_session_log`、`save_checkpoint`、`resume`，状态变更时递增 revision 并把指令回执、模型请求 ID、可见回复、工具分组、工具意图/结果、步骤提交、检查点、暂停、终止写入日志。步骤提交与检查点写入使用同一游标，避免步骤已提交但日志落后。
- 影子重建从最新有效检查点开始，配对助手工具调用与结果；缺失结果标记 `needs_verification`，重算权限与预算，只重建可见内容，敏感不可留存内容标记为不可重放；整个过程不调用模型、工具或回执。
- 保留期清理不得删除仍被活动检查点引用的日志条目。

### 配置与执行器接入

- `super_agent/config.py` 新增 `context_session_log_enabled`、`context_shadow_rebuild_enabled`、`context_takeover_enabled`、`cross_node_enabled`、`artifact_store_dir`、`context_lease_seconds`、`shared_state_dir`、`runtime_role` 及校验（第 515–551 行）。
- `DirectModelExecutor` 与模型循环按配置开启日志写入：副作用意图先落盘再执行/ACK，工具结果与可见回复按事件 ID 去重；日志开关关闭时老任务保持原行为。启用失败在执行下一个副作用前停止并保留证据。

### 测试

- 新增 `tests/test_session_log.py`，覆盖 SQLite 与 PostgreSQL（隔离容器）下建表/升级/重复升级、同毫秒并发追加的单调 `seq`、重复事件与摘要冲突、撕裂写入、损坏引用、跨项目读取拒绝、保留期不删活动引用、影子重建只读无副作用、老检查点 legacy 恢复等。
- `test_jit_context`、`test_sandbox_session`、`test_sandbox_start`、`test_sandbox_replacement` 等回归通过；启用与关闭路径均可独立回退。

## 三、这次改的依据

- 方案依据：[解耦计划](2026-12-17-managed-agent-decoupling.md) S3 条目与出口条件、2.3 测试与放量判据；S4/S5 对会话日志与游标的依赖。
- 本地专项：S3/S4 相关 `test_sandbox_replacement`、`test_sandbox_session`、`test_sandbox_start`、`test_session_log`、`test_jit_context` 共 63 项通过（2 跳过），其中 `test_session_log` 同时跑过 SQLite 与隔离 PostgreSQL。
- 兼容回归：`test_direct_model_executor.py` 31 项中的 4 个失败子用例与 S3 前一致，源于本地副本的 `post_approval_model` 测试钩子，同步到双仓时按既有方式剔除。
- 未执行/未完成：真实跨进程接管（S5）与跨节点/PostgreSQL 长期运行（S6）尚未执行；影子重建只用于验证，不参与线上自动重放，写入默认关闭需按任务显式开启。

## 四、双仓同步与验证

- 代码提交：私有 `3e47a81`、公共 `13d418a`（与 S4–S6 合并提交，因文件与门禁高度重叠，未按阶段拆分提交）。`Pending.md` 与本报告作为后续记录提交。
- 公共干净检出全量 680 项 `OK (skipped=8)`；私有检出全量 680 项为 4 failures、8 skipped、0 errors，4 项为既有本地 `post_approval_model` 评审模型标识差异。
- 同步时继续剔除本地 `post_approval_model` 钩子；公共保留 `case_verifier=self.case_verifier`，因为 v2 最终逐用例复核依赖该可注入验证接缝。真实跨进程/跨节点与环境依赖演练仍未执行。
