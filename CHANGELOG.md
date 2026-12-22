# Changelog

## 0.7.0 — Schema V8, execution book, JIT context, direct model and cross-node reliability (2026-12-22)

- **Package/Schema**: unified package version `0.7.0` (`pyproject.toml`, `super_agent/__init__.py`); SQLite `user_version=8`, PostgreSQL `super_agent_schema_migrations=8`, `ctx_schema_version=4`. Added `docs/database-schema.md`, updated architecture, deployment and rollback notes.
- **P0.5 runtime upgrade**: live service switched from HTTP 500 to 200 with SQLite schema 6→8, three pre-upgrade SQLite backups verified, task identity/status preserved, OpenSandbox dependency recovered and real sandbox smoke passed.
- **P1 single-host reliability**: assignment ownership guards (`tasks.current_assignment_id`), trusted management finish path, conditional heartbeat/progress updates, stale-lease rejection, Windows test path/cleanup hardening, and Git long-path diagnostics.
- **P2 JIT context, long tasks and same-host recovery**: externalized memory (`ctx_info` with task/source scoped instance IDs), dependency graph and version invalidation, working-set budget/degradation, session event log with protocol/provenance checks, shadow rebuild and opt-in controlled restore (default off), asynchronous compression review, context handoff dedupe, and cost metrics.
- **P3 cross-node reliability**: fail-closed preflight (`scripts/verify_cross_node.py`, `runtime/cross_node.py`), shared budget ledger and artifact store checks, shared-dependency rechecks in workers, real PostgreSQL repository contract 23/23, two-container takeover/fault-injection drill 17/17. Cross-node takeover remains default-off; physical-host deployment acceptance is still pending.
- **Execution book v2 and direct model**: v2 execution book with step verifier and `final_gate`, `direct_model` executor with OpenSandbox tool execution, full delivery snapshots including unchanged tracked tests, delivery sandbox tests/preview for `direct_model`, review evidence manifest and sandbox `network_policy` records, tolerant judge JSON parsing with explicit `judge_diagnostics`.
- **Fixes from real-model acceptance**: serialized `git worktree add/remove` per source repository to remove Windows concurrency race; clarified `step_complete` refs/checks contract and `ARTIFACT_REFS_MISSING`; aligned `post_approval_model` across private/public repositories; fixed cross-task evidence isolation (`ctx_info` IDs, tool-result dedupe event keys and write ordering, `memory_load` root-source inheritance), protocol pairing validation before trimming, hard-dependency fail-closed checks, and project attribution for ticket summaries/context candidates. Also trimmed the synthetic archived-observations projection under input budget pressure (instead of blocking on protected references) and stopped treating it as a real user turn, fixing the intermittent A11 post-restore budget failure.
- **Phase 4–6**: verifiable progress evidence, classified recovery with bounded backoff, transparent deduplicated escalations, evaluation baseline, slow-path batching, many-to-many subscription policy, chain-of-recall, route tracing and concurrency experiments; local startup layout defaults to `--state-dir log` with one-time legacy import.
- **Known pending items**: physical two-host deployment, role separation for tool text in `REFERENCE` system messages, step-switch incremental visibility (R16), replay upper bound (R20), checkpoint overhead reporting (R21), non-Python functional adapters, usage/cache accounting, Feishu app-token platform restriction, and long-running production load/cost metrics. See `Pending.md`.

## 0.6.0 — Schema V6 and Semantic Watchdog

- Moved Router model evaluation and rolling-summary generation out of write transactions. Admission rechecks event identity and the Thread snapshot before committing.
- Made the live follow-up test wait for the executor's inbox poll. CLI and outbound HTTP versions now use the package version.
- Updated the current architecture guide for V0.6.
- **Section 6 Semantic Watchdog & In-Flight Nudge (Schema V6, `watchdog/service.py`)**:
  - Upgraded SQLite (`user_version=6`) and PostgreSQL (`super_agent_schema_migrations=6`) with `worker_nodes` cross-process liveness leases and `assignments.nudge_count` / `last_nudge_at`.
  - Added normalized soft-loop detection (`detect_semantic_soft_loop`) and optional LLM semantic goal-drift inspection (`_run_llm_semantic_check`), tiered in-flight `NUDGE` injection via the full-duplex Thread channel before escalating (`ESCALATE_LOOP` / `ESCALATE_DRIFT` / `ESCALATE_STALL`), cooldown protection, and `event_bus` real-time Watchdog broadcasts.
