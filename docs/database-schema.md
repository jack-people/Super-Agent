# 数据库 Schema 说明（SQLite V12，PostgreSQL V14）

本文对应包版本 **0.7.0**。数据库 Schema 版本：

| 存储 | 版本标记 | 当前值 |
| --- | --- | --- |
| SQLite | `PRAGMA user_version` | 12 |
| PostgreSQL | `super_agent_schema_migrations` 最大版本 | 14 |
| 即时上下文与交互日志（SQLite/PostgreSQL 共用表） | `ctx_schema_version.version` | 6 |

SQLite V12 和 PostgreSQL V14 新增 [RSI 隔离实验](rsi-lab.md) 表。升级前备份、排空旧写入端，先迁移再启动同版本进程。旧版不能写入新库。回退时先停用实验、核对未决任务，再按原版本恢复对应备份。

| 表 | 作用 |
| --- | --- |
| `rsi_observations`、`rsi_findings` | 按仓库、项目和任务归并的结构化复盘，事件去重。 |
| `rsi_revisions`、`rsi_bundles` | 不可就地修改的提案正文和测试包，绑定完整摘要。 |
| `rsi_grants`、`rsi_task_link` | 单次执行资格、撤销时间和一对一工单映射。 |
| `rsi_receipts`、`rsi_trials` | 步骤证据和按样本保存的 A/B 原始观测。 |
| `rsi_decisions`、`rsi_audit` | 机器评估、人工裁决与过程审计。旧手工指标接口不能写入这些表。 |

SQLite 状态库默认为 `log/super-agent.sqlite`（WAL 模式）。飞书收件库 `log/feishu-inbox.sqlite` 独立保存。通过 `SUPER_AGENT_DATABASE_URL` 配置 PostgreSQL 业务主库。单机兼容模式的预算账本在正式迁移前使用本地 `worker-budget.sqlite`，切换后使用同一 PostgreSQL 主库。

## 1. 迁移与兼容

- 默认合并模式在启动时自动执行增量迁移，旧库无需手工建表。V4 增加 `memory_entries`、FTS5 与滚动摘要，V5 增加 `background_jobs`、`realtime_events`、`threads.last_snapshot_id`，V6 增加 `worker_nodes` 与 `assignments.nudge_count`/`last_nudge_at`，V7 增加项目/工作项与 `ctx_*` 表，V8 增加 `tasks.current_assignment_id`、项目绑定字段与基线迁移表。
- `migrate_context_schema(db, backend)` 依次登记上下文版本 5 和 6。首次升级到 6 会为原有记忆建立基线。升级前备份并停止旧写入进程，避免旧版本绕过来源校验。PostgreSQL 与 SQLite 共用表结构，使用 `?` 占位符由适配层转换。
- V9 增加持久网页收件表。首次升级前停止新请求、排空旧进程的内存队列并备份主库。旧版未入库的请求无法从数据库恢复。旧 SQLite 进程不支持读取 V9，不要混用新旧写入进程。回退时保留新库并单独核对升级后的回执。
- V10 新增 `task_directives`。升级前备份主库并停止所有旧写入进程和 Worker，避免旧进程忽略新限制。旧回执继续可查。旧订阅沿用原游标，不推断历史指令已经应用。离线迁移包含指令、工作集、检查点、工具意图及会话记录，已有外部快照仍需单独迁移和核对。
- V11 复用交互日志结构，增加交互正文、按尝试计量和查询索引。停写后同时备份主库与 Worker 预算库，升级所有写入端。预算表在首次写入时增加可空的尝试 ID。旧行保留空值，无法仅凭时间、模型和用量推断关联。离线迁移脚本按外键顺序复制日志与正文。
- PostgreSQL V12 增加 `budget_ledgers`、`budget_entries`、`budget_audit`、`budget_quota_locks` 和 `budget_reference_map`。V13 增加 `budget_imports`、`budget_import_rows` 和 `budget_import_tasks`，允许历史辅助流水缺少日期、历史流水缺少开始时间。旧账本须另行执行[迁移与切换](budget-migration.md)。
- 旧即时上下文独立库 `jit-context.sqlite` 只做单向导入，不覆盖主库已有记录。
- 迁移只新增表/列与索引，不删除历史列；业务代码对旧记录保持兼容（例如旧格式 `ctx_info.object_id` 仍可按原 ID 读取，新写入实例带任务/来源/版本作用域）。

