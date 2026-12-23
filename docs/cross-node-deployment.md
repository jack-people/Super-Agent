# Cross-node takeover

Cross-node takeover is disabled by default. Provision and verify the target
deployment before enabling it.

Use the same Super-Agent version and a common initialized PostgreSQL database
on both nodes. Each node keeps its own runtime directory. Configure
`executor_mode: direct_model` with all of the following flags enabled:

- `context_management_enabled`
- `context_session_log_enabled`
- `context_restore_enabled`
- `context_takeover_enabled`
- `cross_node_enabled`

Set the database URL through `SUPER_AGENT_DATABASE_URL`. Keep it out of command
arguments and checked-in files.

The configured `shared_state_dir` and `artifact_store_dir` must already exist
and support reads and writes from every node. The shared state contains
`worker-budget.sqlite` and the `out/` delivery directory. Initialize the
budget ledger once using the existing WorkerBudget schema during provisioning.
A missing ledger blocks execution; restoring access to the original ledger
preserves the existing reservations and charges. The artifact directory stores
shared snapshots. The configured workspace must have a verifiable Git HEAD,
and each resumed task must still verify its own pinned commit and snapshot.

Run the preflight with two visible, distinct runtime roots:

```sh
python -m scripts.verify_cross_node --config config.local.json --node-a-root /srv/node-a --node-b-root /srv/node-b
```

The preflight checks database access and required recovery tables, shared
directory access, transaction usability of the ledger, and the Git baseline.
It uses temporary directory probes and rolled-back ledger transactions.
Worker execution rechecks the shared dependencies, and budget operations open
the existing ledger without creating a new one.

Before rollout, independently verify both target nodes see the same storage,
including its locking behavior. Run interruption, stale owner, missing
dependency, budget continuity, and final delivery drills on that deployment.
The repository contains an opt-in PostgreSQL integration test and
`tests/p3_container_drill.py` for a disposable two-container validation using
synthetic model and sandbox fixtures. Physical-host network failover and
production rollout remain deployment-specific.

## Current validation status (0.7.0)

- Passed in isolation: real PostgreSQL P3 and repository contract 23/23; two
  independent Docker containers (distinct private state, real PostgreSQL,
  shared synthetic artifact/ledger storage) takeover and fault injection 17/17,
  including missing artifact store, missing budget ledger, Git baseline not
  visible, PostgreSQL unreachable, evidence preservation, and budget continuity
  (`budget_not_reset=true`).
- Topology boundary: the container drill runs two containers on one Docker host
  (`two containers; one Docker host`). It does **not** validate physical-host
  network failures, shared-filesystem lock semantics, or production rollout.
  Keep `cross_node_enabled=false` until a real two-host environment is
  provisioned and the drills above are repeated there.
- Rollback: disable `cross_node_enabled` and restart workers on the single-node
  configuration; the shared budget ledger is never recreated automatically, and
  the original SQLite/PostgreSQL backups remain the rollback source.

