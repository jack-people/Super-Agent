# Worker tools, batches 06 and 07

## Why

Enable multi-file edits and fixed Python checks without granting arbitrary command execution. Keep long outputs available within the current attempt.

## Changes

Register apply_patch, run_check and read_artifact. Check file versions before patching and roll back failed writes. Check a disposable sandbox copy and invalidate stale evidence. Cache reads, listings and searches per task. Exclude Git worktree pointer files.

## Verification

Regression tests cover patch conflicts and rollback, permissions, sandbox isolation, snapshot matching, output pagination and cache invalidation. The tests use sandbox doubles. Live provider and sandbox performance still require separate evaluation.