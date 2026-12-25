"""Memory publication and provenance. Each public function runs in one write transaction."""
import json
import uuid

from ..domain.clock import now
from ..domain.errors import UserError
from .interactions import record, scope_id, task_identity


def _key(row):
    subject = row["subject_id"] or row["project_id"] or row["owner_id"]
    return (scope_id(row["repository"], row["scope"], subject, row["owner_id"]),
            (row["memory_key"] or row["title"]).strip())


def _evidence(db, row, event, version, status):
    db.execute(
        "INSERT INTO memory_evidence(entry_id,revision,scope_id,memory_key,interaction_id,source_version,status) "
        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(entry_id,interaction_id) DO UPDATE SET "
        "revision=excluded.revision,status=excluded.status",
        (row["id"], row["revision"], *_key(row), event, version, status))


def seed_baseline(db, backend):
    """Keep original IDs and audit history. Old task-local numbers have no order in this epoch."""
    check = ("SELECT 1 FROM information_schema.tables WHERE table_schema=current_schema() "
             "AND table_name='memory_entries'" if backend in ("postgres", "postgresql") else
             "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_entries'")
    if not db.execute(check).fetchone():
        return  # Standalone context store.
    rows = db.execute(
        "SELECT m.* FROM memory_entries m WHERE NOT EXISTS "
        "(SELECT 1 FROM memory_evidence e WHERE e.entry_id=m.id) "
        "ORDER BY revision DESC,updated_at DESC,id").fetchall()
    for row in rows:
        event = record(db, source="memory_baseline", key=row["id"], kind=row["status"],
                       epoch="historical", occurred_at=row["created_at"], repository=row["repository"],
                       owner=row["owner_id"], project=row["project_id"])
        _evidence(db, row, event, 0, row["status"])
        if row["status"] in ("approved", "active", "forgotten", "archived", "revoked"):
            inserted = db.execute(
                "INSERT INTO memory_heads(scope_id,memory_key,entry_id,interaction_id) "
                "VALUES(?,?,?,?) ON CONFLICT(scope_id,memory_key) DO NOTHING",
                (*_key(row), row["id"], event)).rowcount
            if not inserted and row["status"] in ("approved", "active"):
                # Legacy NULL owners could bypass the old partial unique index.
                # Preserve the row for review, but never recall two active versions.
                db.execute("UPDATE memory_entries SET status='pending_review' WHERE id=?", (row["id"],))
                _evidence(db, row, event, 0, "pending_review")
                _review(db, _key(row), event, "duplicate_baseline")


def _lock(db, key):
    # Lock even if there was no previous revision. The caller holds the key
    # through evidence checks, supersession, publication and audit writes.
    return db.execute(
        "INSERT INTO memory_heads(scope_id,memory_key) VALUES(?,?) "
        "ON CONFLICT(scope_id,memory_key) DO UPDATE SET memory_key=excluded.memory_key RETURNING *",
        key).fetchone()


def _entry(db, entry_id):
    row = db.execute("SELECT * FROM memory_entries WHERE id=?", (entry_id,)).fetchone()
    if not row:
        raise KeyError(entry_id)
    return dict(row)


def _version(db, event, scope):
    row = db.execute("SELECT source_version FROM interaction_versions WHERE interaction_id=? AND scope_id=?",
                     (event, scope)).fetchone()
    return int(row["source_version"]) if row else 0


def _manual(db, row, action):
    event = record(db, source="memory_manual", key=uuid.uuid4().hex, kind=action,
                   scopes=[_key(row)[0]], repository=row["repository"],
                   owner=row["owner_id"], project=row["project_id"])
    return event, _version(db, event, _key(row)[0])


def _review(db, key, source, reason):
    db.execute("INSERT INTO memory_reviews(scope_id,memory_key,source_key,reason,created_at) "
               "VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING", (*key, source, reason, now()))
    return {"applied": False, "reason": reason, "review_required": True}


def _insert(db, row):
    # Only internal column names are accepted here.
    fields = ("id", "repository", "kind", "title", "content", "tags", "source_ticket_id",
              "source_thread_id", "status", "created_at", "updated_at", "project_id", "owner_id",
              "scope", "subject_id", "memory_key", "revision", "source_event_seq", "evidence_json",
              "supersedes_id")
    db.execute(f"INSERT INTO memory_entries({','.join(fields)}) VALUES({','.join('?' for _ in fields)})",
               tuple(row.get(name) for name in fields))


