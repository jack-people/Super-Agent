"""Internal interaction journal. No public access to prompts or other tenants' data."""
from __future__ import annotations

from .traffic import count_event
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
import uuid

from ..domain.clock import now
from .interactions import record

_LOG = logging.getLogger(__name__)
_SCOPE = ContextVar("interaction_scope", default=None)
MAX_BYTES = 1024 * 1024
RETENTION_DAYS = 14
_PRIVATE = re.compile(
    r"(?i)(?:password|passwd|authorization|cookies?|api[_-]?key|secret|credential|access[_-]?key|"
    r"private[_-]?key|signature|reasoning(?:_content)?|thinking|chain_of_thought|"
    r"(?:^|[_-])token$|(?:auth|access|refresh|session|id)token|口令|密码|密钥)")
_SECRET = re.compile(
    r"(?is)-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)"
    r"|<think(?:ing)?>.*?(?:</think(?:ing)?>|$)"
    r"|(?:authorization|(?:set-)?cookie)\s*:\s*[^\n\r]+"
    r"|(?:bearer|basic)\s+[^\s,;\"']+"
    r"|\b[a-z][a-z0-9+.-]{0,24}://[^\s/\"']+@[^\s\"']+"
    r"|(?:api[_-]?key|token|secret|password|passwd|signature|口令|密码|密钥)[\"']?\s*[:=]\s*"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
    r"|(?:sk-|rk-|gh[pousr]_|github_pat_|sk_live_|xox[baprs]-|AIza|AKIA|ASIA)[a-z0-9_-]{10,}"
    r"|https://open\.feishu\.cn/open-apis/bot/v2/hook/[^\s\"']+")