- **V0.6 Global Audit, Code Cleanup & README Rewrite (`__init__.py`, `store_queries.py`, `runtime/`, `README.md`)**:
  - Consolidated duplicate `safe_relative_posix_path` validation between `workspace_snapshot.py` and `opensandbox_executor.py`, hoisted inline imports across SQLite/PostgreSQL stores, throttled `realtime_events` pruning to every 100 events, extracted shared Watchdog tail-log reader helper, suppressed `NUDGE` alerts in `RestrainedReportingPolicy`, closed a late-inbox timing window in `SimulatedExecutor`, bumped `__version__` to `0.6.0`, and rewrote `README.md` for V0.6 (Schema V6).

## 0.5 — Compute, state, and execution environment separation

- **Section 5 Separation of Compute, State, and Environment (Schema V5, `runtime/workspace_snapshot.py`, `--role`)**:
  - Upgraded SQLite (`user_version=5`) and PostgreSQL (`super_agent_schema_migrations=5`) with `background_jobs`, `realtime_events`, and `threads.last_snapshot_id` (`scripts/migrate_sqlite_to_postgres.py` updated).
  - Added independent `--role` / `runtime_role` (`all`, `control-plane`, `worker`) process separation with role-scoped `StateLock`, cross-process `realtime_events` DB tailing into local SSE subscribers, persistent `BackgroundJobManager` crash recovery, and portable SHA-256-verified `WorkspaceSnapshotStore` (`artifact_store_dir`) eliminating local worker disk affinity.

## 0.4.0 — Native `--resume` + `stream-json` live injection, Global Project Memory & OpenSandbox (2026-12-09)

- **Worker `agy --resume` + Bidirectional `stream-json` (`runtime/executors.py`, `runtime/workers.py`)**:
  - `AgyCliExecutor` now passes `--resume <parent_conversation_id>` with a concise incremental prompt (`executor_resume_session=True`), maps read-only Mandates to `--mode plan`, and automatically falls back once to full-history non-resume execution if `--resume` fails.
  - Added `executor_stream_json=True` running persistent `--input-format stream-json --output-format stream-json` NDJSON sessions with live `Subscription` follow-up injection into `stdin`.
- **Cross-Thread Global Project Memory (`application/memory.py`, Schema V4)**:
  - Upgraded SQLite (`user_version=4`) and PostgreSQL (`super_agent_schema_migrations=4`) with `memory_entries`, SQLite FTS5 indexing (plus CJK bigram/keyword fallback), and `threads.summary` rolling summaries.
  - Added `MemoryService` (`PROJECT_MEMORY.md` + human-approved recall into Router Slow Path and Worker prompts) and `/api/memory` (`GET`, `POST`, `/approve`, `/archive`).
- **OpenSandbox Container Execution (`runtime/opensandbox_executor.py`, `config.opensandbox.example.json`)**:
  - Added `executor_mode="opensandbox"` with strict host environment isolation, `network_policy` (`deny_all` / `allow_llm_only` / `unrestricted`), path-traversal rejection on downloaded changes, guaranteed sandbox teardown, and Mandate read-only enforcement.
- **Multi-Vendor LLM Gateway & GitHub Poller / Outbound Channels**:
  - Added `GitHubPoller` (`POST /api/github/poll`), production `github` / `feishu` / `webhook` outbound channels (`POST /api/notifications/dispatch`, `/retry`), and multi-vendor `HttpJsonModelGateway` (`openai_compatible`, `anthropic`, `gemini`, reasoning 400 retry, `POST /api/evaluator/test`).
- **Context Organization & Token Budget (`application/context_builder.py`, `runtime/executors.py`, `adapters/models.py`)**:
  - Added `ContextBudget` priority-ordered dynamic token allocation (`router_context_token_budget`, `worker_context_token_budget`) across trigger/task, follow-ups, thread history, and project memory.
  - Added event-type-aware pre-extraction (`extract_event_excerpt` preserving CI tracebacks/tails and issue/comment head+tail), oversized sanitized payload spillover to `<workspace>/context_artifacts/` (`context_spill_threshold_chars`), and structured + optional LLM `complete_text()` semantic rolling Thread summaries (`semantic_thread_summary_enabled`).
- **Section 4.1 Full-Duplex Interaction (`application/event_bus.py`, `runtime/jobs.py`, `server.py`, `web/index.html`)**:
  - Added `ThreadEventBus` and live Server-Sent Events (`GET /api/threads/<id>/stream`, `GET /api/tasks/<id>/stream`) pushing snapshots, `thread.event`, `worker.progress`, `followup.injected`, `task.status`, and background job updates in real time.
  - Enabled mid-execution live follow-up absorption inside `SimulatedExecutor` alongside `AgyCliExecutor`'s NDJSON `stream-json` live `stdin` injection, plus `thread:<id>` fallback routing and `thread_events` timeline rendering in the chat UI.
  - Added `BackgroundJobManager` (`POST /api/threads/<id>/jobs`, `GET /api/threads/<id>/jobs`, `POST /api/jobs/<id>/cancel`) for non-blocking background jobs with streaming output and automatic Thread completion callbacks.