## 2. 表分组

Worker 扩容通过增量迁移增加 `assignments.lease_until_ms`，用数据库时钟的毫秒时间戳记录每次派发的截止时间。历史派发为 NULL。PostgreSQL 的 `budget_entries.assignment_id` 标识申请额度的原派发，旧账、导入项和非执行调用可为空。分离部署先执行 `--initialize-db`，再启动同版服务。详见[执行权与账本](worker-scaling.md)。

启用 FTS5 的新建 SQLite 库共 83 张表（含内部影子表）。

### 调度与交互（控制面）
- `events`、`threads`、`thread_events`、`tickets`、`tasks`、`mandates`、`evaluations`、`assignments`、`assignment_attempts`、`subscriptions`、`outbox`、`outbound_deliveries`、`artifacts`、`logs`、`rsi_experiments`、`rsi_metrics`
- 任务执行权与恢复：`tasks.current_assignment_id`、`tasks.next_retry_at`、`tasks.failure_category`、`assignments.progress_evidence`、`assignments.effective_progress_at`、`task_pauses`、`recovery_choices`
- 实时与后台：`realtime_events`、`background_jobs`、`worker_nodes`
- 项目与工作项：`projects`、`project_access`、`work_items`、`work_tickets`、`work_aliases`、`work_focus`、`thread_bindings`、`execution_bindings`、`task_baseline_migrations`、`draft_index`、`sidebar_deletions`
- 项目记忆：`memory_entries`（含 `project_id`）、`memory_entries_fts` 及 FTS5 影子表
- 交付与验收：`delivery_checks`

### 实时事件窗口

`realtime_events.seq` 同时作为本地通知、跨进程通知和 SSE 的持久化游标。写入时直接返回该行序号。PostgreSQL 在取号前获取事务级建议锁，SQLite 沿用写事务串行化。只要所有写入者均采用本协议，较大的序号就不会先提交。回滚产生的断号和其他话题占用的序号均允许存在。

全库沿用按序号清理的短期窗口。序号超过 2000 且为 100 的倍数时删除小于当前序号减 2000 的记录。保留时长随写入频率变化。只清理前缀，不要在窗口中间单独删除行。快照可重建当前状态，不能重建已清理的中间进度。事件流不替代任务、回执和交互日志。

### 网页消息与回执

`POST /api/events` 的手动消息共用 `message_inbox`。一次受理事务保存规范化请求、摘要、身份和范围、顺序号、回执 ID、`message.received` 及适用的来源版本。只保留事件校验白名单内的字段，不保存请求头。消息正文仍可能含有敏感信息，主库和备份应限制访问。当前不自动清除原文或释放幂等键。

| 情况 | 返回值或处理方式 |
| --- | --- |
| 携带 `X-Super-Agent-Async: 1` | 提交成功后返回 202 和 `receipt_id`。此时任务可能尚未创建。 |
| 同步请求 | 成功时保留原 200 响应。遇到在途请求时等待已有结果，默认最多等待 1 秒，超时返回 202 及原回执。 |
| 相同 `source + external_id` | 相同规范化内容复用回执。可见范围内改动内容返回 409，访问其他主体或无权访问的项目返回 404。 |
| 查询 | 使用 `GET /api/receipts/{receipt_id}` 或 `GET /api/receipts?source=manual&external_id=...`。多用户配置要求指定受信任的 `actor`，可附加 `project_id` 和 `thread_key`。已决策的旧事件在首次授权查询或重试时补建历史回执。 |

