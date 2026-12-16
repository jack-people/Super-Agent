# Separate routing, execution and verification

Date — 2026-12-16

## Motivation

Task routing needs a narrower tool set than implementation. Delivery decisions need evidence independent of the Worker summary.

## Implementation

Configure role permissions and optional bounded corrections. The verifier can inspect a scoped snapshot and run fixed checks in an offline sandbox. Corrections reuse the same worktree, task deadline and token budget. The report records review history.

## Evidence

Regression cases cover authorization, isolated checks, incorrect approvals, bounded retries, unavailable verification and out-of-scope reads. An integration exercise confirmed correction of a compile-valid but incorrect result.
