# Change record — CI setup and cancellation

Date — 2026-12-11

## Motivation

Public CI exposed a missing optional SDK dependency and a Linux race between job cancellation and process exit.

## Implementation

Recheck the cancellation flag while committing terminal job status under the existing job lock. Preserve terminal results on repeated cancellation. Declare the tested OpenSandbox SDK version for development checks.

## Evidence

The existing full-duplex regression checks immediate cancellation through HTTP. The Windows local suite passed before publication; public Linux CI exposed the race. The fix is verified through the same regression and the public CI matrix.
