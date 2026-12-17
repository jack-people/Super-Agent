# Direct dashboard access on trusted loopback hosts

Date — 2026-12-17

## Motivation

Simplify the conversation sidebar and allow a trusted local dashboard to operate without manual session setup.

## Implementation

Remove session and system settings controls. Retain conversation controls, automatic refresh and routing traces. Enable direct access only by explicit configuration on a loopback-only listener for local dashboard operations. Any local process can make these requests. Management endpoints and external integrations retain their authentication requirements.

## Evidence

Dashboard tests cover submission, revision identity, retries and conversation controls. HTTP tests cover direct access, cross-origin rejection, protected management endpoints and wildcard listener behavior.