def _advance(db, head, row, event, version, direct_seq=0):
    key = _key(row)
    if head["interaction_id"] and head["interaction_id"] != event:
        relation = {"revoked": "revokes", "archived": "archives", "forgotten": "forgets"}.get(
            row["status"], "corrects")
        db.execute("INSERT INTO event_relations(origin_id,target_id,relation) VALUES(?,?,?) "
                   "ON CONFLICT DO NOTHING", (event, head["interaction_id"], relation))
        db.execute("UPDATE memory_evidence SET status=? WHERE entry_id=? AND interaction_id=? "
                   "AND status IN ('approved','active')",
                   ("superseded" if row["status"] == "approved" else row["status"],
                    head["entry_id"], head["interaction_id"]))
    _evidence(db, row, event, version, row["status"])
    db.execute("UPDATE memory_heads SET entry_id=?,interaction_id=?,source_version=?,direct_seq=? "
               "WHERE scope_id=? AND memory_key=?", (row["id"], event, version, direct_seq, *key))


def _publish(db, head, row, event, version, *, pending=False, direct_seq=0):
    if not version or version <= head["source_version"]:
        raise UserError("memory source is stale or unversioned; review a new proposal")
    previous = head["entry_id"]
    row.update(status="approved", supersedes_id=previous, updated_at=now())
    if previous:
        row["revision"] = _entry(db, previous)["revision"] + 1
        db.execute("UPDATE memory_entries SET status='superseded',updated_at=? "
                   "WHERE id=? AND status IN ('approved','active')", (row["updated_at"], previous))
    if pending:
        db.execute("UPDATE memory_entries SET status='approved',updated_at=?,revision=?,supersedes_id=? "
                   "WHERE id=?", (row["updated_at"], row["revision"], previous, row["id"]))
    else:
        _insert(db, row)
    _advance(db, head, row, event, version, direct_seq)
    return {**row, "applied": True, "interaction_id": event, "source_version": version,
            "supersedes": previous}


def make_entry(*, repository, kind, title, content, tags="", project_id=None, owner_id=None,
               scope="project", subject_id=None, memory_key="", revision=1, source_event_seq=0,
               evidence_refs=None, source_ticket_id=None, source_thread_id=None, status="pending_review"):
    stamp = now()
    return dict(id=uuid.uuid4().hex, repository=repository, kind=kind, title=title[:200],
                content=content[:4000], tags=tags[:500], source_ticket_id=source_ticket_id,
                source_thread_id=source_thread_id, status=status, created_at=stamp, updated_at=stamp,
                project_id=project_id or None, owner_id=owner_id or None, scope=scope or "project",
                subject_id=subject_id or project_id or owner_id or None,
                memory_key=(memory_key or title).strip(), revision=max(1, int(revision or 1)),
                source_event_seq=max(0, int(source_event_seq or 0)),
                evidence_json=json.dumps(list(evidence_refs or []), ensure_ascii=False))


def propose(db, row, *, ticket=False):
    # Allocate on proposal, never when the reviewer eventually clicks Approve.
    head = _lock(db, _key(row))
    if ticket:
        scope = _key(row)[0]
        event = record(db, source="ticket_summary", key=row["source_ticket_id"], kind="proposal",
                       scopes=[scope], repository=row["repository"], project=row["project_id"],
                       task=row["source_ticket_id"], thread=row["source_thread_id"])
        version = _version(db, event, scope)
    else:
        event, version = _manual(db, row, "proposal")
    if row["status"] in ("approved", "active"):
        _publish(db, head, row, event, version)
    else:
        _insert(db, row)
        _evidence(db, row, event, version, row["status"])
    return row["id"]


def change_status(db, entry_id, status, *, lock=""):
    # Use the same task -> key lock order as ticket completion.
    proposal = db.execute(
        "SELECT i.* FROM interaction_events i JOIN memory_evidence e ON i.interaction_id=e.interaction_id "
        "WHERE e.entry_id=? AND i.source='ticket_summary'", (entry_id,)).fetchone()
    if proposal and status == "approved":
        binding = task_identity(db, proposal["task_id"], lock=lock)
        if (binding.get("repository") != proposal["repository"]
                or (binding.get("project_id") or None) != proposal["project_id"]):
            raise UserError("ticket source scope changed during review")
    head = _lock(db, _key(_entry(db, entry_id)))
    row = _entry(db, entry_id)
    if row["status"] == status:
        return row
    if status in ("approved", "rejected"):
        if row["status"] != "pending_review":
            raise UserError("only pending memory can be reviewed")
        if status == "approved":
            source = db.execute("SELECT * FROM memory_evidence WHERE entry_id=?", (entry_id,)).fetchone()
            if not source or _key(row) != (source["scope_id"], source["memory_key"]):
                raise UserError("memory source unavailable or scope changed")
            return _publish(db, head, row, source["interaction_id"], source["source_version"], pending=True)
    elif (status not in ("revoked", "archived", "forgotten") or head["entry_id"] != entry_id
          or row["status"] == "forgotten"):
        raise UserError("memory is no longer current")
    event, version = _manual(db, row, status)
    row.update(status=status, updated_at=now())
    db.execute("UPDATE memory_entries SET status=?,updated_at=? WHERE id=?", (status, row["updated_at"], entry_id))
    if status == "rejected":
        db.execute("UPDATE memory_evidence SET status='rejected' WHERE entry_id=?", (entry_id,))
        _evidence(db, row, event, version, status)
    else:
        _advance(db, head, row, event, version, head["direct_seq"])
    return row


