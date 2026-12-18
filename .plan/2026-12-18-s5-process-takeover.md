# 变更记录：S5 同机跨进程接管

日期：2026-12-18

## 一、为什么要改

[解耦计划](2026-12-17-managed-agent-decoupling.md) S5 要求在同一台机器上，A 进程失租后 B 进程能安全接管，且旧进程/迟到回复不能再推进任务。此前 assignment 心跳与 ContextStore 执行租约相互独立：领取不授予 epoch，续约不是条件更新，长时间模型请求和沙箱准备期间没有续租；一旦租约过期，旧进程的写入只靠读取一次租约判断，存在竞态。缺少这些问题会影响任务结果、步骤、事件、意图确认、快照指针、收件箱 ACK 与交付的一致性。

## 二、怎么改

### 租约与 epoch

- `super_agent/runtime/context/storage.py`：
  - 保留 `acquire_lease`（布尔返回）兼容既有调用，新增 `claim_lease(task_id, owner, until, assignment, expected_epoch)`：事务内原子分配严格递增的 epoch，写入 state_json 的 `epoch`/`assignment`，UPDATE 带 `revision` 与租约持有条件，杜绝读一次再写的竞态；`expected_epoch` 让陈旧调用方拒绝。
  - 新增 `renew_lease(task_id, owner, until, expected_epoch, assignment)`：同样以条件 UPDATE 校验 owner/epoch/有效期，任一不符返回 `lease_lost`/`epoch_mismatch`。
- `super_agent/runtime/context/models.py`：`TaskState` 增加 `epoch` 与 `assignment` 字段并纳入序列化/反序列化。
- `super_agent/runtime/context/manager.py`：
  - `JITContextManager.claim_execution`、`renew_lease`、`lease_healthy`、`take_over`。续约失败（含数据库暂时不可用）失败关闭，返回明确原因；`take_over` 按「领取并确认执行权 → resume 校验授权/基线/快照/账本 → 检查暂停」顺序执行，暂停任务不因租约过期自动启动。
- `super_agent/runtime/context/checkpoint.py`：`CheckpointManager.save` 继续以租约拥有者为权威，旧持有者不得写检查点。

### 执行器与心跳

- `super_agent/runtime/direct_model_executor.py`：
  - 保存当前轮 JIT manager 引用，暴露 `renew_context_lease()`；恢复路径改用 `claim_execution` 原子领取并授予 epoch。
  - 派生恢复计划携带 epoch，便于报告与审计。
- `super_agent/runtime/workers.py`：assignment 心跳同时调用执行器的 `renew_context_lease()`；续租失败写入错误日志并要求停止新工作，收件箱 ACK 与进度事件仍按原有持久化顺序进行。

### 双进程演练

- `tests/jit_remediation/round2_takeover.py` 已覆盖五个中断点（副作用派发前、执行后回执持久化前、步骤提交后、检查点写入中、指令接收后 ACK 前）以及租约占用、快照/账本缺失、数据库暂时断连与用户取消等场景；state_json 现含 epoch/assignment，跨进程可读。
- `tests/jit_remediation/r3_worker_a.py`、`r3_worker_b.py`、`run_r3.py`：A/B 显式记录 epoch 与 assignment；新增 `epoch_advanced` 断言。实测两真实进程 A epoch=1、B epoch=2，严格递增。

### 测试

- 新增 `tests/test_takeover.py`（9 项）：原子 epoch 授予与活跃租约拒绝、期望 epoch 守卫、过期租约接管、条件续约校验 owner/epoch、数据库断连失败关闭且 epoch 不变、暂停任务不自动启动、接管期间用户取消、失租后迟到写入/交付被拒且预算不重置、回退停止新接管。

## 三、这次改的依据

- 方案依据：[解耦计划](2026-12-17-managed-agent-decoupling.md) S5 条目与出口条件；S4 的在途外部操作核对规则；S3 的会话日志与检查点游标。
- 本地专项：`test_takeover.py` 9 项通过；`test_session_log`、`test_jit_context`、`test_sandbox_replacement`、`test_sandbox_replacement_e2e`、`test_worker_controls`、`test_worker_claim_retry` 共 44 项通过（2 跳过）；r3 双进程演练通过且 epoch 严格递增。
- 全量回归：从仓库根目录执行 676 项，4 failures（同一既有评审模型标识子用例）、8 skipped、0 errors。
- 未执行/未完成：完整 `round2_takeover.py` 需要真实 PostgreSQL DSN（`ACCEPTANCE_PG_DSN`），本机本轮只跑通 SQLite 版 r3 双进程；真实共享账本/快照目录下的跨节点场景属 S6。取消费景以存储层守卫验证为主，跨进程 UI 触发未逐一演练。

## 四、双仓同步与验证

- 代码提交：私有 `3e47a81`、公共 `13d418a`（与 S3/S4/S6 合并提交，因文件与门禁高度重叠，未按阶段拆分提交）。`Pending.md` 与本报告作为后续记录提交。
- 公共干净检出全量 680 项 `OK (skipped=8)`；私有检出全量 680 项为 4 failures、8 skipped、0 errors，4 项为既有本地 `post_approval_model` 评审模型标识差异。r3 双进程 A epoch=1、B epoch=2 的严格递增结论不依赖评审钩子。
- 同步时继续剔除本地 `post_approval_model` 钩子；公共保留 `case_verifier=self.case_verifier`，因为 v2 最终逐用例复核依赖该可注入验证接缝。完整 PostgreSQL 五点接管演练仍未执行。