话题 ID 与外部别名解析为同一排序键，同话题按序领取，无话题请求独立排序。数据库中的所有者、代次和租约决定提交权。路由决定、业务事件、任务及发件记录和完成回执在同一事务中提交。初始任务指令沿用网页消息的接收顺序，避免任务延后启动改变跨任务记忆顺序。

`queued` 和 `processing` 对网页均显示为处理中。`completed` 表示路由已决定，任务执行状态需另查。明确失败为 `failed`。路由调用前失去租约可重新领取，已进入路由且结果不明时，先按业务事件核实。查不到决定则进入 `needs_review`，网页收到 `failed` 和 `needs_review=true`，该话题暂停自动处理。

维护人员可按回执 ID 查询 `generation`、`actor` 和 `error_code`，对照服务商记录和业务事件核实。通过应用的 `inbox.resolve(receipt_id, actor=actor, generation=generation)` 关闭未完成请求。仅在确认可安全重试时传入 `retry=True`。复核操作记录在交互日志，旧代次不能再次提交。飞书收件和 GitHub 签名入口保持独立。

### 指令生效与失败恢复

- 路由前确认尚无外部调用的临时超时或连接失败最多尝试三次。等待期间保存为 `queued`，用 `lease_until` 表示下次可领取时间，回执返回 `retry_at`。同话题后续消息保持排队。路由中断且无决定时必须核实，禁止自动重放模型或工具。
- `task_directives` 以目标任务、来源 ID 和修订去重，`version` 在单个任务内递增。紧急限制使用回执 ID 作为来源，常规投递使用业务事件 ID。回执的 `directives` 分列投递时间、应用时间和上下文修订号。路由完成不代表执行器已应用。直接回答、问候和无任务澄清保留原事件和答复，无需额外任务。
- 网页明确的只读、暂停、取消和撤权在受理时先检查身份、仓库、项目、话题及目标。多个可能目标先请求暂停并澄清。只读缩小原授权，撤权清空授权，恢复仍走有序路由和授权复查。外部命令已开始时无法保证撤销，需核对现场。无法逐工具复查的执行器按暂停处理。
- 普通补充只交给选定的执行器。获授权的 GitHub CI 观察事件可向多个有效订阅分别投递。新分配会重取未应用项。JIT 在一个事务内提交状态、指令应用记录、显式长期偏好证据和应用标记，随后推进订阅游标。模型请求和工具调度检查当前执行权和版本。已完成步骤和验收结论仍需验证，不能由补充文本直接指定。
- 网页在当前浏览器历史条目保存待查 ID 与作用域，刷新后先按回执 ID、再按原事件键核对，不缓存正文或凭据。完成或退出登录清理，待核实期间仅查询。关闭标签页、清除历史或浏览器禁止该功能时，仍可通过服务端回执查询。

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

### 交互日志和记忆来源（21 张表）

