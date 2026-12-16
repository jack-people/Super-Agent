# Optional task and sandbox expiration

Date — 2026-12-16

## Motivation

Long-running Workers can outlive a fixed deadline or a sandbox lifetime. Evaluator requests may also need longer waits.

## Implementation

Allow null task and sandbox limits, keep explicit cleanup and preserve the existing defaults. Accept evaluator request timeouts up to one hour and maintain heartbeats during delivery review.

## Evidence

Tests cover unbounded deadlines, sandbox destruction on cancellation, SDK options and both evaluator call paths. A live sandbox reported no expiration, ran a command and was destroyed. Process crashes can leave non-expiring sandboxes behind.