def stamp(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


def label(value, *, limit=128):
    return _SECRET.sub("[redacted]", str(value or ""))[:limit].replace("\x00", "")


def _encode(value):
    flags = set()

    def clean(item, depth=0):
        if depth > 32:
            flags.add("depth")
            return None
        if isinstance(item, dict):
            if item.get("type") in ("thinking", "redacted_thinking", "reasoning") or item.get("thought") is True:
                flags.add("redacted")
                return None
            result = {}
            for key, part in item.items():
                if _PRIVATE.search(str(key)):
                    flags.add("redacted")
                    continue
                result[clean(str(key), depth+1)] = clean(part, depth+1)
            return result
        if isinstance(item, (list, tuple)):
            return [clean(part, depth+1) for part in item]
        if isinstance(item, str):
            if item.lstrip().startswith(("{", "[")):
                try:
                    nested = json.loads(item)
                except (ValueError, RecursionError):
                    pass
                else:
                    before = set(flags)
                    flags.clear()
                    sanitized = clean(nested, depth+1)
                    if flags:
                        item = json.dumps(sanitized, ensure_ascii=False)
                    flags.update(before)
                    return item
            filtered = _SECRET.sub("[redacted]", item)
            if filtered != item:
                flags.add("redacted")
            return filtered
        if item is None or type(item) in (int, float, bool):
            return item
        flags.add("unsupported")
        return None

    data = json.dumps(clean(value), separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    raw = data.encode()
    state = ",".join(sorted(flags)) or "clean"
    if len(raw) > MAX_BYTES:
        state, data = "oversize", None
    return data, hashlib.sha256(raw).hexdigest(), len(raw), state


def _body(db, event_id, value, store=None):
    ref = "body:" + event_id
    # An unavailable optional body must not roll back a completed external action.
    db.execute("SAVEPOINT journal_body")
    try:
        body, digest, size, state = _encode(value)
        inserted = db.execute("INSERT INTO interaction_contents VALUES(?,1,?,?,?,'restricted','interaction',?,?) "
                              "ON CONFLICT(content_ref,version) DO NOTHING",
                              (ref, event_id, digest, size, stamp(RETENTION_DAYS*86400), state)).rowcount
        if inserted and body is not None:
            db.execute("INSERT INTO interaction_bodies VALUES(?,1,?)", (ref, body))
            traffic = getattr(store, "traffic", None)
            if traffic:
                traffic.count("journal_body_bytes_written", size)
    except Exception:
        count_event(store, "journal_write_failures")
        db.execute("ROLLBACK TO SAVEPOINT journal_body")
        db.execute("INSERT INTO interaction_contents VALUES(?,1,?,'',0,'restricted','interaction',NULL,'missing') "
                   "ON CONFLICT(content_ref,version) DO NOTHING",
                   (ref, event_id))
    finally:
        db.execute("RELEASE SAVEPOINT journal_body")
    return ref


@dataclass
class Scope:
    store: object
    trace: str
    channel: str
    repository: str = ""
    actor: str = ""
    project: str | None = None
    receipt: str | None = None
    thread: str | None = None
    task: str | None = None
    assignment: str | None = None
    generation: int | None = None
    last_call: str | None = None

    def event(self, db, kind, key, body=None, *, parent=None, relation="result", fragment=""):
        identity = record(db, source="journal:" + self.channel, key=kind + ":" + key, kind=kind,
                          trace_id=self.trace, repository=self.repository, owner=self.actor,
                          principal=self.actor, project=self.project, task=self.task, thread=self.thread,
                          receipt=self.receipt, recorded_at=datetime.now(timezone.utc).isoformat(timespec="microseconds"))
        if self.assignment or self.generation is not None:
            db.execute("UPDATE interaction_events SET assignment_id=?,generation=? WHERE interaction_id=?",
                       (self.assignment, self.generation, identity))
        if parent:
            db.execute("INSERT INTO event_relations(origin_id,target_id,relation,fragment) VALUES(?,?,?,?) "
                       "ON CONFLICT DO NOTHING", (identity, parent, relation, fragment))
        ref = _body(db, identity, body, self.store) if body is not None else None
        if (kind in ("tool.succeeded", "execution.accepted")
                or (kind == "router.input" and isinstance(body, dict)
                    and body.get("kind") in ("issue", "comment") and body.get("actor")
                    and body.get("source") and body.get("addressed") and isinstance(body.get("text"), str))):
            from .memory_feed import index_source
            index_source(db, identity)
        return identity, ref


def current():
    return _SCOPE.get()


@contextmanager
def bind(scope):
    token = _SCOPE.set(scope)
    try:
        yield scope
    finally:
        _SCOPE.reset(token)


def task_scope(db, store, task, assignment=None, generation=None):
    row = db.execute(
        "SELECT t.actor,t.repository,t.project_id,t.event_id,e.source,k.thread_id,m.receipt_id FROM tasks t "
        "JOIN events e ON e.id=t.event_id LEFT JOIN tickets k ON k.id=t.id "
        "LEFT JOIN message_inbox m ON m.event_id=t.event_id AND m.task_id=t.id WHERE t.id=?", (task,)).fetchone()
    if row:
        return Scope(store, row["receipt_id"] or row["event_id"], row["source"], row["repository"],
                     row["actor"], row["project_id"], row["receipt_id"], row["thread_id"], task,
                     assignment, generation)


def for_task(store, task, assignment=None, generation=None):
    if not hasattr(store, "tx"):
        return bind(None)
    with store.tx(write=False) as db:
        scope = task_scope(db, store, task, assignment, generation) if hasattr(store, "task") else None
    return bind(scope or Scope(store, task, "internal", task=task, assignment=assignment, generation=generation))


def record_recall(store, packet, task=None, *, handoff=False):
    """Trace the approved revision actually selected, without duplicating recalled text."""
    memories = (packet or {}).get("memories", [])
    scope = current()
    if not memories or not hasattr(store, "tx") or not (scope or task or handoff):
        return
    with store.tx(write=bool(scope or task)) as db:
        if not scope and task:
            scope = task_scope(db, store, task)
        kept = []
        for item in memories:
            row = db.execute(
                "SELECT m.revision,h.interaction_id FROM memory_entries m "
                "LEFT JOIN memory_heads h ON h.entry_id=m.id WHERE m.id=? AND m.status='approved'",
                (item["id"],)).fetchone()
            if not row:
                continue
            kept.append(item)
            if scope and scope.store is store and row["interaction_id"]:
                scope.event(db, "memory.recalled", uuid.uuid4().hex, parent=row["interaction_id"],
                            relation="derived_from", fragment=f"{item['id']}:{row['revision']}")
        packet["memories"] = kept


def after(scope, write):
    """Never replay a model, tool or channel operation because final bookkeeping failed."""
    try:
        with scope.store.tx() as db:
            write(db)
    except Exception:
        count_event(scope.store, "journal_write_failures")
        _LOG.warning("Incomplete interaction result. Reconciliation required.")


def note(kind, value):
    scope = current()
    if scope:
        after(scope, lambda db: scope.event(db, kind, uuid.uuid4().hex, value))


def attach_usage(db, scope, decision, entries):
    """Planning can precede approval by many turns. Keep the original trace and link the approved task."""
    for entry in entries:
        if len(entry) < 5 or not entry[4]:
            continue  # Legacy accounting entries cannot be attributed by guessing.
        attempt = entry[4]
        call = db.execute(
            "SELECT e.interaction_id FROM model_call_attempts a JOIN model_calls c ON c.call_id=a.call_id "
            "JOIN interaction_events e ON e.interaction_id=c.interaction_id WHERE a.attempt_id=? "
            "AND e.source=? AND e.owner_id=? AND e.repository=? AND COALESCE(e.project_id,'')=? "
            "AND (e.task_id IS NULL OR e.task_id=?)",
            (attempt, "journal:" + scope.channel, scope.actor, scope.repository, scope.project or "", scope.task)
        ).fetchone()
        if call:
            db.execute("INSERT INTO event_relations(origin_id,target_id,relation,fragment) "
                       "VALUES(?,?,'accounted_to',?) ON CONFLICT DO NOTHING",
                       (call["interaction_id"], decision, attempt))
            db.execute("UPDATE interaction_events SET task_id=?,thread_id=COALESCE(thread_id,?) "
                       "WHERE interaction_id=? AND task_id IS NULL", (scope.task, scope.thread, call["interaction_id"]))
            db.execute("UPDATE model_usage SET reconciliation='pending' WHERE attempt_id=? "
                       "AND reconciliation='unassigned'", (attempt,))
            if getattr(getattr(scope.store, "budget_ledger", None), "postgres", False):
                db.execute("UPDATE budget_entries SET task_id=? WHERE ledger_id=? AND attempt_id=? "
                           "AND kind='activity' AND task_id IS NULL", (scope.task, scope.store.budget_ledger.id, attempt))


def outbound(db, outbox_id, kind, body=None):
    # The original task owner and source are durable even when a different process delivers.
    parent = db.execute("SELECT * FROM interaction_events WHERE source_key=? AND kind='outbox.queued'",
                        ("outbox.queued:" + outbox_id,)).fetchone()
    if not parent:
        return  # Legacy outbox rows have no verified trace.
    scope = from_event(parent)
    scope.event(db, kind, uuid.uuid4().hex, body, parent=parent["interaction_id"], relation="delivery")


def from_event(parent):
    return Scope(None, parent["trace_id"], parent["source"].split(":", 1)[1], parent["repository"],
                 parent["owner_id"], parent["project_id"], parent["receipt_id"], parent["thread_id"],
                 parent["task_id"], parent["assignment_id"], parent["generation"])


def delivery(db, delivery_id, kind):
    row = db.execute("SELECT id,outbox_id,channel,attempts,status FROM outbound_deliveries WHERE id=?",
                     (delivery_id,)).fetchone()
    if row:
        outbound(db, row["outbox_id"], "delivery." + kind, dict(row))


def timeline(db, *, trace, actor, channel, repository, project=None, bodies=False):
    """Trusted internal callers supply the authenticated identity. Recheck live grants on each read."""
    if not actor or not repository or not channel or channel in ("internal", "batch"):
        return []
    if project and not db.execute(
            "SELECT 1 FROM project_access a JOIN projects p ON p.id=a.project_id WHERE a.project_id=? "
            "AND a.source=? AND a.principal=? AND p.repository=? AND p.status='active'",
            (project, channel, actor, repository)).fetchone():
        return []
    fields = "e.*,c.content_ref,c.redaction_state,c.expires_at"
    join = ""
    if bodies:
        fields += ",b.body"
        join = "LEFT JOIN interaction_bodies b ON b.content_ref=c.content_ref AND b.version=c.version "
    rows = db.execute(
        "SELECT " + fields + " FROM interaction_events e "
        "LEFT JOIN interaction_contents c ON c.interaction_id=e.interaction_id " + join +
        "WHERE e.trace_id=? AND e.owner_id=? AND e.repository=? AND e.source=? "
        "AND COALESCE(e.project_id,'')=? ORDER BY e.recorded_at,e.interaction_id",
        (trace, actor, repository, "journal:" + channel, project or ""))
    result = [dict(row) for row in rows]
    for row in result:
        if bodies:
            expired = row["expires_at"] and row["expires_at"] <= now()
            row["body"] = json.loads(row["body"]) if row["body"] and not expired else None
    return result
