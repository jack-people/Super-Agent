# Separate Worker inference and delivery review

Date — 2026-12-16

## Motivation

Running a tool model separately from the router requires independent endpoints and credentials.

## Implementation

Support an optional Worker endpoint, independent authentication and a nullable request timeout. An opt-in evaluator review can block delivery after local checks. Existing settings remain compatible.

## Evidence

Regression cases cover credential separation, legacy settings, unbounded requests, approval, rejection, malformed decisions and service failure. The evaluator sees only a bounded preview and cannot establish full test coverage.
