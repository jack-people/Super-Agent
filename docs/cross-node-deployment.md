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

## Provisioning and upgrades

1. Drain writers. Back up PostgreSQL, the baseline repositories, both shared
   roots including hidden files, and the deployment configuration together.
   Upgrade all readers before publishing v2 snapshots. Older writers must stay
   offline. Keep the old configuration and backups for rollback.
2. Use the same activated `postgres_budget_ledger_id`, limits and pricing on
   all nodes. The ledger supplies the billing timezone. Complete [budget
   migration](budget-migration.md) before enabling cross-node execution.
   A shared SQLite file cannot authorize startup, recovery or a new send.
3. Prepare absolute, trusted, writable `shared_state_dir` and
   `artifact_store_dir` mounts. Grant access only to service accounts.
   Snapshots include unfiltered workspace files and execution reports may
   contain sensitive data. Keep both volumes outside public web roots. Provide
   consistent reads after publish, durable flushes, same-filesystem atomic
   directory rename and exclusive file publication (hard links on POSIX,
   non-replacing rename on Windows). Test these on the target filesystem.
4. Pin the same clean Git HEAD at `workspace_root`. Keep project-specific
   pinned commits available and project bindings valid on every executor.
   Each node needs its own runtime directory, worktrees and sandbox.
5. With the mounts verified and `shared_storage_id` empty, run once on a
   trusted provisioning node. This is the only mode that creates markers.

```sh
python -m scripts.verify_cross_node --config deployment.json --initialize-storage
```

Distribute the returned `shared_storage_id` to every node. Preserve the
`.super-agent-*-v1.json` files in the state, state/out and artifact roots.
An interrupted provisioning run can resume from its original state marker.
For a baseline change, provision a new set of roots offline and migrate and
validate references before switching. Never initialize an empty fallback
directory during an outage.

Create a separate private runtime root outside the shared mounts and baseline
on each host. Give the service account write access. Run the first command
on A. Transfer only its JSON report over a trusted channel to B, then run
the second on B. Use the local database environment and paths on each host.
The two private directories may have the same local path on separate hosts.

```sh
python -m scripts.verify_cross_node --config worker.json --node-id node-a --runtime-root /srv/worker > a.json
python -m scripts.verify_cross_node --config worker.json --node-id node-b --runtime-root /srv/worker --peer-report a.json
```

Require exit code 0 and `peer_verified: true` on B. Recreate the report after
any configuration or deployment change. Check the repository, execution model,
baseline, storage identity, configured HA system ID, ledger reference, pricing
and effective limit digest, and billing timezone. Reports omit credentials and
private paths. They are operator diagnostics. They cannot prove separate
physical hosts, matching binaries or a live link between storage mounts.
The older `--node-a-root` and `--node-b-root` mode checks two locally visible
directories only. The checks roll back budget writes. No mode starts a task.

Start one active coordinator and independent workers with [the service
roles](service-roles.md). Run this on each Worker host after verification.

```sh
python -m super_agent --role worker --config worker.json --state-dir /srv/worker
```

Use the same rollout settings on every process that can claim work in this
repository. Drain previous versions before switching. Startup and pre-claim
checks require the expected storage identity, baseline and a writable ledger.
Startup also checks recovery tables and permissions. Markers detect missing or incorrect
mounts. A copied marker cannot establish live replication. Verify visibility by
publishing on one host and reading from the other before enabling traffic.

## Recovery and integrity

- Claims require the managed Worker loop. Let the database clock expire the
  old assignment. The coordinator's watchdog rechecks it under a row lock,
  releases only its own context leases and applies recovery policy. Do not
  force a takeover by editing timestamps. New attempts run under a fresh
  assignment and worktree even when the ticket number is unchanged.
- An unresolved execution charge keeps that ticket queued and consumes
  capacity. Other eligible tickets remain claimable. A late response can
  settle its original reservation. Investigate missing or disputed usage
  using the [ledger procedure](postgresql-budget.md). Release only a verified
  non-send. The next poll can pick the ticket up after reconciliation.
  A live change to the billing timezone blocks further use of the old
  Worker ledger. Drain, audit and restart all nodes together for such changes.
- A cross-node tool group saves a full sandbox snapshot before the history
  cursor advances. The database checkpoint stores the workspace hash and a
  content-addressed reference. Identical bytes and ownership reuse an existing
  object. Capture fails above 10 MB of raw files or 16 MB of encoded manifest.
  Temporary uploads and unreferenced objects confer no execution authority.
- Restore checks the ticket, project binding where present, fixed commit, file
  paths, deletions, byte hashes and workspace digest before further model calls.
  Cross-node continuation ignores private worktree paths. Existing legacy
  snapshots remain readable with the available trusted hashes and ownership.
  An older checkpoint with only a private branch or missing integrity evidence
  requires manual reconciliation.
- A successful assignment publishes a full snapshot and an execution report.
  Their logical references resolve relative to the configured artifact mount.
  Reports are internal. The authenticated dashboard retains its existing
  mandate checks and export filters. ZIP downloads are built from the verified
  snapshot with fixed metadata and uncompressed entries for repeatable bytes.
- A missing export can be regenerated with the dashboard export action on
  another control node. Each new version contains `project/`, `delivery.zip`
  and `manifest.json`. Reuse verifies every byte, missing and extra paths and
  ownership on shared storage. In single-node mode the extracted project is
  an editable user copy, so reopening verifies the ZIP and manifest while
  leaving local edits untouched. Older directories are left intact. Quarantine a damaged
  version offline before retrying. A download never trusts a cached ZIP.
- On a storage fault, stop affected writers. Restore the original mounts and
  the matching database recovery point. Verify markers, baseline, budget,
  assignment and lease history, report and snapshot hashes, then run preflight.
  Reconcile pending side effects before allowing takeover. Never repair a
  missing snapshot by publishing an empty workspace. Restore damaged source
  objects from a verified backup under their original IDs. Retain referenced
  objects across backup windows and lease lifetimes.
- For rollback, fence all old owners and use a single compatible writer with
  the same verified ledger and artifact roots. A downgrade to a pre-v2 reader
  requires coordinated recovery of the prior data and configuration, followed
  by reconciliation of later work and charges.

## Isolated verification

Use two distinct, empty PostgreSQL databases ending in `_test` for
`SUPER_AGENT_P3_TEST_DATABASE_URL` and `SUPER_AGENT_P3_BUDGET_TEST_DATABASE_URL`.
Both use PostgreSQL. The second interrupts a reserved call before transport,
verifies that both pending and unknown states prevent a new claim, then
resolves the test reservation with non-dispatch evidence.

```sh
python -m unittest tests.test_shared_storage tests.test_cross_node tests.test_p3_cross_node
python tests/p3_container_drill.py --image <local-validation-image> --output <new-private-test-directory>
```

The Docker drill uses Git, Python and the project's PostgreSQL and sandbox
dependencies, isolated private volumes, synthetic calls and a disposable
PostgreSQL instance. It kills A at round 34, starts B with a new sandbox,
checks 34 and 16 settled executor calls by assignment and one delivery,
then reads from a fresh container. It tests missing storage, a lost marker,
a frozen ledger, revoked insert rights for a disposable role, missing
Git and an unreachable database. Single-host drills cannot establish physical
host failover, storage durability during a power loss or production RTO/RPO.

For a single v1 request spanning synchronous replication, gateway loss,
snapshot unavailability, takeover, failback and an isolated backup restore,
run the [combined recovery drill](phase5-drill.md).

