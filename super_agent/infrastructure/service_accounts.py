"""Service identities for v1. Only token fingerprints are stored, never bearer values."""
from datetime import datetime, timezone
import hashlib
import re

from ..domain.clock import now
from ..domain.errors import UserError

PREFIX = "v1:"
SCOPES = ("tasks:submit", "receipts:read", "tasks:read")
CLIENT = re.compile(r"[a-z][a-z0-9_-]{0,47}")
TOKEN = re.compile(r"[a-zA-Z0-9_-]{43,128}")

DDL = (
    """CREATE TABLE IF NOT EXISTS api_v1_clients (
        client_id TEXT PRIMARY KEY, token_digest TEXT UNIQUE, scopes TEXT NOT NULL,
        expires_at TEXT NOT NULL, revoked_at TEXT, generation BIGINT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS api_v1_requests (
        client_id TEXT NOT NULL REFERENCES api_v1_clients(client_id),
        project_id TEXT NOT NULL REFERENCES projects(id), key_digest TEXT NOT NULL,
        receipt_id TEXT NOT NULL UNIQUE REFERENCES message_inbox(receipt_id),
        binding_version INTEGER NOT NULL, generation BIGINT NOT NULL,
        PRIMARY KEY(client_id,project_id,key_digest))""",
    "CREATE INDEX IF NOT EXISTS inbox_by_task ON message_inbox(task_id)",
)


def reserved(event):
    return any(str(event.get(field) or "").strip().startswith(PREFIX)
               for field in ("actor", "external_id", "thread_key"))


def fingerprint(token):
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise UserError("Use a random URL-safe bearer credential (43 to 128 characters).")
    return hashlib.sha256(b"super-agent/v1/" + token.encode("ascii")).hexdigest()


def configure(store, client_id, token, projects, scopes, expires_at):
    """Replace grants atomically. New grants never reactivate previously queued operations."""
    if not CLIENT.fullmatch(client_id) or not projects or not scopes or set(scopes) - set(SCOPES):
        raise UserError("Invalid service client, projects or scopes.")
    dt = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    if dt.tzinfo is None or dt <= datetime.now(timezone.utc):
        raise UserError("Expiration must be in the future with a time zone.")
    expiry = dt.astimezone(timezone.utc).isoformat(timespec="milliseconds")
    actor = PREFIX + client_id
    with store.tx() as db:
        store.lock_event_key(db, "v1-client", client_id)
        if any(not db.execute("SELECT 1 FROM projects WHERE id=? AND status='active'", (pid,)).fetchone()
               for pid in projects):
            raise UserError("Each project must be active.")
        db.execute(
            "INSERT INTO api_v1_clients(client_id,token_digest,scopes,expires_at,generation) VALUES(?,?,?,?,1) "
            "ON CONFLICT(client_id) DO UPDATE SET token_digest=excluded.token_digest,scopes=excluded.scopes,"
            "expires_at=excluded.expires_at,revoked_at=NULL,generation=api_v1_clients.generation+1",
            (client_id, fingerprint(token), " ".join(sorted(set(scopes))), expiry))
        db.execute("DELETE FROM project_access WHERE principal=? AND source='manual' AND role='api_v1'", (actor,))
        for pid in sorted(set(projects)):
            db.execute("INSERT INTO project_access(project_id,principal,source,role,version,created_at) "
                       "VALUES(?,?,'manual','api_v1',1,?)", (pid, actor, now()))


def change_token(store, client_id, token=None):
    """Rotation preserves identity and generation. Revocation also fences in-flight work."""
    with store.tx() as db:
        store.lock_event_key(db, "v1-client", client_id)
        if token is None:
            result = db.execute("UPDATE api_v1_clients SET token_digest=NULL,revoked_at=?,generation=generation+1 "
                                "WHERE client_id=? AND revoked_at IS NULL", (now(), client_id))
            db.execute("DELETE FROM project_access WHERE principal=? AND source='manual' AND role='api_v1'",
                       (PREFIX + client_id,))
        else:
            result = db.execute("UPDATE api_v1_clients SET token_digest=? WHERE client_id=? AND revoked_at IS NULL",
                                (fingerprint(token), client_id))
        if result.rowcount != 1:
            raise UserError("No active client.")


def principal(db, digest):
    return db.execute("SELECT client_id,scopes,generation FROM api_v1_clients WHERE token_digest=? "
                      "AND revoked_at IS NULL AND expires_at>?", (digest, now())).fetchone()


def project(db, actor, project_id, repository):
    return db.execute(
        "SELECT p.repository,p.binding_version FROM projects p JOIN project_access a ON p.id=a.project_id "
        "WHERE p.id=? AND p.repository=? AND p.status='active' AND a.principal=? AND a.source='manual' "
        "AND a.role='api_v1'", (project_id, repository, actor)).fetchone()


def can_execute(db, actor, project_id, repository, *, receipt_id=None, task_id=None):
    """Only a live grant for this exact original request authorizes further work."""
    if not project_id or not actor.startswith(PREFIX):
        return False
    row = db.execute(
        "SELECT c.scopes FROM api_v1_requests r JOIN api_v1_clients c ON c.client_id=r.client_id "
        "JOIN message_inbox m ON m.receipt_id=r.receipt_id AND m.project_id=r.project_id "
        "JOIN projects p ON p.id=r.project_id AND p.binding_version=r.binding_version "
        "JOIN project_access a ON a.project_id=p.id AND a.principal=m.actor "
        "WHERE r.client_id=? AND m.actor=? AND m.principal_id=m.actor AND m.source='manual' "
        "AND p.id=? AND p.repository=? AND p.repository=m.repository AND p.status='active' "
        "AND a.source='manual' AND a.role='api_v1' AND c.revoked_at IS NULL AND c.expires_at>? "
        "AND r.generation=c.generation AND " +
        ("m.receipt_id=?" if receipt_id else
         "m.status='completed' AND m.task_id=? AND EXISTS (SELECT 1 FROM tasks t "
         "JOIN tickets k ON k.id=t.id JOIN thread_bindings b ON b.thread_id=k.thread_id "
         "WHERE t.id=m.task_id AND k.thread_id=m.thread_id AND b.owner=m.actor AND b.project_id=m.project_id "
         "AND b.source='manual' AND b.scope_status='bound' AND t.event_id=m.event_id "
         "AND t.actor=m.actor AND t.project_id=m.project_id)"),
        (actor[len(PREFIX):], actor, project_id, repository, now(), receipt_id or task_id)).fetchone()
    return bool(row and "tasks:submit" in row["scopes"].split())
