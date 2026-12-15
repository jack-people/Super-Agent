# Super-agent V0.3 完整对齐实现计划（PLAN.md）

> 历史文档：本计划对应 V0.3 阶段，主体已完成。当前状态以 `README.md`、`docs/architecture/CURRENT_ARCHITECTURE.md` 与 `Pending.md` 为准。

> 对照基准：DeepSeek Product & Harness 团队《Super-agent 设计探索：迈向更自主的 Agent 系统》（四大特征：**Continuous 连续、Productive 高效、Proactive 主动且克制、Persistent 持久自愈**；核心哲学：**“模型负责灵活，程序负责底线；把人类的注意力留给关键决策与验收”**）。

---

## 1. 目标与边界约定

### 1.1 本轮交付范围
在不破坏现有 V0.1/V0.2 CLI、HTTP API、SQLite/PostgreSQL 双库兼容性及全部既有自动化测试的前提下，逐项补齐当前项目距离 Super-agent 定义的核心缺口：

1. **LLM Slow Path / Router 语义路由（完成全部配套底座，真实 LLM 留待后续接入）**
   - 建立标准 `ModelGateway` 端口协议、`ThreadContextBuilder`（跨事件上下文脱敏组装）、Router 系统提示词与 JSON Schema 构建器、结构化输出解析器、确定性权限裁剪护栏（防提示词注入越权）与超时/异常降级回退机制，并提供开箱可替换的 `HttpJsonModelGateway` 适配器骨架。
2. **Outbox 外部渠道投递器与“克制的主动汇报”（完成全部配套底座，真实外部凭据留待后续接入）**
   - 建立 `RestrainedReportingPolicy`（非必要不打扰：压制内部过程噪音，仅放行 `ready_for_review`、`blocked`/`clarify`、预算耗尽 `failed` 三类高价值人工决策/验收节点）、多格式消息渲染器（通用 JSON / GitHub PR-Issue Markdown / 飞书卡片结构）、幂等防重 `outbound_deliveries` 状态机（含重试计数、退避 `next_retry_at` 与 `dead_letter` 死信保护）、本地审计 Sink 与 Webhook/GitHub/飞书渠道模板适配器，以及 `GET /api/notifications` 可观测接口。
3. **其余核心能力逐项完整实现**
   - **Schema V3 双库增量迁移**（SQLite `user_version=3` + PostgreSQL Migration V3 + 迁移工具表清单同步）。
   - **Mandate 细粒度权限运行时强制执行**（接单裁剪 → 派工校验 → 执行器模式映射 → 执行后文件写越权自动回滚并置 `blocked`）。
   - **Thread 跨会话多轮续跑与 Subscription 实时消费**（支持 `ready_for_review` / `blocked` 状态下的评审反馈续跑、安全继承上一轮隔离 Worktree 未提交改动与 `conversation_id`；支持运行中心跳拉取 `Subscription` 增量消息写入 `thread_inbox.jsonl`，并在有界波次 `max_followup_waves` 内自动在同一 Worktree 执行补充续跑）。
   - **GitHub 多事件源与 CI 自动触发接入**（支持 `check_run`、`workflow_run`、`pull_request`、`pull_request_review`，自动绑定 PR `thread_key`，并强制拦截跨仓 Fork PR 未受信代码执行）。
   - **语义级与进展级 Watchdog 诊断**（分离存活心跳 `heartbeat_at` 与实质进展 `progress_at`，新增无进展停滞 `PROGRESS_STALL`、输出死循环 `LOOP_DETECTED`、连续相同错误签名死锁 `REPEATED_FAILURE_DEADLOCK` 诊断升级）。
   - **执行器安全与进程树清理加固**（Windows `taskkill /F /T` / POSIX 进程组级联清理防止孙进程锁死 Worktree；跨轮次工作区同步时拒绝符号链接与路径逃逸）。

---

## 2. 分阶段实施清单与模块设计

### 阶段 1：Schema V3 与双库（SQLite / PostgreSQL）Repository 升级
- **涉及文件**
  - `super_agent/infrastructure/sqlite_store.py`
  - `super_agent/infrastructure/postgres_store.py`
  - `super_agent/infrastructure/store_queries.py`
  - `super_agent/ports/repositories.py`
  - `scripts/migrate_sqlite_to_postgres.py`