## 0.3.0 — Super-agent V0.3 autonomy, continuity & proactive foundations (2026-12-09)

- Added `PLAN.md` detailing the V0.3 implementation plan and plug-in slots for real LLM gateways and external Outbox channels.
- Upgraded SQLite (`user_version=3`) and PostgreSQL (`super_agent_schema_migrations=3`) schemas with `outbound_deliveries`, Thread worktree/conversation anchors, Assignment `progress_at`/`last_output_bytes`, and Evaluation `confidence`/`plan_json`.
- Implemented runtime Mandate enforcement (`super_agent/domain/mandates.py`) across Router, Dispatcher, and Executors, including deterministic rollback and `blocked` escalation on unauthorized file writes under read-only Mandates.
- Built the Slow Path / Router LLM evaluation scaffolding (`ports/models.py`, `application/context_builder.py`, `adapters/models.py`, `application/evaluation.py`) with secret redaction, JSON Schema prompt bundles, permission clamping, `clarify` / `reopened` routing, `HttpJsonModelGateway` scaffold, and deterministic fallback.
- Implemented cross-session Thread continuation (safe worktree overlay from prior iterations + Thread history & `parent_conversation_id` propagation) and bounded in-flight `Subscription` continuation waves (`thread_inbox.jsonl`).
- Built the Restrained Proactive Outbox engine (`application/reporting.py`, `ports/channels.py`, `adapters/channels.py`, `GET /api/notifications`) suppressing routine progress noise, deduplicating milestones (`ready_for_review`, `blocked`, `clarify`, `failed`), handling exponential-backoff retries / `dead_letter`, and providing `LocalSinkChannel` plus Webhook/GitHub/Feishu channel templates.
- Extended GitHub webhook normalization (`adapters/github.py`) for `check_run`, `workflow_run`, `pull_request`, and `pull_request_review` (`changes_requested`), enforcing cross-repository fork rejection.
- Upgraded `Watchdog` with `ESCALATE_STALL` (`progress_timeout`), `ESCALATE_LOOP` (repetitive output loop detection), and `ESCALATE_DEADLOCK` (repeated identical failure signature escalation).
- Hardened subprocess cleanup with cross-platform process-tree termination (`taskkill /F /T` on Windows, `os.killpg` on POSIX).


## 0.2.0 — Super-agent architecture refactor

- Kept the original Python implementation and legacy `super_agent.core` import facade.
- Split application responsibilities into Router, TicketManager, Dispatcher and a coordinating Engine facade.
- Added Thread, Ticket, Mandate, Assignment, AssignmentAttempt, Subscription, Evaluation, Outbox, Artifact and RSI records.
- Added SQLite schema v2 migration and optional PostgreSQL 19 adapter.
- Added opt-in process Executor adapter; Simulation remains the default.
- Added Thread follow-up event routing, Assignment event polling and Outbox dispatch.
- Added a standalone heartbeat Watchdog and bounded recovery behavior.
- Added RSI metrics and human-reviewed experiment records; no automatic self-modification or rollout.
- Preserved the original Dashboard and public API compatibility.

See `docs/IMPLEMENTATION_LOG.md` for per-stage implementation notes and verification results.


## 0.2.1 — S02 repository reliability (in progress)

- Added a repository-level queued-task selector.
- Added PostgreSQL transaction-scoped advisory locking for idempotent event admission across independent connections.
- Added PostgreSQL `FOR UPDATE SKIP LOCKED` for atomic task claiming across independent connections.
- Added opt-in SQLite/PostgreSQL repository contract tests for idempotency, transaction rollback, unique constraints and concurrent claims.
- Added the S02 database contract test runbook.
- PostgreSQL integration tests remain pending execution against a dedicated `*_test` database.


## 2026-11-26 — S03 首轮

- 新增 PostgreSQL custom-format 备份与 `pg_restore --list` 归档验证。
- 新增 SQLite Online Backup API 快照、完整性检查及 SHA-256 manifest。
- 新增 PostgreSQL 测试库受保护恢复脚本和 S03 runbook。
- SQLite → PostgreSQL 迁移默认改为 preflight；显式 `--apply`、空目标检查、事务回滚和行数核验。
- PostgreSQL 启动前增加数据库 readiness 检查。