| 表 | 用途 |
| --- | --- |
| `interaction_events` | 以来源、稳定键和来源修订去重。独立于路由使用的 `events`。保留发生时间、登记时间、归属和关联标识。 |
| `interaction_contents`、`event_relations` | 保存带版本、可见性和保留策略的内容引用，以及更正、撤销、归档和遗忘关系。 |
| `interaction_counters`、`interaction_versions` | 在原始事实保存事务中按固定次序锁定范围，分配版本并记录映射。 |
| `memory_heads`、`memory_evidence`、`memory_reviews` | 串行化同一记忆键的首次写入与修订，记录证据、失效边界和需复核的冲突。 |
| `memory_log_sources` | 将原始交互与网页受理来源关联，保存权限分区、授权版本和正文摘要值。 |
| `memory_log_batches`、`memory_log_items` | 记录领取租约、试运行策略、调用状态、逐条过滤原因、正式发布回执和 Markdown 同步待办。 |
| `memory_publishers`、`memory_transfers` | 按仓库保存当前发布方、交接代次和交接时的清单。 |
| `model_calls`、`model_call_attempts`、`model_usage` | 逻辑调用、真实尝试与用量。重试共用调用 ID，每次发送使用独立尝试 ID，费用只按尝试核对。 |
| `tool_calls` | 关联模型、步骤、权限版本、意图与结果。工具提议、进入执行路径、分派授权、实际返回和提供给模型的结果各有记录。 |
| `interaction_bodies` | 按引用与版本保存受控 JSON 正文。摘要与长度对应脱敏后的内容。过期后删除正文，保留元数据、引用和计量。 |
| `interaction_access_audit` | 单独记录时间线访问时间、身份、渠道、操作、范围类型及摘要、结果和条数。审计写入失败时不返回数据，不参与交互消费。 |
| `consumer_offsets`、`consumer_results` | 按职责、模式、策略版本与分区保存处理进度、租约、代次和回执。分区按职责对应证据范围、导出目标、账本或全库。导出回执记录可续读的位置，记忆按证据和批次去重。详见[后台消费者](background-consumers.md)。 |

#### 交互时间线与计量

- 网页按回执 ID 关联，直接入口按业务事件 ID 关联。Worker 从数据库恢复归属、分派 ID 与代次。规划可早于批准，批准时由尝试 ID 补充任务归属和 `accounted_to` 关系，原始链路保留。调用跨越 HTTP 重试或兼容回退时只汇总 `model_usage`。CLI 仅记录宿主可见内容，未报告的用量为空。
- 合并路由按身份、来源、项目、权限与模型配置隔离。批次正文与用量留在独立链路，成员通过 `member` 关系保留各自片段。不要按成员数重复分摊整个批次用量。工具进入调度后仍可能被权限检查拦截，`tool.authorized` 表示通过注册表检查，重试各有单独结果。
- 任务结果与发件记录在结算事务内写入。`outbox.published` 表示发件箱已发布，`delivery.confirmed` 仅代表渠道适配器确认，用户是否已读未知。故障后优先查验渠道、沙箱、意图和账单，禁止为了补录日志自动重放操作。
- 内部查询使用 [journal.timeline](../super_agent/infrastructure/journal.py)，传入可信的调用人、来源、仓库、项目与链路标识，重新核对项目授权。默认仅返回元数据。仅受信任且有正文读取权限的服务可设置 `bodies=True`。无公开查询或下载接口。关闭 SessionLog 不影响这条链路。
- 日志默认排除凭据字段、常见密钥格式和内部推理。每条脱敏 JSON 最多保存 1 MiB，超出仅保留校验信息和 `oversize`，正文异常标记为 `missing`。读取时按 14 天有效期限制。发件服务每 5 分钟清理最多 200 条过期正文，并检查超 1 小时仍未结束的调用或工具，结果不明时保留 `unknown`。元数据、业务原件和备份另行管理。部署前按每日事实数 × 平均正文大小 × 14 估算基本存储，并预留索引、备份及积压空间。限制主库及备份访问，恢复后先核对过期、撤销和账本状态。
- [Consumer](../super_agent/infrastructure/journal_consumer.py) 直接扫描已提交的交互事件并排除已完成对象。调用方在短事务中领取，处理结束后在新事务中核对代次，提交本地副作用及回执。外部目标仍需按事件 ID 去重。后台记忆默认使用[日志专用消费与交接流程](journal-memory.md)。旧上下文的进度和试运行记录保留供核对。

任务内 `seq` 仅用于领取与恢复。范围键由仓库、作用域、主体和规范化的所有者组成，常驻偏好以用户为主体，项目和任务分别使用项目 ID 和任务 ID。后台处理以任务绑定为准，再次核对证据状态和原始归属。旧版本无法覆盖新值。同版本同内容可重试，冲突、缺失归属和无法确定单一来源的情况记录在 `memory_reviews`，供人工复核。人工更正可携带 `expected_interaction_id` 指定被更正版本，若当前版本已变化则拒绝写入。

