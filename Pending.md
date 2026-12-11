# Known limitations

Updated 2026-12-11.

## Optional service integration

- Status — Open.
- Observation — PostgreSQL, OpenSandbox, and Feishu require separately configured services and credentials.
- Impact — Offline CI does not establish production readiness for these external integrations.
- Next step — Maintain dedicated integration environments and publish reproducible results.

## Installation and deployment

- Status — Open.
- Observation — The supported quick start runs from a source checkout. PostgreSQL PowerShell utilities contain installation-specific defaults.
- Impact — Users must configure their environment for real execution and database utilities.
- Next step — Add portable packaging and deployment profiles with platform validation.
