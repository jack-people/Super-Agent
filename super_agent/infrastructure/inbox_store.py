"""Transactional web receipts shared by SQLite and PostgreSQL."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import uuid

from ..domain.clock import now
from .interactions import allocate_versions, record, scope_id
from . import service_accounts


NORMALIZATION_VERSION = 1
DDL = (
    """CREATE TABLE IF NOT EXISTS message_inbox (
        receipt_id TEXT PRIMARY KEY, source TEXT NOT NULL, external_id TEXT NOT NULL,
        principal_id TEXT NOT NULL, actor TEXT NOT NULL, repository TEXT NOT NULL,
        project_id TEXT, thread_key TEXT, ordering_key TEXT NOT NULL, sequence BIGINT NOT NULL,
        payload TEXT NOT NULL, payload_digest TEXT NOT NULL, normalization_version INTEGER NOT NULL,
        interaction_id TEXT NOT NULL UNIQUE REFERENCES interaction_events(interaction_id),
        status TEXT NOT NULL CHECK(status IN ('queued','processing','completed','failed','needs_review')),
        owner_id TEXT, generation BIGINT NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
        lease_until TEXT, routing_at TEXT, event_id TEXT, thread_id TEXT, task_id TEXT,
        result_json TEXT, error_code TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, completed_at TEXT,
        UNIQUE(source,external_id), UNIQUE(ordering_key,sequence))""",
    "CREATE INDEX IF NOT EXISTS inbox_claim ON message_inbox(status,lease_until,created_at)",
    "CREATE INDEX IF NOT EXISTS inbox_scope ON message_inbox(principal_id,repository,project_id,created_at)",
    "CREATE INDEX IF NOT EXISTS inbox_thread ON message_inbox(thread_id,sequence)",
    "CREATE INDEX IF NOT EXISTS inbox_event ON message_inbox(event_id)",
    "CREATE INDEX IF NOT EXISTS inbox_unfinished ON message_inbox(ordering_key,sequence) "
    "WHERE status IN ('queued','processing','needs_review')",
    "CREATE INDEX IF NOT EXISTS inbox_pending_counts ON message_inbox(actor,project_id) "
    "WHERE status IN ('queued','processing','needs_review')",
    "CREATE INDEX IF NOT EXISTS task_pending_counts ON tasks(actor,project_id) WHERE status='queued'",
    "CREATE INDEX IF NOT EXISTS inbox_dispatch ON message_inbox(created_at,sequence,receipt_id) "
    "WHERE status IN ('queued','processing')",
    """CREATE TABLE IF NOT EXISTS task_directives (
        task_id TEXT NOT NULL REFERENCES tasks(id), source_id TEXT NOT NULL, revision INTEGER NOT NULL,
        version BIGINT NOT NULL, kind TEXT NOT NULL, receipt_id TEXT, assignment_id TEXT,
        delivered_at TEXT NOT NULL, applied_at TEXT, state_revision BIGINT, instruction_key TEXT UNIQUE,
        PRIMARY KEY(task_id,source_id,revision), UNIQUE(task_id,version))""",
    "CREATE INDEX IF NOT EXISTS directives_receipt ON task_directives(receipt_id)",
    "CREATE INDEX IF NOT EXISTS directives_source ON task_directives(source_id,task_id)",
)


def migrate_inbox(db):
    for statement in (*DDL, *service_accounts.DDL):
        db.execute(statement)


def encode(event):
    # Same canonical representation as Router._duplicate.
    return json.dumps(event, ensure_ascii=False, sort_keys=True)


def digest(payload):
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def by_key(db, source, external_id):
    return db.execute("SELECT * FROM message_inbox WHERE source=? AND external_id=?",
                      (source, external_id)).fetchone()


def by_id(db, receipt_id, lock=""):
    return db.execute("SELECT * FROM message_inbox WHERE receipt_id=?" + lock, (receipt_id,)).fetchone()


def insert(db, event, ordering_key, thread_id, *, historical_at=None, admit=None):
    """Caller holds the event and ordering locks. Never insert a placeholder into events."""
    rid = uuid.uuid4().hex
    stamp = now()
    repo, actor, project = event["repository"], event["actor"], event.get("project_id")
    scopes = [scope_id(repo, scope, actor, actor) for scope in ("resident", "preference")]
    if project:
        scopes.append(scope_id(repo, "project", project, actor))
    sequence = db.execute(
        "SELECT COALESCE(MAX(sequence),0)+1 AS n FROM message_inbox WHERE ordering_key=?",
        (ordering_key,)).fetchone()["n"]
    interaction = record(
        db, source="web_inbox", key=rid, kind="message.received", scopes=() if admit else scopes, trace_id=rid,
        repository=repo, owner=actor, project=project, thread=thread_id, principal=actor, receipt=rid,
        occurred_at=historical_at, epoch="historical" if historical_at else "live")
    payload = encode(event)
    fingerprint = digest(payload)
    row = db.execute(
        "INSERT INTO message_inbox(receipt_id,source,external_id,principal_id,actor,repository,project_id,"
        "thread_key,ordering_key,sequence,payload,payload_digest,normalization_version,interaction_id,"
        "status,created_at,updated_at,thread_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'queued',?,?,?) RETURNING *",
        (rid, event["source"], event["external_id"], actor, actor, repo, project, event.get("thread_key"),
         ordering_key, sequence, payload, fingerprint, NORMALIZATION_VERSION, interaction, stamp, stamp, thread_id)).fetchone()
    db.execute(
        "INSERT INTO interaction_contents(content_ref,version,interaction_id,digest,size_bytes,visibility,"
        "retention_class,redaction_state) VALUES(?,1,?,?,?,'principal','inbox','reference_only')",
        ("receipt:" + rid, interaction, fingerprint, len(payload.encode("utf-8"))))
    if admit:
        # PostgreSQL sees this transaction's staged receipt. Capacity precedes the
        # version locks, including when older instances share this database.
        admit(db, event)
        allocate_versions(db, interaction, scopes, postgres=True)
    return row


def transition(db, row, status, *, result=None, error=None, event_id=None):
    """Write terminal state and its provenance inside the business transaction."""
    stamp = now()
    rid = row["receipt_id"]
    result = result or {}
    db.execute(
        "UPDATE message_inbox SET status=?,result_json=?,error_code=?,event_id=?,thread_id=COALESCE(?,thread_id),task_id=?,"
        "owner_id=NULL,lease_until=NULL,routing_at=NULL,updated_at=?,completed_at=? WHERE receipt_id=?",
        (status, encode(result) if result else None, error, event_id, result.get("thread_id"),
         result.get("task_id"), stamp, stamp if status in ("completed", "failed") else None, rid))
    interaction = record(
        db, source="web_inbox." + status, key=rid, revision=row["generation"] + 1,
        kind="message." + status, trace_id=rid, repository=row["repository"], owner=row["actor"],
        project=row["project_id"], principal=row["principal_id"], receipt=rid,
        task=result.get("task_id"), thread=result.get("thread_id"))
    db.execute("INSERT INTO event_relations(origin_id,target_id,relation) VALUES(?,?,'responds_to')",
               (interaction, row["interaction_id"]))


class LeaseLost(RuntimeError):
    """Another consumer owns this receipt or this generation has expired."""


def deadline(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


class InboxStore:
    def __init__(self, store, lease_seconds):
        self.store = store
        self.owner = uuid.uuid4().hex
        self.lease_seconds = lease_seconds
        self.lock = " FOR UPDATE" if store.backend == "postgresql" else ""

    def claim(self, receipt_id=None):
        if not self.lock and not receipt_id:
            # Do not reserve SQLite's single writer on every idle poll.
            with self.store.tx(write=False) as db:
                if not db.execute("SELECT 1 FROM message_inbox WHERE status IN ('queued','processing') "
                                  "AND (lease_until IS NULL OR lease_until<=?) LIMIT 1", (now(),)).fetchone():
                    return None
        # SKIP LOCKED may skip a busy topic, never the head within that topic.
        query = (
            "SELECT m.receipt_id FROM message_inbox m WHERE m.status IN ('queued','processing') "
            "AND (m.lease_until IS NULL OR m.lease_until<=?) "
            "AND NOT EXISTS (SELECT 1 FROM message_inbox p WHERE p.ordering_key=m.ordering_key "
            "AND p.sequence<m.sequence AND p.status IN ('queued','processing','needs_review')) ")
        params = [now()]
        if receipt_id:
            query += "AND m.receipt_id=? "
            params.append(receipt_id)
        query += "ORDER BY m.created_at,m.sequence,m.receipt_id LIMIT 1"
        if self.lock:
            query += " FOR UPDATE OF m SKIP LOCKED"
        with self.store.tx() as db:
            if self.lock:
                # One statement and snapshot. A locked head remains visible in
                # the anti-join above even when skipped by another claimant.
                return db.execute(
                    "WITH candidate AS (" + query + ") "
                    "UPDATE message_inbox m SET status='processing',owner_id=?,generation=m.generation+1,"
                    "attempts=m.attempts+1,lease_until=?,error_code=NULL,updated_at=?"
                    " FROM candidate c WHERE m.receipt_id=c.receipt_id RETURNING m.*",
                    (*params, self.owner, deadline(self.lease_seconds), now())).fetchone()
            row = db.execute(query, params).fetchone()
            if not row:
                return None
            # Expiry before routing is safe to take over. A lost in-flight
            # evaluation must be reconciled before another provider call.
            claim = db.execute(
                "UPDATE message_inbox SET status='processing',owner_id=?,generation=generation+1,"
                "attempts=attempts+1,lease_until=?,error_code=NULL,updated_at=? WHERE receipt_id=? RETURNING *",
                (self.owner, deadline(self.lease_seconds), now(), row["receipt_id"])).fetchone()
            return dict(claim)

    def current(self, db, claim):
        row = by_id(db, claim["receipt_id"], self.lock)
        self._check_owner(row, claim)
        return row

    def _check_owner(self, row, claim):
        if (not row or row["status"] != "processing" or row["owner_id"] != self.owner
                or row["generation"] != claim["generation"] or row["lease_until"] <= now()):
            raise LeaseLost("receipt lease lost")

    def renew(self, claim) -> bool:
        """Stop a queued heartbeat after its own claim has committed a transition."""
        with self.store.tx() as db:
            row = by_id(db, claim["receipt_id"], self.lock)
            # For a requeued message lease_until can be a retry time. Never
            # overwrite that timestamp with a processing lease.
            if (row and claim["owner_id"] == self.owner and row["generation"] == claim["generation"]
                    and row["status"] != "processing" and row["owner_id"] is None):
                return False
            self._check_owner(row, claim)
            db.execute("UPDATE message_inbox SET lease_until=? WHERE receipt_id=?",
                       (deadline(self.lease_seconds), claim["receipt_id"]))
            return True
