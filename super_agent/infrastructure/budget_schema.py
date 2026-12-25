"""Additive schema only. Provisioning and cutover never run during application startup."""

VERSION = 1

# A shared primary key prevents the same attempt being charged as both execution
# and auxiliary usage. Nullable estimates and splits support future legacy imports.
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS budget_ledgers (
        ledger_id TEXT PRIMARY KEY, schema_version INTEGER NOT NULL, state TEXT NOT NULL
        CHECK(state IN ('staging','active','frozen')), timezone TEXT NOT NULL,
        policy TEXT NOT NULL, verified_at TIMESTAMPTZ,
        CHECK(state <> 'active' OR verified_at IS NOT NULL))""",
    "CREATE UNIQUE INDEX IF NOT EXISTS budget_single_writer ON budget_ledgers(state) WHERE state='active'",
    "ALTER TABLE model_usage ADD COLUMN IF NOT EXISTS budget_ledger_id TEXT REFERENCES budget_ledgers(ledger_id)",
    "CREATE INDEX IF NOT EXISTS usage_by_ledger ON model_usage(budget_ledger_id,attempt_id) "
    "WHERE budget_ledger_id IS NOT NULL",
    """CREATE TABLE IF NOT EXISTS budget_reference_map (
        reference_digest TEXT PRIMARY KEY, ledger_id TEXT NOT NULL REFERENCES budget_ledgers(ledger_id),
        verified_at TIMESTAMPTZ NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS budget_quota_locks (
        ledger_id TEXT NOT NULL REFERENCES budget_ledgers(ledger_id), scope TEXT NOT NULL, key TEXT NOT NULL,
        PRIMARY KEY(ledger_id,scope,key))""",
    """CREATE TABLE IF NOT EXISTS budget_entries (
        ledger_id TEXT NOT NULL REFERENCES budget_ledgers(ledger_id), attempt_id TEXT NOT NULL,
        call_id TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('charge','activity')),
        task_id TEXT, trace_id TEXT, provider TEXT, role TEXT, billing_day DATE,
        status TEXT NOT NULL CHECK(status IN ('pending','unknown','settled','released')),
        reserved_tokens BIGINT CHECK(reserved_tokens>=0), reserved_output BIGINT CHECK(reserved_output>=0),
        reserved_nano_usd BIGINT CHECK(reserved_nano_usd>=0),
        input_price NUMERIC, output_price NUMERIC,
        tokens BIGINT CHECK(tokens>=0), inputs BIGINT CHECK(inputs>=0), outputs BIGINT CHECK(outputs>=0),
        nano_usd BIGINT CHECK(nano_usd>=0), shadow BOOLEAN NOT NULL DEFAULT FALSE,
        disputed BOOLEAN NOT NULL DEFAULT FALSE,
        started_at TIMESTAMPTZ DEFAULT clock_timestamp(), finished_at TIMESTAMPTZ,
        PRIMARY KEY(ledger_id,attempt_id),
        CHECK(kind <> 'charge' OR task_id IS NOT NULL),
        CHECK((inputs IS NULL) = (outputs IS NULL)),
        CHECK(inputs IS NULL OR (tokens IS NOT NULL AND tokens=inputs+outputs)),
        CHECK((status='settled') = (tokens IS NOT NULL)),
        CHECK(kind <> 'charge' OR CASE WHEN status='settled' THEN nano_usd IS NOT NULL
              WHEN status='released' THEN TRUE ELSE reserved_tokens IS NOT NULL AND reserved_nano_usd IS NOT NULL END))""",
    # Historical auxiliary rows have no billing date. No legacy row has a start time.
    "ALTER TABLE budget_entries ALTER COLUMN billing_day DROP NOT NULL, ALTER COLUMN started_at DROP NOT NULL",
    "ALTER TABLE budget_entries ADD COLUMN IF NOT EXISTS assignment_id TEXT",
    """DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='budget_entries'::regclass
                       AND conname='budget_charge_day') THEN
            ALTER TABLE budget_entries ADD CONSTRAINT budget_charge_day
                CHECK(billing_day IS NOT NULL OR (kind='activity' AND started_at IS NULL));
        END IF;
    END $$""",
    "CREATE INDEX IF NOT EXISTS budget_by_task ON budget_entries(ledger_id,task_id,kind)",
    "CREATE INDEX IF NOT EXISTS budget_by_day ON budget_entries(ledger_id,billing_day,kind)",
    "CREATE INDEX IF NOT EXISTS budget_by_call ON budget_entries(ledger_id,call_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS budget_live_execution ON budget_entries(ledger_id,call_id) "
    "WHERE kind='charge' AND status<>'released'",
    "CREATE INDEX IF NOT EXISTS budget_by_trace ON budget_entries(ledger_id,trace_id) WHERE task_id IS NULL",
    "CREATE INDEX IF NOT EXISTS budget_pending ON budget_entries(ledger_id,started_at) "
    "WHERE status IN ('pending','unknown')",
    """CREATE TABLE IF NOT EXISTS budget_audit (
        ledger_id TEXT NOT NULL, attempt_id TEXT NOT NULL, action TEXT NOT NULL,
        operator_id TEXT NOT NULL, evidence_ref TEXT NOT NULL, inputs BIGINT, outputs BIGINT,
        recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY(ledger_id,attempt_id,action,evidence_ref),
        FOREIGN KEY(ledger_id,attempt_id) REFERENCES budget_entries(ledger_id,attempt_id))""",
    "ALTER TABLE budget_audit ADD COLUMN IF NOT EXISTS confirmed_nano_usd BIGINT",
    """CREATE TABLE IF NOT EXISTS budget_imports (
        ledger_id TEXT PRIMARY KEY REFERENCES budget_ledgers(ledger_id),
        reference_digest TEXT NOT NULL, snapshot_digest TEXT NOT NULL, content_digest TEXT NOT NULL,
        imported_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(), activated_at TIMESTAMPTZ,
        first_write_at TIMESTAMPTZ, retired_at TIMESTAMPTZ)""",
    """CREATE TABLE IF NOT EXISTS budget_import_rows (
        ledger_id TEXT NOT NULL REFERENCES budget_imports(ledger_id),
        kind TEXT NOT NULL, source_id BIGINT NOT NULL, attempt_id TEXT NOT NULL, task_id TEXT NOT NULL,
        row_digest TEXT NOT NULL, PRIMARY KEY(ledger_id,kind,source_id), UNIQUE(ledger_id,attempt_id),
        FOREIGN KEY(ledger_id,attempt_id) REFERENCES budget_entries(ledger_id,attempt_id))""",
    "CREATE INDEX IF NOT EXISTS budget_import_task ON budget_import_rows(ledger_id,task_id)",
    """CREATE TABLE IF NOT EXISTS budget_import_tasks (
        ledger_id TEXT NOT NULL REFERENCES budget_imports(ledger_id), task_id TEXT NOT NULL,
        history_digest TEXT NOT NULL, PRIMARY KEY(ledger_id,task_id))""",
)


def migrate_budget(db):
    for statement in _SCHEMA:
        db.execute(statement)
