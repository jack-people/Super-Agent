"""Original journal evidence only. Never rebuild a missing body from task or context text."""
from hashlib import sha256
import json
import re

from ..domain.clock import now
from ..domain.errors import UserError
from .interactions import allocate_versions, scope_id
from . import memory_versions as versions
from . import consumer_leases as leases

POLICY = "journal-v1"
INPUTS = ("journal:manual", "journal:github", "journal:feishu")
SOURCE = ("SELECT e.*,s.root_id,s.partition_key,s.binding_version,s.grant_version,s.thread_revision,"
          "s.source_digest FROM memory_log_sources s JOIN interaction_events e "
          "ON e.interaction_id=s.interaction_id ")


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


def _grant(db, event, lock=""):
    return db.execute(
        "SELECT p.binding_version,a.version FROM projects p JOIN project_access a ON a.project_id=p.id "
        "WHERE p.id=? AND p.repository=? AND p.status='active' AND a.principal=? AND a.source=?" + lock,
        (event["project_id"], event["repository"], event["owner_id"], event["source"][8:])).fetchone()


def _thread(db, event, lock=""):
    return db.execute(
        "SELECT * FROM thread_bindings WHERE thread_id=? AND owner=? AND source=? "
        "AND scope_status IN ('bound','unbound')" + lock,
        (event["thread_id"], event["owner_id"], event["source"][8:])).fetchone()


def _receipt(db, event, lock=""):
    return db.execute(
        "SELECT * FROM message_inbox WHERE receipt_id=? AND status='completed' AND actor=? "
        "AND repository=? AND event_id=?" + lock,
        (event["receipt_id"], event["owner_id"], event["repository"],
         event["source_key"].removeprefix("router.input:"))).fetchone()


def index_source(db, identity, *, historical=False):
    """Register once at commit. Older records may only inherit a provable admission version."""
    event = db.execute("SELECT * FROM interaction_events WHERE interaction_id=?", (identity,)).fetchone()
    actor, repo, project = event["owner_id"], event["repository"], event["project_id"]
    if not actor or not repo or event["source"] not in INPUTS or event["source_epoch"] != "live":
        return False
    user = event["kind"] == "router.input"
    receipt = _receipt(db, event) if user and event["receipt_id"] else None
    if historical and (not receipt or project or receipt["project_id"]):
        return False
    root = receipt["interaction_id"] if receipt else identity
    grant = _grant(db, event) if project else None
    thread = _thread(db, event) if event["thread_id"] else None
    body = db.execute("SELECT digest FROM interaction_contents WHERE content_ref=? AND version=1",
                      ("body:" + identity,)).fetchone()
    partition = digest([repo, event["source"], actor, project, event["thread_id"], event["task_id"]])
    if not db.execute(
            "INSERT INTO memory_log_sources(root_id,interaction_id,partition_key,binding_version,grant_version,"
            "thread_revision,source_digest,recorded_at) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
            (root, identity, partition, grant["binding_version"] if grant else None,
             grant["version"] if grant else None, thread["revision"] if thread else None,
             body["digest"] if body else "", event["recorded_at"])).rowcount:
        return False
    if receipt:
        db.execute("INSERT INTO event_relations(origin_id,target_id,relation) VALUES(?,?,'admitted_as') "
                   "ON CONFLICT DO NOTHING", (identity, root))
    if not historical:
        scopes = [scope_id(repo, "task", event["task_id"], actor)] if event["task_id"] else []
        if not receipt:
            if user:
                scopes.extend(scope_id(repo, name, actor, actor) for name in ("resident", "preference"))
            if project:
                scopes.append(scope_id(repo, "project", project, actor))
        allocate_versions(db, identity, scopes)
    return True


