# Known limitations

Updated 2026-12-11.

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
