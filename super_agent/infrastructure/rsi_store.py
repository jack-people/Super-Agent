"""Additive managed-RSI schema. A deployment owns one database, scoped by repository.
Only the coordinator opens this store. Sandboxes never receive its handle or files.
"""
import json
from uuid import uuid4

from .consumer_leases import clock

TABLES = {
    "rsi_observations": """
        repository TEXT NOT NULL, project TEXT NOT NULL, event_id TEXT NOT NULL,
        actor TEXT NOT NULL, task_id TEXT NOT NULL, assignment_id TEXT NOT NULL,
        kind TEXT NOT NULL, observed_at TEXT NOT NULL, facts TEXT NOT NULL,
        PRIMARY KEY(repository,event_id)""",
    "rsi_findings": """
        repository TEXT NOT NULL, project TEXT NOT NULL, task_id TEXT NOT NULL,
        actor TEXT NOT NULL, category TEXT NOT NULL, outcome TEXT NOT NULL,
        evidence TEXT NOT NULL, observed_at TEXT NOT NULL,
        PRIMARY KEY(repository,project,task_id)""",
    "rsi_bundles": """
        digest TEXT PRIMARY KEY, content TEXT NOT NULL, created_at TEXT NOT NULL""",
    "rsi_revisions": """
        id TEXT PRIMARY KEY, repository TEXT NOT NULL, actor TEXT NOT NULL, parent TEXT,
        manifest TEXT NOT NULL, digest TEXT NOT NULL UNIQUE, bundle TEXT NOT NULL,
        state TEXT NOT NULL, created_at TEXT NOT NULL""",
    "rsi_grants": """
        revision TEXT PRIMARY KEY, digest TEXT NOT NULL, actor TEXT NOT NULL, reply TEXT NOT NULL,
        expires_at TEXT NOT NULL, revoked_at TEXT, consumed_by TEXT UNIQUE""",
    "rsi_task_link": """
        task_id TEXT PRIMARY KEY, revision TEXT NOT NULL UNIQUE, digest TEXT NOT NULL""",
    "rsi_receipts": """
        id TEXT PRIMARY KEY, revision TEXT NOT NULL, phase TEXT NOT NULL, snapshot TEXT NOT NULL,
        bundle TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL""",
    "rsi_trials": """
        revision TEXT NOT NULL, sample TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY(revision,sample)""",
    "rsi_decisions": """
        revision TEXT PRIMARY KEY, snapshot TEXT NOT NULL, verdict TEXT NOT NULL,
        report TEXT NOT NULL, created_at TEXT NOT NULL""",
    "rsi_audit": """
        id TEXT PRIMARY KEY, revision TEXT NOT NULL, action TEXT NOT NULL, actor TEXT NOT NULL,
        detail TEXT NOT NULL, created_at TEXT NOT NULL""",
}


def migrate(db):
    for table, fields in TABLES.items():
        db.execute(f"CREATE TABLE IF NOT EXISTS {table} ({fields})")
    db.execute("CREATE INDEX IF NOT EXISTS rsi_task_events ON rsi_observations(repository,project,task_id)")
    db.execute("CREATE INDEX IF NOT EXISTS rsi_case_runs ON rsi_receipts(revision,phase,snapshot)")


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def audit(db, revision, action, actor, **detail):
    db.execute("INSERT INTO rsi_audit VALUES(?,?,?,?,?,?)",
               (uuid4().hex, revision, action, actor, encode(detail), clock(db)))