def _origin(db, row, task, lock):
    """Resolve one claimed event against the task and the original immutable binding."""
    binding = task_identity(db, task, lock=lock)
    owner, repo, project = (binding.get(k) or None for k in ("actor", "repository", "project_id"))
    scope = row["scope"]
    subject = {"task": task, "project": project, "resident": owner, "preference": owner}.get(scope)
    row.update(repository=repo or "", owner_id=owner, subject_id=subject,
               project_id=project if scope in ("task", "project") else None)
    key = _key(row)
    ref = json.dumps([task, row["source_event_seq"]])
    if not owner or not repo or not subject:
        return _review(db, key, ref, "unknown_source_scope")
    head = _lock(db, key)
    info = db.execute(
        "SELECT i.object_id,i.status,i.info_type,i.content_sha256 FROM ctx_memory_events e "
        "JOIN ctx_info i ON e.info_id=i.object_id AND e.task_id=i.task_id "
        "WHERE e.task_id=? AND e.seq=?" + lock, (task, row["source_event_seq"])).fetchone()
    if not info or info["status"] != "valid" or info["info_type"] in (
            "memory_injected", "private_reasoning", "system_notice"):
        return _review(db, key, ref, "invalid_source")
    refs = set(json.loads(row["evidence_json"]))
    if refs and refs != {"info:" + info["object_id"]}:
        return _review(db, key, ref, "ambiguous_evidence")
    origin = db.execute(
        "SELECT e.*,c.digest FROM interaction_events e JOIN interaction_contents c "
        "ON c.interaction_id=e.interaction_id WHERE e.source='ctx_info' AND e.source_key=? "
        "AND e.source_revision=1 AND c.version=1", (info["object_id"],)).fetchone()
    if not origin or origin["source_epoch"] != "live":
        return _review(db, key, ref, "unversioned_source")
    event = origin["interaction_id"]
    if scope != "task" and info["info_type"] == "user_context":
        received = db.execute(
            "SELECT j.interaction_id,j.owner_id AS actor,j.repository,j.project_id FROM event_relations r "
            "JOIN interaction_events j ON j.interaction_id=r.target_id "
            "LEFT JOIN message_inbox m ON m.interaction_id=j.interaction_id "
            "WHERE r.origin_id=? AND r.relation IN ('initial_prompt','followup') AND COALESCE(m.task_id,j.task_id)=?",
            (event, task)).fetchone()
        if received:
            if (received["actor"], received["repository"], received["project_id"]) != (owner, repo, project):
                return _review(db, key, event, "source_binding_changed")
            event = received["interaction_id"]
    version = _version(db, event, key[0])
    if (not version or origin["task_id"] != task or origin["owner_id"] != owner
            or origin["repository"] != repo or origin["project_id"] != project
            or origin["digest"] != info["content_sha256"]):
        return _review(db, key, event, "source_binding_changed")
    return head, event, version