def _valid_binding(db, event, lock):
    project, actor = event["project_id"], event["owner_id"]
    if event["thread_id"]:
        binding = _thread(db, event, lock)
        if not binding or not event["thread_revision"] or binding["project_id"] != project:
            return False
    if event["task_id"]:
        task = db.execute("SELECT actor,repository,project_id,binding_version FROM tasks WHERE id=?" + lock,
                          (event["task_id"],)).fetchone()
        if not task or (task["actor"], task["repository"], task["project_id"]) != (
                actor, event["repository"], project):
            return False
        if project and task["binding_version"] != event["binding_version"]:
            return False
    if project:
        grant = _grant(db, event, lock)
        if not grant or (grant["binding_version"], grant["version"]) != (
                event["binding_version"], event["grant_version"]):
            return False
    if event["kind"] == "router.input" and event["receipt_id"]:
        receipt = _receipt(db, event, lock)
        if (not receipt or receipt["interaction_id"] != event["root_id"]
                or receipt["project_id"] != project or receipt["task_id"] != event["task_id"]):
            return False
    return True


def _verified_result(db, row, data):
    # A tool assertion or an assistant summary is never itself proof. Expose only
    # the verified artifact identity and operation, never arbitrary command output.
    if not row["task_id"]:
        return None
    if row["kind"] == "tool.succeeded":
        tool = db.execute("SELECT tool_name,snapshot_ref FROM tool_calls WHERE result_ref=? "
                          "AND status='succeeded'", ("body:" + row["interaction_id"],)).fetchone()
        if not tool:
            return None
        snapshot = tool["snapshot_ref"]
    elif row["kind"] == "execution.accepted":
        result = data.get("result")
        if not isinstance(result, dict) or result.get("simulation") or data.get("error"):
            return None
        snapshot = result.get("snapshot_sha256")
    else:
        return None
    if not snapshot or not re.fullmatch("[a-fA-F0-9]{64}", snapshot):
        return None
    proof = db.execute(
        "SELECT 1 FROM artifacts a JOIN tasks t ON t.id=a.ticket_id WHERE a.ticket_id=? "
        "AND a.sha256=? AND a.kind='workspace-snapshot' AND t.status='accepted'",
        (row["task_id"], snapshot)).fetchone()
    return "Accepted workspace snapshot " + snapshot if proof else None


def evidence(db, row, config, lock=""):
    actor = row["owner_id"]
    if (row["source_epoch"] != "live" or row["source"] not in INPUTS or row["source_revision"] != 1
            or not actor or row["principal_id"] != actor or actor.startswith("v1:")
            or row["repository"] != config.repository or actor not in config.allowed_actors):
        return None, "unauthorized"
    if not _valid_binding(db, row, lock):
        return None, "binding_changed"
    identity = row["interaction_id"]
    meta = db.execute(
        "SELECT * FROM interaction_contents WHERE content_ref=? AND interaction_id=? AND version=1" + lock,
        ("body:" + identity, identity)).fetchone()
    if not meta or not meta["expires_at"] or meta["expires_at"] <= now():
        return None, "expired_or_unavailable"
    if meta["redaction_state"] != "clean" or meta["size_bytes"] > 65536:
        return None, "unsafe_or_oversize"
    stored = db.execute("SELECT body FROM interaction_bodies WHERE content_ref=? AND version=1" + lock,
                        (meta["content_ref"],)).fetchone()
    if (not stored or meta["digest"] != row["source_digest"]
            or sha256(stored["body"].encode()).hexdigest() != meta["digest"]):
        return None, "missing_or_changed"
    data = json.loads(stored["body"])
    if not isinstance(data, dict):
        return None, "invalid_body"
    if row["kind"] == "router.input":
        if (data.get("actor") != actor or data.get("repository") != row["repository"]
                or data.get("source") != row["source"][8:] or data.get("kind") not in ("issue", "comment")
                or not data.get("addressed") or data.get("untrusted_fork")
                or (data.get("project_id") and data["project_id"] != row["project_id"])
                or not isinstance(data.get("text"), str) or not data["text"].strip()):
            return None, "invalid_input"
        if data["source"] == "feishu":
            chat = str(data.get("thread_key", "")).split(":")
            if not config.feishu_enabled or len(chat) < 3 or chat[1] not in config.feishu_allowed_chats:
                return None, "channel_revoked"
        text = data["text"].strip()
    else:
        text = _verified_result(db, row, data)
        if not text:
            return None, "unverified_result"
    if len(text.encode()) > 8192:
        return None, "input_limit"
    return {"type": row["kind"], "text": text, "evidence_ref": "interaction:" + identity}, None


