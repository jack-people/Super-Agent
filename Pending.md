# Known limitations

## Executor startup banners and sandbox networking (2026-12-27)

- **Resolved.** The CLI previously described `direct_model` as a local process. The dashboard host and standalone worker now identify the effective startup mode and distinguish OpenSandbox tools from host commands. A control plane displays the configured mode and zero local workers. Verified with 16 isolated launches covering all five execution modes, saved selections, and control-plane startup.
- **Open.** For `allow_llm_only`, the current OpenSandbox SDK adapter produces a default-allow policy with an empty egress list. The banner flags this limitation. Check the deployment's egress controls before relying on a model-only restriction. The next step is to define trusted destinations and verify both permitted and denied connections in an isolated environment.

## Cross-node takeover validation (2026-12-22)

- Cross-node startup and per-assignment dependency checks now reject unusable PostgreSQL, missing or invalid shared directories, malformed budget ledgers, and non-Git baselines. Workers use the configured shared ledger and output location; missing shared ledgers are never recreated.
- Focused tests 17/17, real dedicated PostgreSQL integration plus repository contracts 23/23, and a two-container takeover/fault drill 17/17 passed. The drill used independent private volumes, one disposable PostgreSQL database, shared synthetic storage and scripted model/sandbox fixtures. All test containers, networks and volumes were removed.
- Cross-node execution stays off by default. Multi-host target-deployment storage locking, network failover and rollout validation remain an operational acceptance requirement. Full local and public CI verification pending.

## P2 checkpoint boundary and Windows test isolation (2026-12-21)

- Active checkpoint recovery, continued saves, and log pruning now reject missing history references and missing or out-of-range session anchors. Ordinary empty history cannot replace an unverifiable checkpoint; authorized reset boundaries remain supported. New regression cases verify all persisted evidence is retained.
- The Windows temporary-root test fixture preserves unrelated environment entries, including empty Git configuration values; the subprocess regression passes.
- The full local rerun recorded 811 passes, six skips, and one A11 run blocked by its existing hard context budget. Nine isolated A11 reruns passed, and the standalone P2 suite passed 80/80. The intermittent protective stop remains under observation; the budget threshold and assertions are unchanged. PostgreSQL dedicated-database repository tests passed 22/22. Public CI 50800724426 passed on all four platforms; frontend was path-skipped.

Updated 2026-12-21.

## P2 rework round 3: strict checkpoint-history provenance (2026-12-21; executor verification complete, independent acceptance pending)