- **具体改动**
  1. 支持从 SQLite `user_version` `0 / 1 / 2` 平滑幂等升级至 `3`；PostgreSQL `super_agent_schema_migrations` 升级至 `3`。
  2. `threads` 表幂等新增列：`last_worktree TEXT`、`last_branch TEXT`、`last_conversation_id TEXT`（保存跨轮次上下文锚点）。
  3. `assignments` 表幂等新增列：`progress_at TEXT`、`last_output_bytes BIGINT DEFAULT 0`、`worktree_branch TEXT`、`parent_conversation_id TEXT`。
  4. `evaluations` 表幂等新增列：`confidence REAL`、`plan_json TEXT`。
  5. 新增表 `outbound_deliveries`：
     - 字段：`id`, `outbox_id`, `ticket_id`, `thread_id`, `channel`, `milestone`, `dedupe_key` (`UNIQUE`), `payload_json`, `rendered_body`, `status` (`pending / delivered / suppressed / failed / dead_letter`), `attempts`, `max_attempts`, `next_retry_at`, `last_error`, `created_at`, `delivered_at`。
     - 索引：`outbound_deliveries_due(status, next_retry_at)`。
  6. `Repository` 扩展契约：`record_progress()`、`ticket_mandate()`、`thread_context()`、`record_outbound_delivery()`、`due_outbound_deliveries()`、`mark_outbound_delivered()`、`mark_outbound_failed()`、`notifications()`。

### 阶段 2：Mandate 细粒度权限模型与运行时强制执行
- **涉及文件**
  - `super_agent/domain/mandates.py`（新增）
  - `super_agent/config.py`
  - `super_agent/application/router.py`
  - `super_agent/application/dispatcher.py`
  - `super_agent/runtime/executors.py`
- **具体改动**
  1. 定义标准权限集：`simulation.execute`、`workspace.read`、`workspace.write`、`checks.run`。
  2. `Config` 新增 `mandate_permissions`（显式配置权限天花板，为空时按 `executor_mode` 推导默认值）与 `mandate_ttl_seconds`（可选过期时间）。
  3. **三道确定性关卡**：
     - **Router 关卡**：无论外部事件或 Slow Path 请求何种权限，一律与系统配置天花板求交集裁剪，杜绝越权生成 Mandate。
     - **Dispatcher 关卡**：领取任务时读取 `Mandate`，校验 `scope == repository`、`expires_at` 未过期、且具备当前执行器所需最低读/模拟权限，否则直接失败/阻断。
     - **Executor 关卡**：当 Mandate 不包含 `workspace.write`（如只读分析/代码审查单）时，`AgyCliExecutor` 自动调整提示词约束且不放行写操作；执行结束后校验 `git status --porcelain`，**一旦发现任何修改或新增未跟踪文件，确定性核心立即回滚并清理 Worktree（`git checkout -- .` + `git clean -fd`），将结果拦截为 `blocked`（Mandate 越权阻断）**。

### 阶段 3：LLM Slow Path / Router 语义路由配套底座（留好真实 LLM 插槽）
- **涉及文件**
  - `super_agent/ports/models.py`（新增）
  - `super_agent/application/context_builder.py`（新增）
  - `super_agent/adapters/models.py`（新增）
  - `super_agent/application/evaluation.py`
  - `super_agent/config.py`
- **具体改动**
  1. 定义 `SlowPathInput`（含当前事件、脱敏后的 `Thread` 最近事件流、最近一张 `Ticket` 状态/产物摘要、当前授权上限）与 `SlowPathDecision`（`decision`: `accepted | continued | reopened | clarify | ignored`，以及 `reason`, `confidence`, `requested_permissions`, `clarification_prompt`, `structured_plan`, `model`）。
  2. `ThreadContextBuilder`：自动截取并清洗指定 `thread_key` 的上下文（过滤疑似 Token/密钥字样、限制字符预算），生成可直接发给大模型的 `system_prompt` + `user_prompt` + `response_json_schema`。
  3. `EvaluationPipeline`：
     - `FastPathEvaluator` 负责硬边界（仓库作用域、允许用户、跨仓 Fork PR 拦截）；`rejected` 结果终局生效，绝不唤醒模型。
     - `SemanticEvaluator` 支持 `evaluator_mode="rules"`（默认增强型确定性规则）与 `evaluator_mode="model_gateway"`（调用注入的 `ModelGateway`）。
     - **确定性护栏**：对模型返回的 JSON 执行严格 schema 校验与权限交集裁剪；若 `decision == "clarify"`，仅向 `Thread` 记录评估并写入一条待人工澄清的 Outbox 事件，不盲目启动重型 Worker；若模型超时或输出非法且 `evaluator_fallback_to_rules=True`，安全降级至确定性规则并记录审计原因。
  4. `super_agent/adapters/models.py` 提供 `StaticModelGateway`（测试与离线验证）与 `HttpJsonModelGateway`（预置 OpenAI/DeepSeek Chat Completions 兼容请求体构建与响应解析骨架，用户后续仅需配置 URL/API Key 或实现单方法 `complete()`）。