def legacy_uncertain(db, root):
    return bool(db.execute(
        "SELECT 1 FROM event_relations r JOIN interaction_events e ON e.interaction_id=r.origin_id "
        "JOIN ctx_memory_events c ON c.task_id=e.task_id AND c.info_id=e.source_key "
        "WHERE r.target_id=? AND r.relation IN ('initial_prompt','followup') AND e.source='ctx_info' "
        "AND (c.status='processing' OR EXISTS (SELECT 1 FROM ctx_memory_trial_progress p WHERE "
        "p.task_id=c.task_id AND p.state IN ('calling','needs_review') AND c.seq>p.cursor AND c.seq<=p.last_seq)) "
        "LIMIT 1", (root,)).fetchone())


def suppressed(db, root):
    return bool(db.execute(
        "SELECT 1 FROM memory_evidence WHERE status IN ('forgotten','rejected','revoked','archived','superseded') "
        "AND (interaction_id=? OR interaction_id IN (SELECT origin_id FROM event_relations WHERE target_id=? "
        "AND relation IN ('initial_prompt','followup','admitted_as'))) LIMIT 1", (root, root)).fetchone())


def send_recorded(db, batch):
    return bool(db.execute(
        "SELECT 1 FROM interaction_events e JOIN model_calls c ON c.interaction_id=e.interaction_id "
        "JOIN model_call_attempts a ON a.call_id=c.call_id WHERE e.trace_id=? AND e.source='journal:memory' "
        "LIMIT 1", (batch,)).fetchone())


def already_consumed(db, root):
    # A previous publication, rejection or tombstone exhausts this original
    # source even if a later extraction would choose a different memory key.
    if db.execute(
        "SELECT 1 FROM event_relations r JOIN interaction_events j ON j.interaction_id=r.origin_id "
        "JOIN ctx_memory_events c ON c.task_id=j.task_id AND c.info_id=j.source_key "
        "WHERE r.target_id=? AND r.relation IN ('initial_prompt','followup') AND j.source='ctx_info' "
        "AND c.status='done' LIMIT 1", (root,)).fetchone():
        return True
    return bool(db.execute(
        "SELECT 1 FROM memory_evidence WHERE interaction_id=? OR interaction_id IN "
        "(SELECT origin_id FROM event_relations WHERE target_id=? AND relation IN "
        "('initial_prompt','followup','admitted_as')) LIMIT 1", (root, root)).fetchone())


def authority(db, repo, lock="", *, initial="journal"):
    db.execute("INSERT INTO memory_publishers VALUES(?,?,1,?) ON CONFLICT DO NOTHING", (repo, initial, now()))
    return db.execute("SELECT * FROM memory_publishers WHERE repository=?" + lock, (repo,)).fetchone()


def check_approval(db, entry_id, config, lock):
    row = db.execute(SOURCE + "JOIN memory_log_items i ON i.root_id=s.root_id WHERE i.entry_id=?",
                     (entry_id,)).fetchone()
    if not row:
        return
    if not config or evidence(db, row, config, lock)[1] or suppressed(db, row["root_id"]):
        raise UserError("journal evidence unavailable or authorization changed")
    entry = db.execute("SELECT * FROM memory_entries WHERE id=?" + lock, (entry_id,)).fetchone()
    candidate = {k: entry[k] for k in ("title", "content", "kind", "scope", "memory_key")}
    if (entry["owner_id"] != row["owner_id"] or entry["repository"] != row["repository"]
            or entry["project_id"] != row["project_id"] or entry["source_ticket_id"] != row["task_id"]
            or not db.execute("SELECT 1 FROM memory_log_items WHERE entry_id=? AND candidate_digest=?",
                              (entry_id, digest(candidate))).fetchone()):
        raise UserError("journal proposal changed")
    if not db.execute("SELECT 1 FROM memory_evidence WHERE entry_id=? AND interaction_id IN (?,?)",
                      (entry_id, row["root_id"], row["interaction_id"])).fetchone():
        raise UserError("journal evidence no longer matches the proposal")


