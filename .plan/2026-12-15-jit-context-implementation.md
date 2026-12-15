# Change record: just-in-time context management (offline implementation)

Date: 2026-12-15

## Why

The direct-model Worker accumulated the entire tool conversation in every request and stored task state only implicitly. Long tasks therefore grew their input monotonically and had no structured state, dependency or checkpoint hand-off. A design hand-off specified a default-off, offline-first implementation that must not bypass authorization, cancellation, pause, heartbeat, budgets, verification or human review.

## What changed

- Added `super_agent/runtime/context/` with task state, external memory, dependency invalidation, work-set budgeting, protocol-safe assembly, checkpoints and seven controlled tools.
- `model_worker.run_tool_loop` accepts an optional context manager; without it the legacy message path is byte-for-byte unchanged. With it, oversized tool output is externalized, every tool call gets exactly one result, and a read-only follow-up instruction stops not-yet-executed side effects.
- `direct_model_executor` creates one manager per task when `context_management_enabled` is true. The flag defaults to false; existing tool registry, Mandate re-checks, sandbox, budget and snapshot verification are reused.
- SQLite and PostgreSQL gained re-entrant `ctx_*` migrations through their existing migration paths. New configuration values are token-based and range-checked.
- Extended the replay benchmark with a fixed JIT sample suite and an on/off switch, and added A01–A16 offline acceptance tests.

## Evidence

- 17 new context tests pass; full suite: 483 passed, 7 skipped. Dashboard contract, worker-control tests, direct-model tests and compileall pass.
- Both database backends were started with the additive migration; SQLite upgrade and repeated migration were checked, as were PostgreSQL migration version and context CRUD.
- Offline results and explicit limitations are in `docs/architecture/jit-context-benchmark-summary.md`. No paid model calls were made. The 40% input-token and 30% repeated-read targets are **not** demonstrated by these samples; real cost, latency and cross-process recovery remain unverified. README continues to describe the feature as a design until functional acceptance.
