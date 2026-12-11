# Change record — Preserve worktree metadata

Date — 2026-12-11

## Motivation

Windows Python 3.10 CI found that continuation overlays attempted to copy the previous worktree's .git file. Git worktrees use a metadata file in addition to directory-based Git repositories.

## Implementation

Exclude .git files from continuation copying and assert distinct metadata for consecutive worktrees in the existing continuation regression.

## Evidence

The previous implementation only excluded .git directories. The public Windows CI traceback identified copying .git as the failure. Verification uses the continuation regression and the cross-platform CI matrix.