### 阶段 4：Continuous 跨会话多轮续跑与运行中 Subscription 事件注入
- **涉及文件**
  - `super_agent/application/router.py`
  - `super_agent/application/ticket_manager.py`
  - `super_agent/runtime/workers.py`
  - `super_agent/runtime/executors.py`
- **具体改动**
  1. **评审/阻塞后的跨轮次续跑（Post-Review / Unblock Continuation）**：
     - 当既有 `Thread` 的最新任务处于 `ready_for_review` 或 `blocked` 时，若收到同一 `thread_key` 的合法跟进请求（如人工评审要求修改、补充回复阻塞问题），Router 在同一 `Thread` 下推进新一轮迭代 Ticket，并自动挂载该 `Thread` 保存的 `last_worktree`、`last_branch`、`last_conversation_id` 及完整历史事件时间线。
     - `ConfiguredProcessExecutor` / `AgyCliExecutor` 在创建新一轮隔离 Worktree 后，**安全叠加（Overlay）上一轮 Worktree 中的未提交代码改动与新增文件**（保留上一轮目录作为不可变历史审计快照，主仓库分支依旧零自动提交），并将历史上下文与最新评审意见一并拼入结构化执行 Prompt。
     - 任务完成进入 `ready_for_review` 时，`TicketManager.finish()` 自动将最新 Worktree 路径、分支名与 `conversation_id` 回写至 `threads` 表。
  2. **运行中 Subscription 增量事件实时投递与有界续跑波次（In-Flight Follow-up Waves）**：
     - Worker 执行期间每次心跳增量拉取当前 `Assignment` 订阅的 `Thread` 新事件，实时追加写入 `<workspace>/thread_inbox.jsonl`。
     - 当单次执行成功返回准备收尾时，Worker 检查运行期间是否收到了尚未处理的 `continued` 增量事件：若有且未超 `max_followup_waves`（默认 2 波）及总 `task_timeout` 预算，**自动在同一 Worktree 上启动补充续跑波次消化增量指令**，全部消化完毕后再进入 `ready_for_review`。

### 阶段 5：Proactive Outbox“克制的主动汇报”与外部渠道配套底座（留好真实渠道插槽）
- **涉及文件**
  - `super_agent/ports/channels.py`（新增）
  - `super_agent/application/reporting.py`（新增）
  - `super_agent/adapters/channels.py`（新增）
  - `super_agent/application/outbox.py`
  - `super_agent/server.py`
- **具体改动**
  1. **`RestrainedReportingPolicy`（非必要不打扰策略）**：
     - 静默压制（`suppressed`）：`ticket.created`、`assignment.started`、`thread.event`、人工主动取消后的 `cancelled`、以及重试预算内的 `Watchdog RECOVER`。
     - 主动汇报（`pending -> delivered`）：
       - `ready_for_review`：成果待验收（附变更文件清单、分支/Worktree、执行摘要、Artifact SHA-256）；
       - `blocked` / `clarify`：遇到权限越界、死循环/停滞、存活失联或需要人工澄清决策；
       - `failed`：重试预算耗尽或确定性不可恢复失败。
  2. **`ReportFormatter` 多渠道渲染器**：同时生成标准结构化 JSON、GitHub Issue/PR 评论 Markdown、以及飞书/IM 卡片消息体。
  3. **可靠投递状态机与渠道插槽**：
     - `OutboxDispatcher` 保留原 `notify` 进程内唤醒回调兼容性的同时，驱动 `outbound_deliveries` 队列：通过 `dedupe_key` 唯一索引确保同一里程碑绝不重复打扰人类；渠道异常时按指数退避更新 `attempts` 与 `next_retry_at`，超过 `outbox_max_attempts` 转入 `dead_letter`。
     - 内置 `LocalSinkChannel`（默认启用，写入数据库与可选 `<state_dir>/notifications.jsonl`）及 `WebhookChannelTemplate` / `GitHubCommentChannelTemplate` / `FeishuCardChannelTemplate` 骨架。
     - `server.py` 新增 `GET /api/notifications` 供查看已投递/已压制/待重试的主动汇报记录。