人工审批沿用提案时的来源版本。记忆条目 `revision` 仅记录发布历史。归档、撤销和遗忘保留版本边界，后续新事实可再次发布。切换前的记忆使用版本 0，历史证据没有可比较版本时不自动发布，旧待审记录需核实后重新提案。离线迁移工具会复制记忆事件、进度、引用及交互日志表，不会给历史证据补发新版本。

### 独立 SQLite 库
- `log/feishu-inbox.sqlite`：飞书收件箱与去重记录（2 张表）
- 迁移前 `worker-budget.sqlite` 保存预留、实际消耗与辅助活动，旧共享文件仅作为历史迁移来源。跨节点执行要求已激活的 PostgreSQL 账本。业务主库与旧文件分别提交，按 `attempt_id` 比对。启用 [PostgreSQL 预算](postgresql-budget.md)后，预留和调用尝试使用同一事务。`model_usage.reconciliation` 保存比对状态。保留已核验来源和待核实金额，禁止自动补扣或释放。

### 对外 API v1

| 表 | 作用 |
| --- | --- |
| `api_v1_clients` | 稳定客户端 ID、随机令牌摘要、权限、有效期、撤销时间与授权版本。项目范围由 `project_access` 中来源 manual、角色 api_v1 的独立主体记录限定。 |
| `api_v1_requests` | 以客户端 ID、项目 ID 和幂等键摘要为联合主键，唯一关联原始回执，记录受理时的项目绑定版本与授权版本。 |

两张表在启动时幂等创建，并随 SQLite 到 PostgreSQL 的离线迁移复制。恢复旧备份可能恢复当时的授权和令牌摘要。重新开放入口或启动消费前应核对授权、重放撤销并按需轮换凭据。详见[服务账号操作说明](api-v1.md)。

### 协调进程登记（仅 PostgreSQL）

`runtime_coordinator` 保存一个数据库范围内的活动实例、仓库、持有代次、数据库会话 PID、就绪标记和心跳有效期。是否有效还取决于专用会话的共享咨询锁。恢复备份中的旧行不会恢复该锁。协调事务提交前核对持有权，下一任启动时递增代次。独立 API 和 Worker 不写此表。

`background_jobs` 增加执行实例、代次、心跳与到期毫秒时间、取消请求时间、已完成步数、模拟总步数、仓库和回调投递状态。代次 0 表示旧记录未取得可验证的租约。接管扫描和回调扫描分别使用条件索引。作业状态与实时事件一起提交，回调回执与收件消息一起提交。详见[作业故障恢复](job-recovery.md)。

原有合并主机和带网页的控制面继续执行增量迁移。首次拆分部署先执行 `--initialize-db`，再启动 `api`、`coordinator` 和 `worker`。这三个角色连接 PostgreSQL 时检查已部署的主库结构。请参阅[独立部署说明](service-roles.md)。

## 3. 备份、恢复与回滚

- 在线备份使用 SQLite Online Backup API（`scripts/backup/backup_sqlite.py`），不要仅复制活跃 `.sqlite` 文件。2026-12-22 演练对主库、飞书收件库、预算库分别备份、校验 SHA-256 manifest 并恢复到副本库比对表数/行数/`user_version`/`quick_check`，全部通过（主库 53 表 348 行、飞书库 2 表 21 行、预算库 1 表 16 行）。
- PostgreSQL 备份与测试库恢复步骤见 S03 备份、迁移与启动可靠性手册；恢复演练只允许恢复到 `*_restore_test` 空库。
- 回滚以停服后的三库备份恢复 + 回退到上一版本包为准；迁移只增不删，旧版本读取新库前应先恢复备份。具体步骤见 [release-0.7.0.md](release-0.7.0.md)。