def decide(db, row, *, action, source_task_id, expected_interaction_id, lock):
    seq = row["source_event_seq"]
    if source_task_id is not None:
        origin = _origin(db, row, source_task_id, lock)
        if isinstance(origin, dict):
            return origin
        head, event, version = origin
    else:
        head = _lock(db, _key(row))
        event, version = None, None
    key = _key(row)
    current = _entry(db, head["entry_id"]) if head["entry_id"] else None
    if expected_interaction_id and expected_interaction_id != head["interaction_id"]:
        return _review(db, key, event or expected_interaction_id, "correction_target_changed")
    # Only direct legacy callers share a numeric sequence. Never compare it
    # to a task cursor, or promote such a replay across a cutover/manual write.
    direct_seq = seq if source_task_id is None else 0
    if current and direct_seq and not head["direct_seq"] and not expected_interaction_id:
        return _review(db, key, str(seq), "incomparable_source")
    if current and (event or direct_seq):
        incoming, latest = ((version, head["source_version"]) if event else (seq, head["direct_seq"]))
        if incoming < latest:
            return {"applied": False, "reason": "older_source_event"}
        if incoming == latest:
            same = action == "upsert" and current["status"] == "approved" and all(
                current[name] == row[name] for name in ("kind", "title", "content", "tags"))
            if same or (action != "upsert" and current["status"] == (
                    "revoked" if action == "revoke" else "archived")):
                return {"id": current["id"], "applied": False, "reason": "duplicate_source_event"}
            return _review(db, key, event or str(seq), "source_event_conflict")
    if not event:
        event, version = _manual(db, row, action)
    if action == "upsert":
        return _publish(db, head, row, event, version, direct_seq=direct_seq)
    status = "revoked" if action == "revoke" else "archived"
    if current:
        if current["status"] == "forgotten":
            return {"applied": False, "reason": "already_forgotten"}
        row = current
        row.update(status=status, source_event_seq=seq, updated_at=now())
        db.execute("UPDATE memory_entries SET status=?,updated_at=?,source_event_seq=? WHERE id=?",
                   (status, row["updated_at"], seq, row["id"]))
    else:
        row.update(status=status)
        _insert(db, row)
    _advance(db, head, row, event, version, direct_seq)
    return {**row, "applied": True, "interaction_id": event, "source_version": version}


def review_candidate(db, candidate, *, status, title, content, snapshot, lock):
    """Promote once; never locate a previous promotion by matching its text."""
    cid, task = candidate["candidate_id"], candidate["task_id"]
    stored = db.execute("SELECT * FROM ctx_candidates WHERE candidate_id=?" + lock, (cid,)).fetchone()
    if not stored or any(stored[k] != candidate[k] for k in (
            "task_id", "project", "title", "content", "source_version", "evidence_json")):
        raise UserError("candidate changed during review")
    source = db.execute("SELECT * FROM interaction_events WHERE source='ctx_candidate' "
                        "AND source_key=? AND source_revision=1", (cid,)).fetchone()
    prior = db.execute(
        "SELECT entry_id FROM memory_evidence WHERE interaction_id=?",
        (source["interaction_id"],)).fetchone() if source else None
    result = {"candidate_id": cid, "status": status}
    if status == "approved":
        if stored["status"] not in ("pending_review", "approved"):
            raise UserError("candidate is no longer pending")
        binding = task_identity(db, task, lock=lock)
        repo, owner, project = (binding.get(k) or None for k in ("repository", "actor", "project_id"))
        if (not source or not repo or not owner or source["task_id"] != task or source["owner_id"] != owner
                or source["repository"] != repo or source["project_id"] != project
                or (stored["project"] and stored["project"] != repo)):
            raise UserError("candidate source scope is missing or changed")
        row = make_entry(repository=repo, kind="lesson", title=title, content=content, tags="jit-context",
                         project_id=project, evidence_refs=candidate["evidence_refs"])
        key = _key(row)
        head = _lock(db, key)
        if snapshot:
            checkpoint = db.execute("SELECT snapshot_sha256 FROM ctx_checkpoints WHERE task_id=?" + lock,
                                    (task,)).fetchone()
            if not checkpoint or not checkpoint["snapshot_sha256"].startswith(snapshot):
                raise UserError("candidate source version is stale")
        if prior:
            previous = _entry(db, prior["entry_id"])
            if previous["status"] != "approved" or head["entry_id"] != previous["id"]:
                raise UserError("candidate promotion is no longer active")
            result = {**previous, "deduped": True}
        else:
            event = source["interaction_id"]
            result = _publish(db, head, row, event, _version(db, event, key[0]))
        result["promoted_from_context_candidate"] = True
    elif status == "revoked":
        result["revoked_memory_entries"] = []
        if prior and _entry(db, prior["entry_id"])["status"] == "approved":
            revoked = change_status(db, prior["entry_id"], "archived")
            result.update(project_id=revoked["project_id"], repository=revoked["repository"])
            result["revoked_memory_entries"].append(prior["entry_id"])
        elif not prior and stored["status"] == "approved":
            raise UserError("historical candidate has no reliable promotion link; revoke the entry directly")
    elif status != "rejected" or stored["status"] not in ("pending_review", "rejected"):
        raise UserError("candidate cannot be rejected")
    db.execute("UPDATE ctx_candidates SET status=? WHERE candidate_id=?", (status, cid))
    return result
