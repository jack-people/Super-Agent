# 数据库 Schema 说明（V8）

本文对应包版本 **0.7.0**。数据库 Schema 版本：

| 存储 | 版本标记 | 当前值 |
| --- | --- | --- |
| SQLite | `PRAGMA user_version` | 8 |
| PostgreSQL | `super_agent_schema_migrations` 最大版本 | 8 |
| 即时上下文（SQLite/PostgreSQL 共用表） | `ctx_schema_version.version` | 5 |

默认 SQLite 状态库为 `log/super-agent.sqlite`（WAL 模式）；飞书收件库 `log/feishu-inbox.sqlite` 与 Worker 共享预算账本 `log/worker-budget.sqlite` 为独立 SQLite 库。PostgreSQL 通过 `SUPER_AGENT_DATABASE_URL` 配置，业务数据使用主库，共享预算账本在跨节点模式下仍为共享目录中的 `worker-budget.sqlite`。

## 1. 迁移与兼容

- 启动时自动执行增量迁移，迁移前的旧库无需手工建表；V4 增加 `memory_entries`、FTS5 与滚动摘要，V5 增加 `background_jobs`、`realtime_events`、`threads.last_snapshot_id`，V6 增加 `worker_nodes` 与 `assignments.nudge_count`/`last_nudge_at`，V7 增加项目/工作项与 `ctx_*` 表，V8 增加 `tasks.current_assignment_id`、项目绑定字段与基线迁移表。
- `migrate_context_schema(db, backend)` 幂等建表并写入上下文版本 5。PostgreSQL 与 SQLite 共用同一组 `ctx_*` 表结构，使用 `?` 占位符由适配层转换。
- 旧即时上下文独立库 `jit-context.sqlite` 只做单向导入，不覆盖主库已有记录。
- 迁移只新增表/列与索引，不删除历史列；业务代码对旧记录保持兼容（例如旧格式 `ctx_info.object_id` 仍可按原 ID 读取，新写入实例带任务/来源/版本作用域）。

## 2. 表分组

启用 FTS5 的新建 SQLite 库实测共 58 张表（含内部影子表）。

### 调度与交互（控制面）
- `events`、`threads`、`thread_events`、`tickets`、`tasks`、`mandates`、`evaluations`、`assignments`、`assignment_attempts`、`subscriptions`、`outbox`、`outbound_deliveries`、`artifacts`、`logs`、`rsi_experiments`、`rsi_metrics`
- 任务执行权与恢复：`tasks.current_assignment_id`、`tasks.next_retry_at`、`tasks.failure_category`、`assignments.progress_evidence`、`assignments.effective_progress_at`、`task_pauses`、`recovery_choices`
- 实时与后台：`realtime_events`、`background_jobs`、`worker_nodes`
- 项目与工作项：`projects`、`project_access`、`work_items`、`work_tickets`、`work_aliases`、`work_focus`、`thread_bindings`、`execution_bindings`、`task_baseline_migrations`、`draft_index`、`sidebar_deletions`
- 项目记忆：`memory_entries`（含 `project_id`）、`memory_entries_fts` 及 FTS5 影子表
- 交付与验收：`delivery_checks`

### 即时上下文（`ctx_*`，共 17 张表）
- `ctx_schema_version`：迁移版本
- `ctx_task_states`：结构化任务状态（revision、步骤、里程碑、验收、执行书引用）
- `ctx_info`：外部信息实例（`object_id` 全局主键，含任务/来源/版本/摘要/正文/状态）
- `ctx_dependencies`：依赖图（`task_id, src, dst, relation`，hard/soft，失效传播）
- `ctx_workset`、`ctx_pins`：步骤工作集与固定项
- `ctx_events`：去重与审计事件（工具结果事件键含任务、epoch、call_id）
- `ctx_checkpoints`：任务检查点（租约、epoch、快照、历史引用、状态修订）
- `ctx_session_entries`：单调序号会话事件日志（协议/摘要校验）
- `ctx_artifacts`：内容寻址协议制品（按任务/项目隔离）
- `ctx_candidates`：长期记忆候选（`pending_review`/`approved`/`rejected`/`revoked`）
- `ctx_instructions`：补充指令与版本
- `ctx_intents`：副作用意图与确认结果
- `ctx_memory_events`、`ctx_memory_progress` 保存任务内的原始记忆事件和正式消费进度。
- `ctx_memory_trial_progress` 按任务和提取策略版本记录试运行游标、历史边界、租约、尝试次数与重试时间。
- `ctx_memory_trial_results` 按尝试记录结果类型、序号和跳过原因，不复制用户或模型正文。

#### 后台记忆试运行

后台模式为 `shadow` 或自动发布关闭时，试运行独立消费未正式处理的事件。策略版本由 `TRIAL_POLICY` 指定，重启无需更改。相同版本不重复评估已完成的事件。试运行既不写正式记忆，也不占用正式租约。切换到正式发布后仍能领取完整待处理范围。

升级前的试运行进度未知。首次升级及策略换版时，每个任务最多回看最近 12 个历史序号，单批历史证据的 JSON 按 UTF-8 限 14 KiB，超出时从最早的证据开始排除，并记录 `history_budget`。历史与新事件分批，正式队列不受此上限影响。升级时应先停旧调度器，避免新旧进程同时调用模型。

明确的处理失败按 30、60 秒退避，共尝试至多 3 次。调用超时、发起调用后租约过期或重试耗尽时，该任务的试运行暂停在 `needs_review`。排查时按任务和策略读取进度表，以 `lease_token` 对应结果表的 `attempt_id`。确认供应商的执行与计量状态后，可由维护人员通过 `MemoryTrials(context_store, policy).resolve(task_id, token, retry=False)` 关闭该范围。仅在确认允许再次调用后使用 `retry=True`。旧令牌不能修改新的处理范围。

### 独立 SQLite 库
- `log/feishu-inbox.sqlite`：飞书收件箱与去重记录（2 张表）
- `log/worker-budget.sqlite`：Worker 共享预算账本（`charges` 等，1 张表）；跨节点模式要求账本位于共享目录并已初始化，缺失时阻断执行且不会新建。

## 3. 备份、恢复与回滚

- 在线备份使用 SQLite Online Backup API（`scripts/backup/backup_sqlite.py`），不要仅复制活跃 `.sqlite` 文件。2026-12-22 演练对主库、飞书收件库、预算库分别备份、校验 SHA-256 manifest 并恢复到副本库比对表数/行数/`user_version`/`quick_check`，全部通过（主库 53 表 348 行、飞书库 2 表 21 行、预算库 1 表 16 行）。
- PostgreSQL 备份与测试库恢复步骤见 S03 备份、迁移与启动可靠性手册；恢复演练只允许恢复到 `*_restore_test` 空库。
- 回滚以停服后的三库备份恢复 + 回退到上一版本包为准；迁移只增不删，旧版本读取新库前应先恢复备份。具体步骤见 [release-0.7.0.md](release-0.7.0.md)。