- **R1 fixed.** Checkpoint-history provenance is now validated against the caller's complete task id, version segment and the actual loaded content digest (`<task_id>:checkpoint_history_v2:<sha256(content)[:24]>`). Task ids containing the marker, misplaced markers, malformed suffixes and foreign task references no longer receive v2 identity; a well-formed v2 reference whose digest no longer matches the content is reported as `v2_digest_mismatch` and is refused for restore, continued saves and pruning while read-only shadow comparison can still surface the difference. Rebuild, continued-save and prune paths share the same check.
- **R2 fixed.** `prune` verifies the active checkpoint history before checking its cursor; suspicious or digest-mismatched history, or a checkpoint without a usable cursor (`last_seq=0`), returns 0 and keeps all original events, checkpoints and artifacts. Pruning without a checkpoint keeps the previous retention behaviour.
- **R3 fixed.** `save_checkpoint(history=...)` rejects explicit non-empty bare history with `history_provenance_unverified`; only the internally validated progress projection can write a v2 history artifact. Explicit empty boundaries and fresh-start resets remain legal, and new-format complete 199/200/201 tool groups still restore and prune normally.
- **Verification.** Before/after reproductions are in `out/p2_rework_r3/before/` and `after/`; the targeted legacy/strict-provenance suite passes 19 tests, the full P2 suite passes 77 tests, the full Python suite passes 814 tests (8 skipped), and dashboard and Windows startup-script checks exit 0. A first P2 run failed only the pre-existing shadow tamper assertion under a naive strict check; the digest-mismatch classification restored shadow detection without weakening assertions, and the failure log is retained. Dual-repository secret precheck and pushes completed: code commits private `c48789d`, public `e324995`, followed by documentation commits private `89a092d`, public `4bbaeee`. Public CI run [50763760069](https://github.com/jack-people/Super-Agent/actions/runs/50763760069) for the code commit succeeded across all jobs (`frontend` skipped by design), and documentation CI run [50770645715](https://github.com/jack-people/Super-Agent/actions/runs/50770645715) succeeded (test matrix skipped by path filtering); private CI is manual-dispatch only and was not run. P3 was not started, no production service was restarted and no real history database or effective configuration was modified; controlled restore remains off by default. Independent Codex re-review is pending.

## P2 rework round 2: legacy truncated checkpoints rejected (2026-12-21; executor verification complete, independent acceptance pending)

- **Root cause.** Checkpoints persisted by old build `dd474cf` could hold a truncated tool group (201 calls, 200 results after the old 200-item cap). Restored as initial history, the group bypassed the per-event completeness marker because no events were replayed after the checkpoint, and the truncated group projected onto itself, so restore was incorrectly allowed.
- **Fix.** Checkpoint history provenance is now carried by the artifact reference prefix and verified on every path that trusts persisted history: history projection, rebuild, continued checkpoint saves and log pruning. Bare-list history of unknown provenance containing a group with exactly 200 tool calls (the legacy truncation signature) is conservatively rejected with `legacy_truncation_suspected` and `restore_allowed=False`; writing a new-format marker onto legacy history to whitewash it is not possible. New-format, fully paired 200-call groups still restore normally, and history content stays a bare list so existing readers and tamper drills keep working. No real history database was rewritten; controlled restore remains off by default.
- **Coverage.** An offline legacy-format fixture (reproducible without the old build) covers the three scenarios: old events still present, events already pruned, and a second restart from the persisted checkpoint, plus continued-save and prune gates. The legitimate new-format 200-call group restores across processes; 199/201 boundaries do not regress.
- **Cost instrumentation.** The regular metrics collection now also records pre-interruption tokens (`review_tokens`, `main_prompt_tokens`, `main_completion_tokens`) and main-request bytes (`request_bytes_total`) in `cost_phases.pre_restore` and the `full_task` totals.
- **Verification.** P2 suite 65/65, full suite 802 tests OK (8 skipped), targeted session-log suites 55 tests, and the before/after reproduction all pass locally. The dual-repository secret precheck passed and both pushes completed: private `3224976`, public `4dd84d6`. Public CI run [50749450042](https://github.com/jack-people/Super-Agent/actions/runs/50749450042) succeeded across all jobs (`frontend` skipped by design); private CI is manual-dispatch only and was not run. Independent Codex re-review is pending. P3 was not started, no production service was restarted and no real history database was modified.

## P2 independent-review round 1 rework (2026-12-21; executor verification complete, independent acceptance pending)

- **LF restore mismatch resolved.** The first divergence was in round 35 compaction review ordering: two equal-length observations inherited different insertion order in live and restored states. The review batch key is now deterministic across serialization. LF and CRLF are both parameterized with control/restore comparisons on the same input; restored rounds 35–50 match the uninterrupted control digest-by-digest. Input format was not pinned and assertions were not weakened.
- **Oversized tool groups now fail closed.** The session log no longer silently trims protocol lists at 200 items. New entries carry a completeness marker; legacy 200-call groups without the marker are conservatively rejected. Boundary tests cover 199, 200 and 201 calls, missing results, duplicates, sensitive payloads, restart behavior and persistence-only shadow rebuild.
- **Continuous acceptance chain and cost scope added.** One test now covers HTTP submission, compaction, user supplement, process interruption after round 34, restore and final delivery. Cost reporting separates the 16 restored rounds from the full 50-round task and excludes tool schemas, review payloads, output reservation and persisted bytes from `request_bytes`.
- **Verification.** P2 suite 58/58, LF/CRLF long-task 2/2, clean full suite 792 tests OK (8 skipped), metrics 4×3 samples, dashboard and startup-script checks passed. Private commit `ee92d09` and public commit `9f7d06d` were pushed after the dual-repository secret check; later commits are documentation-only. A transient GitHub TLS error stopped the first documentation push before either remote advanced; the protected push was retried successfully. Public CI runs [50727459564](https://github.com/jack-people/Super-Agent/actions/runs/50727459564) and [50732987530](https://github.com/jack-people/Super-Agent/actions/runs/50732987530) both succeeded, with `frontend` skipped by design. Private CI remains anonymous-unreadable and needs an authorized account. Paid models, production services, real PostgreSQL and cross-node drills remain out of scope.

## P1 single-machine task reliability (2026-12-19; local simulation verified, real-environment and PostgreSQL contracts still open)

- **PostgreSQL shared contract tests were skipped in this round.** `tests/test_repository_contract.py` requires `SUPER_AGENT_TEST_DATABASE_URL` to point at a dedicated `*_test` database; without it `PostgreSQLRepositoryContractTests.setUpClass` skips (22 tests: 21 passed, 1 skipped). The new nullable `tasks.current_assignment_id` column (migration version 8), assignment-ownership guards and conditional heartbeat/progress updates have only been exercised on SQLite. Next: configure an isolated PostgreSQL `*_test` database and run the contract suite to verify conditional updates, transactions and migration. Do not use a production database.
- **Real-environment verification was not executed and must be reported separately.** P1 concurrency, lease-loss, interruption-recovery, budget and HTTP-flow checks used scripted model doubles, a directory-backed sandbox double and temporary state directories only. Paid models, real OpenSandbox disconnect/replacement injection, real message delivery and real PostgreSQL are out of scope for this round and must not be marked as passed. Running services (main service and Feishu adapter, started 2026-12-17) were not restarted; the pre-existing `/api/status` HTTP 500 issue remains tracked.
- **Snapshot manifest digest mismatch on delivery export, fixed (2026-12-19).** `ToolArtifacts.manifest` verified snapshot digests without the manifest `owner` block that `WorkspaceSnapshotStore.capture` includes, so review export/delivery recovery for committed results failed with a digest mismatch. The manifest check now passes the optional `owner` dict to `_compute_manifest_digest`, matching `WorkspaceSnapshotStore.restore`; legacy manifests without `owner` keep the old digest computation. Verified by the P1 recovery drill, `test_delivery.py` (6 tests) and the final full suite.
- **Windows worktree cleanup contention was not reproduced in this round.** The new rename-then-delete check for temporary workspaces passed across 20-round concurrency runs and the final full suite with no WinError 32; historical leftovers were not touched. Continue observing handle release timing under concurrency.

## S3–S6 combined sync (2026-12-18; code committed to both repositories; real cross-node drill not run)

- Done — The S3 durable session log, S4 conservative in-harness sandbox replacement, S5 same-host cross-process takeover, S6 cross-node preflight and operations runbook were completed with code, tests, configuration and change records in the source workspace and synchronized to the private and public checkouts. Records: `.plan/2026-12-18-s3-session-log.md`, `.plan/2026-12-18-s4-sandbox-replacement.md`, `.plan/2026-12-18-s5-process-takeover.md`, `.plan/2026-12-18-s6-cross-node-runbook.md`.
- Verification — The clean public checkout ran the full suite from the repository root: 680 tests, `OK (skipped=8)`. Targeted runs: `test_direct_model_executor` 31, `test_execution_book_scenario` 2 and `test_sandbox_replacement_e2e` 3 all pass. The private checkout ran 680 tests with 4 failures, 8 skipped and 0 errors; those four failures are the pre-existing local `post_approval_model` model-identity difference and are unrelated to S3–S6. SQLite and isolated PostgreSQL coverage for the session log, atomic epochs, conditional leases and the two-process r3 drill are recorded in the individual change records.
- Sync — Code commits: private `3e47a81`, public `13d418a`. The local-only `post_approval_model` hook remains stripped in public, but public now keeps `case_verifier=self.case_verifier` because final v2 per-case review depends on that injectable verifier seam; it is not a local model hook. All synchronized files are normalized to CRLF per the existing convention.
- Still open — Real OpenSandbox fault injection, the full PostgreSQL five-point takeover drill, a two-node drill with different roots and real OpenSandbox (A offline / B takeover), one-by-one loss of snapshot/artifact/DB/budget, real model/channel/cost/performance samples and the cross-ticket W2 drill are not executed and must not be marked as passed. S3 log writing, S4 replacement, S5 takeover and S6 cross-node are all default-off and independently reversible.
- Updated 2026-12-18.

## S2 shorter first-inference wait (2026-12-18; local policies and synchronization barriers pass; real-environment performance not measured)

- Done — Added `direct_model_sandbox_start` (`eager`/`parallel`/`lazy`, default `eager`; invalid values are rejected in config loading and policy normalization). Tool descriptions are separated from runtime context: registry and prompt generation no longer need a sandbox id, every tool declares whether it needs the main sandbox and whether it can have side effects, and unclassified tools wait conservatively. Worktree preparation, fixed-baseline verification and upload-bundle freeze still happen before the model/background preparation; parallel creates and uploads in a bounded background pool while the model starts, and lazy creates on first sandbox need. Every sandbox consumer uses the current-generation handle; authorization, cancellation and deadline are re-checked before tool execution, so cancel/pause/timeout cannot bypass the existing gates. A preparation failure returns `SANDBOX_UNAVAILABLE`, blocks tools and delivery, keeps the upload bundle as an artifact copy and records actual model consumption; the report adds `sandbox_start`/`sandbox_prepare_failed`. A zero-creation exit is allowed only for lazy, no sandbox started, explicit `allow_no_workspace`, no write tools and no JIT checkpoint/intents. Record: `.plan/2026-12-18-s2-sandbox-start.md`.
- Verification — `test_sandbox_start.py`: all 15 tests pass, including a synchronization barrier proving the model request precedes upload completion and real file operations follow it, zero creations for a compliant lazy sample, one creation for two concurrent requests, no-tool/first-turn multi-tool/cancel/timeout/review retry/unbounded tasks and independent fallback to eager. `test_sandbox_session.py` 12, tool/runtime suites 122 (4 skipped), worker/review/recovery suites 58 pass. Full suite from the repository root: 648 tests, 4 failures (same pre-existing model-identity subtests), 7 skipped, 0 errors; source-copy `test_direct_model_executor.py` has 31 tests with those same 4 failures.
- Still open — Real OpenSandbox p50 for first model request, first-tool and end-to-end p95, cost and concurrency peaks for parallel are not measured, so rollout thresholds are not locked; W3 real-environment re-verification, S3–S6 and cross-node work remain. The default stays eager; parallel/lazy require explicit task or config opt-in.
- Sync — Private `43ee6c6`, public `89192c1`; `scripts/push_both.py` secret checks passed and both pushes succeeded. Checkout-specific targeted suites (58 tests) passed in both repositories; the clean public checkout passed the full suite (646 tests, 7 skipped). Public CI run 50234072853 (commit `89192c1`) succeeded across all jobs; private CI is not anonymously queryable.
- Updated 2026-12-18.

## W1–W3 remaining acceptance items (2026-12-18; local suites and isolated PostgreSQL pass; cross-node not run)

- Done — Completed the remaining items from the W1–W3 repair plan. Router now records `base_commit` and an immutable `resume_authorization` (source ticket, project, binding version, base commit, repository, actor, snapshot id/digest) in the approval plan and verifies the source version. Dispatcher re-verifies the source at claim time (existence, repository/actor/project, binding version, fixed baseline, `project_access`, same work item, snapshot drift, recoverability), blocks via `_block_after_claim` closing subscriptions on failure, and switches the whole source record back to B when B has its own checkpoint; `DeliveryReview._previous` re-checks the recorded authorization and snapshot. Snapshot capture raises `WorkspaceSnapshotIncomplete` on capacity overflow, symlinks, unsafe paths, or unreadable files; executors record a sanitized reason and mark the snapshot non-resumable. Restore now verifies binding version, caller-supplied trusted digest, request id, manifest identity/completeness/conflicts/escapes/junctions before writing and rolls back partial writes; JIT checkpoint restore checks the current ticket and binding. `ensure_no_reparse_components` and `verified_linked_worktree` reject reparse points, paths nested in the project repository, and detached HEAD; reuse/inheritance require HEAD to equal the fixed baseline, and failed restores discard the newly created worktree. Added `task_baseline_migrations`, empty-baseline inventory groups, and evidence-based conditional backfill (unique approval or same-version execution record, or explicit operator confirmation) that stores the source, keeps conflicts/no-evidence pending, and is idempotent. Record: `.plan/2026-12-18-w1-w2-w3-remaining-acceptance.md`.
- Verification — `test_workspace_binding.py` 12, `test_authorization_chain.py` 4, `test_project_migration.py` 3, `test_recovery_routing.py` 13, `test_delivery.py` 6, `test_resume_safety.py` 5, `test_acceptance_review.py` 8, `test_jit_context.py` 18 (1 skipped), `test_project_scope.py` 4 tests pass. Source-copy `test_direct_model_executor.py`: 31 tests with the same 4 pre-existing model-identity subtest failures. Full regression: 633 tests, 4 failures, 7 skipped, 0 errors. Repository contract: 40 tests pass against a disposable isolated PostgreSQL 15 container (synthetic credentials, `super_agent_test`, removed afterwards), plus a verified idempotent migration/backfill run on a clean schema.
- Still open — Real two-node/cross-process cross-node workspace and shared-state takeover was not executed (no second node locally; needs a dedicated environment); Router still reads the project Git HEAD inside the write transaction (the out-of-transaction prefetch optimization is not implemented; pinning correctness and race exit conditions are covered by tests).
- Sync — Private `e6d3046`, public `515f7a7`; `scripts/push_both.py` secret checks passed and both pushes succeeded. Public checkout targeted rerun of `test_workspace_binding`, `test_authorization_chain` and `test_project_migration` (19 tests) passed. Public CI run 50220485930 (commit `515f7a7`) succeeded across all jobs; private CI is not anonymously queryable.
- Updated 2026-12-18.

## Sandbox session lifecycle extraction (S1, 2026-12-17; eager equivalence verified)

- Done — Added `super_agent/runtime/sandbox_session.py` and migrated the DirectModelExecutor main sandbox (create, upload, export, release) to a per-round `SandboxSession` with an explicit state machine, single preparation shared by concurrent waiters, ownership registration before upload, idempotent close, retryable cleanup records for failed deletes verified by owner, alerts for creates without an id, and generation-bound handles that discard stale or late results. Temporary check containers remain independently created and cleaned.
- Verification — A before/after probe over normal, cancel, upload-error and review-revision paths produced identical sandbox call order, tool schemas, changed files, review verdicts and result fields. `tests/test_sandbox_session.py` (12 tests) passes; `tests/test_direct_model_executor.py` adds an upload-failure cleanup test. Full regression: 622 tests, 4 known source-copy model-identity subtest failures, 7 skips, 0 errors. Startup timing, workspace binding, recovery routing, JIT context and worker tests pass.
- Not yet done — Workspace probe regression assertions (authorization chain, snapshot tampering, historical empty baseline), S2–S6 (parallel/lazy start, session log, sandbox replacement, takeover, cross-node), and real OpenSandbox performance re-measurement. The cleanup registry is process-local.
- Sync — Private `960875b`, public `4d9c88a`; `push_both.py` secret checks passed and both pushes succeeded. Public CI run 50215290779 for final commit `26b3d78` succeeded across all jobs; private CI is not anonymously queryable.
- Plan record — `.plan/2026-12-17-s1-sandbox-session.md`.
- Updated 2026-12-17.


## Workspace probe regressions (first batch, 2026-12-17; remaining scenarios pending)

- Done — Added three explicit-assertion regressions to `tests/test_workspace_binding.py` (9 tests pass in total), turning the passing `s0_approval_probe.py` and `s0_workspace_probe.py` paths into durable tests: approval pins the base commit across restart, HEAD move and duplicate approval; empty base commit and invalid commit are blocked; linked-worktree same-ticket reuse, cross-ticket inheritance, other-ticket/wrong-branch/foreign-repo rejections; same-ticket and authorized-source snapshot restore with cross-project rejection. No production code changed. Record: `.plan/2026-12-17-workspace-probe-regressions.md`.
- Still open (W1–W3 are not finally closed) — End-to-end Router→Dispatcher A→B→B authorization chain with the original worktree isolated; snapshot trusted digest, binding version, tampering and incomplete manifests; historical empty-baseline migration, project rebinding, unavailable commit and delivery diff consistency; managed-path reparse points and out-of-bounds paths; cross-node workspaces and PostgreSQL.
- Sync — Private `bcfa080`, public `26b3d78`; `push_both.py` secret checks passed and both pushes succeeded. Public CI run 50215290779 (commit `26b3d78`) succeeded across all jobs; private CI is not anonymously queryable.
- Updated 2026-12-17.

## Workspace isolation and execution isolation (Stage D)

- Status — Implemented; local regression and public CI are green; real-service acceptance is still pending.
- Observation — Project-scoped tasks now pin a trusted repository and fixed base commit, snapshots carry ownership metadata, agy resume fallback is limited to explicit session errors with no side effects, and background jobs and memory recall are project-scoped. Unprovable bindings block the task instead of falling back to a global repository.
- Verification — 11 new offline tests pass; full regression: 593 tests, 8 skips, `OK`. Targeted rerun of 151 tests passed (1 skip). Stage A/B/C regressions fixed: migration order, manual-source memory gate, tool-planning actor contract, explicit resume/amendment targets, legacy workspace-mode config test, subscription race, pause release, and memory approval `candidate_project` 500. Both checkouts reran 19 targeted regressions and passed.
- Sync — Private commit `7f20b4e`, public commit `75ceb7c`; `push_both.py` secret checks passed and both pushes succeeded; both worktrees clean and tracking `origin/main`.
- CI — Run `50031021892` (commit `75ceb7c`) completed success: Ubuntu/Windows Python 3.10/3.12 tests, `checks`, and `docker` all succeeded; `frontend` skipped by path filtering. Earlier failure `50021148494` is superseded. Private CI is not anonymously queryable.
- Impact — Local regression and public CI are green; real model, business-database restart, real-channel, and cross-node recovery acceptance have not been executed.
- Next step — Run authorized integration acceptance; Stage E (channels and UI, T26–T30) can proceed separately.
- Plan record — `.plan/2026-12-17-stage-d-file-execution-isolation.md`.

## Channels and UI (Stage E, 2026-12-17; local regression green, real acceptance pending)

- Status — Implemented T26–T30 per `.plan/2026-12-17-stage-e-channel-ui.md`. Wired ProjectService into Application and added project-selection and recovery-candidate APIs; channel-to-project mapping is applied centrally in Engine.receive (manual/Feishu/GitHub); receipts are scoped by actor/project/thread with idempotent payload-conflict semantics preserved; the web UI adds a project selector and project-qualified pending/draft context so a receipt from project A never updates project B's conversation.
- Basis — Stages A–D built the backend capabilities but lacked channel/UI wiring: source review confirmed Application did not assemble ProjectService, the server had no project endpoints, inbox receipts were not scope-bound, `channel_project_mappings` was unused, and web payloads carried no `project_id`.
- Verification — Added `tests/test_channel_scope.py` (11), `tests/test_async_intake.py` (+1 HTTP receipt scope), `tests/test_dashboard.cjs` (+2 UI isolation); full regression 603 tests passed (8 skips), `node tests/test_dashboard.cjs` and `compileall` passed.
- Sync — Private commit `520004d`, public commit `727fdfe`; `push_both.py` secret checks passed, hooks installed, both pushes succeeded; both worktrees clean and matching origin/main. Both checkouts reran 16 targeted regressions and the UI test successfully.
- CI — Public CI pending confirmation: `gh` is unavailable locally and the anonymous GitHub API returned HTTP 403 (rate limited), so no conclusion was obtained; private CI is not anonymously queryable.
- Boundaries (not accepted) — Project endpoints use the local shared token/cookie (trusted single-user local mode); multi-user isolation is not claimed. Real Feishu group/GitHub identity mapping, real-channel receipts, and real models are not tested. The web actor is a query dimension only; authority is enforced server-side via project_access.
- Updated 2026-12-17.

## Release acceptance (Stage F, 2026-12-17; local regression and isolated PostgreSQL rehearsal green, real acceptance and CI pending)

- Done — Completed stages A–F acceptance per `.plan/2026-12-17-stage-f-release-acceptance.md`; added the public release guide `docs/workspace-isolation-release.md` (data-structure diff, upgrade preview, project registration and channel mapping, permission matrix, backup/restore/rollback, three user paths, evidence index, limitations).
- Verification — Full regression `python -B -m unittest discover -s tests` 606 passed (8 skips, up from the stage-E baseline of 603); UI test and `compileall` passed; 26 key recovery cases passed. Isolated PostgreSQL 15 rehearsal (synthetic credentials, `super_agent_test`, disposed afterwards): 40 repository-contract cases passed; double idempotent migration, legacy dry-run inventory, and repeated application all passed; all six new tables present.
- Fixed during rehearsal — Two PostgreSQL-only defects: (1) `tests/test_repository_contract.py` called `migrate_work_items(db)` with the default sqlite backend, issuing `PRAGMA`; (2) `inventory_legacy_data` used a literal `%` in `LIKE '%"requirements"%'`, parsed as a placeholder by psycopg. The production path `PostgresStore._migrate()` was already correct; both are now covered by regressions.
- Publication (dual-repo sync complete, 2026-12-17) — Code and docs pushed (private final `70188b0`, public final `e719217`); `push_both.py` secret checks passed, hooks installed, both worktrees clean and matching origin/main. Public CI: stage F code commit `e719217` (run 50043104611) all jobs success — checks, docker, tests (ubuntu/windows × 3.10/3.12); frontend path-filtered out (UI tests are in the full regression). First run 50041644822 failed `checks` because the release guide linked to `docs/implementation/S03-...`, not published publicly — changed to a public `installation.md` link plus plain-text internal reference; a follow-up test-touching commit triggered the full green matrix. Stage E commits `727fdfe` (50037127242) and `bdba97a` (50037573559) also success. Private CI is not anonymously queryable.
- Not accepted — Real paid models, real Feishu/GitHub channel receipts, business-DB restart backfill, and cross-node/multi-worker takeover with shared snapshots are untested. Local regression and the isolated PG rehearsal do not replace remote CI. Next: perform authorized integration acceptance and recheck the stage F fix commit's CI.
- Updated 2026-12-17.

## Execution book (v2) and per-case verification

- Status — Open; disabled by default (`planner_model` is empty).
- Observation — v2 tasks add an approved execution book, isolated initial planning, per-case host verification and repair steps. Offline tests pass, including an Application-level scenario and rollback validation of an approved book.
- Impact — Blocked question/reply resume and a web view of the full book are not implemented; the `dashboard_dom` profile has no adapter and is reported unsupported; PostgreSQL migration and real-model/browser acceptance remain unverified.
- CI note — The first code commit had one Ubuntu 3.12 full-regression failure whose log requires repository access; the final commit rerun 50000980289 passed all jobs (Status Success), so the earlier failure appears transient.
- Next step — Validate with real models, add blocked-resume and browser support, rerun CI with repository access, and publish integration evidence.
## Optional service integration

- Status — Open.
- Observation — PostgreSQL, OpenSandbox, and Feishu require separately configured services and credentials.
- Impact — Offline CI does not establish production readiness for these external integrations.
- Next step — Maintain dedicated integration environments and publish reproducible results.

## Optional executor deployment

- Status — Open.
- Observation — Source installers, a wheel, and Compose deployment are available. Real executors still need an external coding agent or OpenSandbox service and a target Git workspace.
- Impact — Enabling real execution requires environment-specific configuration.
- Next step — Expand reproducible real-executor deployment examples and integration coverage.

## Aider 沙箱源码发现与零变更验收

- 状态：代码修复已验证
- 更新日期：2026-12-11
- 现象与影响：Aider 没有源码上下文，返回补充信息请求，但零变更被误报为待验收。
- 原因：容器没有源码 Git 索引，旧配置禁用仓库地图，完成判定仅检查退出码。
- 处理与验证：容器临时索引支持文件发现并排除运行缓存，禁用自动提交；Aider 可写任务零变更标记 blocked，保留只读结果。132 项回归有 1 项跳过，受限环境的两项失败在宿主复核通过。真实模型沙箱源码修改及结果断言通过。
- 下一步：已有进程需重启加载；续接任务请使用原话题并给出目标源码，新的话题不会自动关联旧任务。历史零变更通知不能证明实现已交付。

## 飞书即时收件回执与零变更通知

- 状态：代码已修改，待运行环境重启后确认飞书回执
- 更新日期：2026-12-11
- 现象与影响：飞书消息没有即时收件回复；零变更任务显示通用阻断，用户不知道如何继续。
- 已验证原因：飞书入口仅持久化并转交路由；Aider 已实际运行且看到仓库文件，但未找到可继续的象棋实现，退出码为 0 且变更为零。
- 处理：独立派发并去重收件回执；零变更提示用户在原话题给出源码路径或从头开发的目标。
- 下一步：重启服务后用授权飞书账号验证即时回执。续接任务需提供已有源码路径，或明确从头开发的目标。

## OpenSandbox 漏回传子目录文件

- 状态：代码修复，真实沙箱回传验证通过
- 更新日期：2026-12-11
- 现象与影响：Aider 报告已应用嵌套路径的文件，但独立工作区没有变更，任务被判定为阻断。
- 已验证原因：OpenSandbox 1.3 在省略目录深度时只列第一层。真实沙箱在同一测试中只回传根目录文件，遗漏已有子目录文件和新建的三层路径。
- 处理与验证：显式递归读取目录，在超过深度或大小上限时报告错误；SDK 回归通过，真实沙箱成功读回三层路径文件。
- 下一步：重启运行中的服务加载修复。已销毁的旧容器需重新执行任务。

## 进度查询误派发 OpenSandbox

- 状态：代码修复，待服务重启后验证真实飞书回包
- 更新日期：2026-12-11
- 现象：询问象棋开发进度时创建了只读沙箱任务，页面显示零变更、待验收，没有回答任务进度。
- 影响：额外占用执行资源，且可能将只读查询误认为新的交付。
- 已验证原因：明确进度查询没有直接读取任务的路径，先经过通用评估或活跃任务续接。
- 处理：明确进度问句在授权后直接查询已有任务并走答复通道。新飞书话题仅按名称查询同一会话、同一发起人的任务。
- 下一步：重启并验证同样的进度问句直接获得答复。此前独立重跑的产物在本地工作区，需要在服务内提交开发任务才有对应任务状态。

## 公共 Windows CI 的 OpenSandbox SDK 启动断言波动

- 状态：已修复启动同步，待远端验证
- 更新日期：2026-12-11
- 现象：公共仓库最终提交的 Windows Python 3.12 完整回归中，OpenSandbox SDK 后台循环的启动断言失败。
- 影响：该次 Windows CI 未通过；同一轮其他平台的结果单独检查。
- 已验证：失败用例是 test_client_maps_sdk_calls_and_network_policy。进度查询专项回归通过，相关改动未修改 SDK 启动代码。
- 处理：Windows 3.12 复跑仍失败；构造函数等待后台循环发送就绪信号后再返回。
- 下一步：验证远端 Windows 回归。

## Tool system refactor — first round (Batch 01–05)

- Status — Open (follow-up batches and environment checks remain).
- Observation — The direct-model executor now uses a task-scoped tool registry. `workspace.write` no longer implies command execution: `run_command` requires `commands.run` plus `workspace.write`, and `checks.run` currently maps to no tool. `config.local.json` files written before this change lose `run_command` until `commands.run` is added explicitly. Controlled checks (`run_check`), `apply_patch`, output artifacts and the evaluation baseline are not implemented yet.
- Impact — Trusted development configurations need an explicit `commands.run` migration. Read-only and write-only tasks keep file and search tools but cannot run commands.
- Next step — Add `commands.run` to trusted local configurations as described in `config/README.md`, and continue with Batch 06–10 in the implementation plan.
- 同步与验证（2026-12-15）：私有 main `efecbd7` 与公共 main `1d381f0` 已推送；公共仓库 Python 450 项通过、4 项跳过（3 项 Windows 符号链接权限、1 项未设置 `SUPER_AGENT_TEST_DATABASE_URL`），`node tests/test_dashboard.cjs` PASS；远端 CI 运行 49520057342（代码提交 1d381f0）、49521318050（记录提交 6680cec）与 49528072654（最终 head f949fd0）的 tests（ubuntu/windows × Python 3.10/3.12）与 docker 全部 success；私有仓库最终 head 为 809ef4e（CI 运行 49528043531 全 success）。

## 直连模型输出截断导致整轮执行作废

- 状态：代码已修复，待重启服务后用真实模型确认
- 更新日期：2026-12-16
- 现象：直连模型执行器的一次回复在输出上限处被截断且没有工具调用时，整个任务立即失败，此前完成的轮次全部作废；执行报告中的步数、工具调用次数和 Token 用量全部记为 0。
- 已验证原因：工具循环对这种回复直接抛出异常；执行器只在循环正常返回时读取步数与用量。
- 处理：截断回复不再终止任务，程序丢弃不完整内容并提示模型拆分大文件后继续，连续两次截断才阻断；模型请求异常时保留已完成轮次与用量；工具参数被截断时返回 `OUTPUT_TRUNCATED` 错误码。开启思考模式或需要一次写入较大文件时，建议把 `executor_max_tokens` 调高（默认 4096，上限 32768）。
- 验证依据：新增 4 项测试；`python -B -m unittest discover -s tests` 498 项通过（7 项跳过）；`node tests/test_dashboard.cjs` 通过。全部使用模拟模型与本地沙箱替身。

## run_check 把「启动目录不存在」归类为依赖缺失

- 状态：待处理
- 更新日期：2026-12-16
- 现象：工作区根目录没有 `tests/` 时，`run_check(python_unittest)` 返回 `dependency_missing`，检查结论失真。
- 已验证原因：固定检查命令 `python3 -B -m unittest discover -s tests` 在工作区根目录执行，启动目录不存在时抛出 `ImportError: Start directory is not importable`，被关键词归类判为依赖缺失。
- 下一步：让固定检查在项目子目录执行，或把「启动目录不存在」与「依赖缺失」分开归类；非 Python 任务需要不依赖 Python 单元测试的验收方式。

## P0 execution rights follow-up (2026-12-18)

S5 switch and lease-loss fixes are implemented. Full PostgreSQL five-point takeover and dual-node fault drills remain open. Next: run those drills and confirm late writes and delivery are rejected.