### 阶段 6：GitHub CI / PR / Review 多事件源接入与语义级 Watchdog
- **涉及文件**
  - `super_agent/adapters/github.py`（新增，`server.py` 兼容导出 `github_event`）
  - `super_agent/watchdog/service.py`
  - `super_agent/config.py`
- **具体改动**
  1. **GitHub Webhook 扩展**：
     - 新增 `check_run`（`completed` 且 `conclusion in ("failure", "timed_out")` → `kind="ci"`，优先关联同仓库 PR `github:{repo}#{pr}`，否则 `github:{repo}@sha:{sha12}`）；
     - 新增 `workflow_run`（`completed` 且 `conclusion in ("failure", "timed_out")` → `kind="ci"`）；
     - 新增 `pull_request`（`opened` / `reopened`）与 `pull_request_review`（`submitted`，支持 `changes_requested` 或 `@super-agent` 评论续跑既有 PR Thread）；
     - **Fork 安全隔离**：凡检测到 `head.repo.full_name != base.repo.full_name` 或 `head_repository.full_name != repository` 的外部 Fork 事件一律忽略/拒绝，防止不可信分支触发本地执行。
  2. **Watchdog 语义与进展诊断升级**：
     - **实质进展停滞（`PROGRESS_STALL`）**：新增 `progress_timeout`（可选/默认基于配置），当进程虽有外层存活心跳但长期无任何日志输出增长与文件变更时，判定为停滞并升级为 `blocked`；
     - **输出死循环检测（`LOOP_DETECTED`）**：扫描执行日志尾部，若同一非空错误/工具输出行连续重复达到 `loop_repeat_threshold`（默认 8 次），立即阻断并升级为 `blocked`；
     - **连续相同错误死锁（`REPEATED_FAILURE_DEADLOCK`）**：若同一任务自动恢复后连续多次因完全相同的归一化错误签名失败，Watchdog 停止无意义重排，直接置为 `blocked` 请求人工介入。

### 阶段 7：执行器进程树清理、工作区路径安全与全量回归测试
- **涉及文件**
  - `super_agent/runtime/executors.py`
  - `tests/test_super_agent_v03.py`（新增专项完整测试套件）
  - `README.md` / `CHANGELOG.md` / `docs/IMPLEMENTATION_LOG.md`
- **具体改动**
  1. 提取跨平台进程树终止工具 `_terminate_process_tree(process)`：Windows 下调用 `taskkill /F /T /PID`，POSIX 下启用独立进程组 `os.killpg`，彻底消除超时/取消后的残留子孙进程。
  2. 跨轮次 Worktree 文件叠加时严格跳过 `.git`、拒绝任何符号链接（`is_symlink()`）及超出目标根目录的相对路径。
  3. 编写覆盖上述全部 7 个阶段的自动化测试并执行全量 Python `unittest` 与前端 `test_dashboard.cjs` 契约验证。

---

## 3. 后续自助接入指南（预留插槽位置）

1. **接入真实 LLM（Slow Path / Router）**：
   - 位置：`super_agent/adapters/models.py` 中的 `HttpJsonModelGateway._post_json()`（或实现 `super_agent/ports/models.py` 中的 `ModelGateway.evaluate_trigger()` 并传入 `Application(..., evaluator=...)`）。
   - 配置：将 `config.local.json` 中的 `"evaluator_mode"` 设为 `"model_gateway"`，配置模型名称与端点环境变量即可，上下文裁剪、Prompt JSON Schema 与 Mandate 权限护栏已全部自动生效。
2. **接入真实外部汇报渠道（GitHub / 飞书 / Slack Webhook）**：
   - 位置：`super_agent/adapters/channels.py` 中的 `GitHubCommentChannelTemplate.send_request()` / `FeishuCardChannelTemplate.send_request()`（或实现 `super_agent/ports/channels.py` 的 `OutboundChannel.deliver()` 并注册到 `Application(..., channels=[...])`）。
   - 效果：“非必要不打扰”过滤、幂等防重 `dedupe_key`、Markdown/卡片排版、失败退避重试与死信队列均由框架自动接管。