def batch_lease(db, batch, store):
    key = ("memory", batch["mode"], batch["policy"], batch["partition_key"])
    receipt = db.execute("SELECT lease_generation,result_ref FROM consumer_results WHERE " + leases.KEY +
                         " AND object_key=? AND outcome='running'", (*key, batch["batch_id"])).fetchone()
    if not receipt or receipt["result_ref"] != leases.instance(store):
        raise leases.LeaseLost()
    lease = leases.Lease(key, receipt["result_ref"], receipt["lease_generation"])
    lease.require(db)
    if batch["lease_until"] <= leases.clock(db):
        raise leases.LeaseLost()
    return lease


def check_send(db, scope):
    """Revalidate this batch in the same transaction as the send intent and budget reservation."""
    lock = " FOR UPDATE" if scope.store.backend == "postgresql" else ""
    auth = authority(db, scope.repository, lock)
    batch = db.execute("SELECT * FROM memory_log_batches WHERE batch_id=?" + lock, (scope.trace,)).fetchone()
    if (not batch or auth["publisher"] == "paused" or batch["state"] != "calling"
            or batch["generation"] != auth["generation"]
            or (batch["mode"] == "publish" and auth["publisher"] != "journal")):
        raise UserError("journal memory lease lost before send")
    batch_lease(db, batch, scope.store)
    rows = db.execute(SOURCE + "JOIN memory_log_items i ON i.root_id=s.root_id "
                      "WHERE i.batch_id=? AND i.outcome='claimed'", (scope.trace,)).fetchall()
    if not rows or any(evidence(db, row, scope.store.memory_config, lock)[1]
                       or suppressed(db, row["root_id"]) for row in rows):
        raise UserError("journal evidence unavailable before send")
    batch_lease(db, batch, scope.store)


def publish(db, source, candidate, automatic):
    actor, project, task = source["owner_id"], source["project_id"], source["task_id"]
    scope = candidate["scope"]
    subject = {"resident": actor, "preference": actor, "project": project, "task": task}[scope]
    if not subject or (project and scope in ("resident", "preference")):
        return "invalid_scope", None
    origin = source["interaction_id"] if scope == "task" else source["root_id"]
    entry = versions.make_entry(
        repository=source["repository"], kind=candidate["kind"], title=candidate["title"],
        content=candidate["content"], project_id=project, owner_id=actor, scope=scope,
        subject_id=subject, memory_key=candidate["memory_key"], source_ticket_id=task,
        source_thread_id=source["thread_id"], evidence_refs=["interaction:" + source["interaction_id"]])
    key = versions._key(entry)
    head = versions._lock(db, key)
    version = versions._version(db, origin, key[0])
    if not version or version <= head["source_version"]:
        return "stale_or_unversioned", None
    if already_consumed(db, source["root_id"]):
        return "previously_consumed", None
    if head["entry_id"]:
        prior = versions._entry(db, head["entry_id"])
        if prior["status"] in ("forgotten", "revoked", "archived"):
            return "suppressed", None
        # Automatic extraction may update a previous automatic preference, never override a manual edit.
        automatic = automatic and bool(db.execute(
            "SELECT 1 FROM memory_log_items WHERE entry_id=? AND reason='published'",
            (prior["id"],)).fetchone())
    if automatic:
        versions._publish(db, head, entry, origin, version)
        return "published", entry["id"]
    versions._insert(db, entry)
    versions._evidence(db, entry, origin, version, "pending_review")
    return "pending_review", entry["id"]
