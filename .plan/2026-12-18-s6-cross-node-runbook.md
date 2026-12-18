# S6 跨节点验证、发布与运维手册

日期：2026-12-18

## 一、为什么要改

[解耦计划](2026-12-17-managed-agent-decoupling.md) S6 要求跨节点接管只在共享依赖真实可用、双节点故障演练通过后开放，并按内部固定样本、项目白名单、5%、25%、全量逐级放量。此前 `workers.py` 注入的 `worker-budget.sqlite` 与快照目录默认是本机路径，跨节点无法直接假设另一台机器可访问；缺少发布前依赖核验、分阶段记录与可操作的故障处置手册。

## 二、怎么改

### 跨节点依赖预检

- 新增 `super_agent/runtime/cross_node.py`：
  - `cross_node_preflight(config, runtime_root, dsn, baseline_path)` 逐项检查 `cross_node_enabled`、runtime role、共享状态目录、共享制品/快照存储、可事务访问的预算账本、固定基线可达、统一所有权来源（共享 PostgreSQL DSN）。所有路径必须绝对且不含 `..`；相对路径会被拒绝，避免不同节点根目录解析不一致。预算账本必须存在 `charges` 表且可读写；制品目录允许尚不存在（标记 `will_create`），但执行前必须可见。
  - `explain_preflight()` 输出可解释的阻断原因，供运维与日志使用。预检失败不会启用跨节点接管，而是以 `blocked` 状态返回。
- 新增 `scripts/verify_cross_node.py`：读取配置运行只读预检，打印双节点演练步骤；缺依赖时退出码非 0；`--execute` 仅在已部署双节点环境由运维执行，脚本不伪造真实验收。

### 测试

- 新增 `tests/test_cross_node.py`（4 项）：默认关闭的干净阻断、全部共享依赖就绪、逐项缺失（DSN/账本/相对路径）可解释阻断、制品目录 `will_create` 语义。

### 未代码化的演练与发布

- 真实双节点演练脚本入口：`scripts/verify_cross_node.py` 打印的步骤 1–8；`tests/jit_remediation/round2_takeover.py` 为五中断点双进程入口（需 `ACCEPTANCE_PG_DSN`）。二者均需真实环境由运维执行并记录，本轮没有可用第二节点与真实 OpenSandbox，不标记为已通过。

## 三、这次改的依据

- 方案依据：解耦计划 S6 条目与出口条件；S5 的 epoch/条件租约；W1–W3 的共享绑定与快照所有权校验。
- 本地专项：`test_cross_node.py` 4 项通过；预检脚本以只读方式验证共享依赖契约。
- 未执行/未完成：两个不同根目录节点 + 隔离 PostgreSQL + 真实 OpenSandbox 的 A 离线/B 接管演练；逐项断开快照、制品、DB、预算的故障演练；真实模型/渠道/费用/性能样本；跨票 W2 演练。这些必须在真实环境补做并记录，不能用本机模拟替代。

## 四、运维手册

### 失租

- 现象：心跳续租失败，日志出现 `Worker lease renewal failed`；任务状态出现 `LEASE_LOST`。
- 处置：确认 A 已停止，检查 `ctx_task_states` 的 `lease_owner`/`epoch` 与 assignment 是否一致；由 B 领取并确认 epoch 严格递增；不要让 A 继续写。若任务被用户暂停，禁止自动接管。

### 孤儿容器

- 现象：`SandboxCleanupRegistry` 有待重试清理或孤儿 sandbox id。
- 处置：按 owner 与 generation 核对实例，确认无在途执行者后调用 `retry_cleanup`；对无 owner 的实例按平台标签人工回收，记录 sandbox id 与原因。

### 缺失快照

- 现象：恢复报 `snapshot_mismatch` 或 `workspace_snapshot not found`。
- 处置：停止自动恢复；核对快照归属（ticket/project/base_commit/binding_version）、摘要与制品存储可达性；不可重新捕获覆盖原快照；人工确认后按 S4 恢复点重建。

### 未决副作用

- 现象：`ctx_intents` 有非 confirmed 记录。
- 处置：按 `intent_key` 与当前沙箱实际内容核对（write/delete 可验证，命令/MCP/外部不可验证转人工）；确认前不重复执行；无法确认则暂停任务。

### 账本冲突

- 现象：预算账本不可读写或 charges 表缺失/冲突。
- 处置：预检阻断跨节点；在共享账本上事务对账，禁止每节点本地副本；冲突期间暂停新任务，保留已有 checkpoint 的 budget_ref。

### 人工接管

- 步骤：确认用户未暂停 → 领取并确认执行权（epoch 递增）→ 恢复授权与固定基线 → 校验快照与账本 → 读会话日志 → 核对未决意图 → 重建对话 → 恢复；失败则释放资源并保留阻断原因。

## 五、灰度发布与回退

| 阶段 | 范围 | 必做 | 通过条件 |
|---|---|---|---|
| 内部固定样本 | 团队自有仓库与合成票 | 一次完整五点故障演练、快照/账本/制品逐项断开 | 无越权、无旧代写入、无重复副作用、无费用重置 |
| 项目白名单 | 显式加入的项目 | 每项目至少一次接管演练、正确性样本 | 与无故障对照的最终哈希/步骤/验收一致 |
| 5% | 白名单内 5% 任务 | 性能样本、失败率、孤儿容器计数 | 正确性零违约；指标在阈值内 |
| 25% | 25% 任务 | 同上，增加跨节点失租演练 | 仍无可追踪资源泄漏 |
| 全量 | 全部获准项目 | 持续监控与定期演练 | 回退开关可用 |

- 按任务固定代码版本与策略（含 `context_takeover_enabled`、`cross_node_enabled`、`direct_model_sandbox_replace_enabled`、start policy），不在任务中途改版本。
- 每级记录：版本、样本数、指标、失败详情、回退结果、未覆盖环境。缺少真实环境的项目继续使用已验收的本机模式，不宣称跨节点通过。
- 回退：关闭 `cross_node_enabled`/`context_takeover_enabled` 停止新接管；排空或暂停已接管任务；替换开关独立关闭可保留 S4 失败证据；不回滚已提交的账本与日志。

## 六、双仓同步与验证

- 代码提交：私有 `3e47a81`、公共 `13d418a`（与 S3/S4/S5 合并提交，因文件与门禁高度重叠，未按阶段拆分提交）。`Pending.md` 与本报告作为后续记录提交。
- 公共干净检出全量 680 项 `OK (skipped=8)`；私有检出全量 680 项为 4 failures、8 skipped、0 errors，4 项为既有本地 `post_approval_model` 评审模型标识差异。`test_cross_node.py` 4 项通过，预检脚本只读验证共享依赖契约。
- 同步时继续剔除本地 `post_approval_model` 钩子；公共保留 `case_verifier=self.case_verifier`，因为 v2 最终逐用例复核依赖该可注入验证接缝。真实双节点演练与灰度放量仍未执行。
