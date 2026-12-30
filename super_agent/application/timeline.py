"""Read-only projections of the interaction journal with a separate access audit."""
from ..infrastructure.traffic import bind_project
from contextlib import nullcontext
from dataclasses import dataclass
import hashlib
import hmac
import json
import re
import uuid

from ..domain.clock import now
from ..domain.errors import UserError
from ..infrastructure.journal import label
from .router import Router


def is_step_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"(?:S|repair-)[0-9]{1,4}(?:\.[0-9]{1,4}){0,4}", value))


@dataclass(frozen=True)
class Viewer:
    actor: str
    channel: str
    repository: str

    @classmethod
    def from_config(cls, config):
        # A dashboard session is shared. Never treat a query parameter as an identity.
        actors = [a for a in config.allowed_actors if not a.startswith("v1:")]
        actor = config.dashboard_actor or (actors[0] if len(actors) == 1 else "")
        return cls(actor if actor in actors else "", config.dashboard_source, config.repository)

    def project(self, db, project):
        if not self.actor or Router._authorized_project(db, {
            "actor": self.actor, "source": self.channel, "repository": self.repository, "project_id": project
        }) is False:
            raise KeyError
        bind_project(project)
        return project

    def task(self, db, task_id):
        row = db.execute(
            "SELECT t.project_id,t.status,k.thread_id FROM tasks t JOIN events v ON v.id=t.event_id "
            "JOIN tickets k ON k.id=t.id WHERE t.id=? AND t.actor=? AND t.repository=? AND v.source=?",
            (task_id, self.actor, self.repository, self.channel)).fetchone()
        if not row:
            raise KeyError
        self.project(db, row["project_id"])
        return row

    def thread(self, db, thread_id):
        row = db.execute(
            "SELECT b.project_id,t.status FROM threads t JOIN thread_bindings b ON b.thread_id=t.id "
            "WHERE t.id=? AND b.owner=? AND b.source=? AND b.scope_status IN ('bound','unbound') "
            "AND EXISTS (SELECT 1 FROM thread_events te JOIN events v ON v.id=te.event_id "
            "WHERE te.thread_id=t.id AND v.repository=? AND v.source=?)",
            (thread_id, self.actor, self.channel, self.repository, self.channel)).fetchone()
        if not row:
            raise KeyError
        self.project(db, row["project_id"])
        return row


def check_task(app, task_id):
    with app.store.tx(write=False) as db:
        return Viewer.from_config(app.engine.config).task(db, task_id)["thread_id"]


def check_stream(app, thread_id, *, db=None):
    """The existing snapshot includes the whole thread. Do not stream mixed ownership."""
    viewer = Viewer.from_config(app.engine.config)
    with (app.store.tx(write=False) if db is None else nullcontext(db)) as db:
        row = viewer.thread(db, thread_id)
        actor = ("CAST(v.payload AS json)->>'actor'" if app.store.backend == "postgresql"
                 else "json_extract(v.payload,'$.actor')")
        foreign = db.execute(
            "SELECT 1 FROM tickets k JOIN tasks t ON t.id=k.id JOIN events v ON v.id=t.event_id "
            "WHERE k.thread_id=? AND (t.actor<>? OR v.source<>? OR t.repository<>? "
            "OR COALESCE(t.project_id,'')<>?) "
            "UNION ALL SELECT 1 FROM thread_events te JOIN events v ON v.id=te.event_id "
            "WHERE te.thread_id=? AND (v.source<>? OR v.repository<>? OR COALESCE(v.project_id,'')<>? "
            f"OR COALESCE({actor},'')<>?) "
            "UNION ALL SELECT 1 FROM background_jobs j WHERE j.thread_id=? AND "
            "((j.job_repository IS NOT NULL AND j.job_repository<>?) OR COALESCE(j.project_id,'')<>? "
            "OR (j.task_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM tickets k "
            "WHERE k.id=j.task_id AND k.thread_id=j.thread_id))) LIMIT 1",
            (thread_id, viewer.actor, viewer.channel, viewer.repository, row["project_id"] or "",
             thread_id, viewer.channel, viewer.repository, row["project_id"] or "", viewer.actor,
             thread_id, viewer.repository, row["project_id"] or "")).fetchone()
        if foreign:
            raise KeyError
        return viewer


def _scope(db, viewer, field, target):
    if field == "focus_id":
        # A standalone call has no task or inbox receipt. Never accept this
        # shorter lookup as a substitute for either of their access checks.
        row = db.execute(
            "SELECT project_id,thread_id FROM interaction_events WHERE interaction_id=? AND task_id IS NULL "
            "AND receipt_id IS NULL AND owner_id=? AND repository=? AND source=? "
            "AND (principal_id IS NULL OR principal_id=?) AND kind IN ('model.started','tool.proposed')",
            (target, viewer.actor, viewer.repository, "journal:" + viewer.channel, viewer.actor)).fetchone()
        if not row:
            raise KeyError
        if row["thread_id"] and viewer.thread(db, row["thread_id"])["project_id"] != row["project_id"]:
            raise KeyError
        return viewer.project(db, row["project_id"]), "recorded", None
    if field == "task_id":
        row = viewer.task(db, target)
        return row["project_id"], row["status"], None
    if field == "thread_id":
        row = viewer.thread(db, target)
        return row["project_id"], row["status"], None
    if field == "receipt_id":
        row = db.execute(
            "SELECT m.project_id,m.status,v.decision FROM message_inbox m LEFT JOIN events v ON v.id=m.event_id "
            "WHERE m.receipt_id=? AND m.actor=? AND m.principal_id=? AND m.repository=? AND m.source=?",
            (target, viewer.actor, viewer.actor, viewer.repository, viewer.channel)).fetchone()
        if row:
            return viewer.project(db, row["project_id"]), row["status"], row["decision"]
    if field == "memory_id":
        row = db.execute(
            "SELECT project_id,status FROM memory_entries WHERE id=? AND repository=? "
            "AND (owner_id=? OR (owner_id IS NULL AND project_id IS NOT NULL))",
            (target, viewer.repository, viewer.actor)).fetchone()
        if row:
            return viewer.project(db, row["project_id"]), row["status"], None
    raise KeyError


def _authorized_events(viewer, project):
    # Include pre-routing attempts via the receipt or original trace. Reapply ownership,
    # repository, source and project on the outer event, including on every body read.
    where = ("e.owner_id=? AND e.repository=? AND COALESCE(e.project_id,'')=? "
             "AND (e.principal_id IS NULL OR e.principal_id=?) AND (e.source=? ")
    params = [viewer.actor, viewer.repository, project or "", viewer.actor, "journal:" + viewer.channel]
    if viewer.channel == "manual":
        where += "OR e.source='web_inbox' OR substr(e.source,1,10)='web_inbox.' "
    where += ("OR (e.source IN ('ctx_info','ctx_candidate','ticket_summary') AND EXISTS ("
              "SELECT 1 FROM tasks t JOIN events v ON v.id=t.event_id WHERE t.id=e.task_id "
              "AND t.actor=e.owner_id AND v.source=?))) AND ")
    params.append(viewer.channel)
    return where, params


def _filter(viewer, project, field, target):
    where, params = _authorized_events(viewer, project)
    if field == "receipt_id":
        where += "e.receipt_id=?"
        params.append(target)
    elif field == "memory_id":
        where += ("EXISTS (SELECT 1 FROM memory_evidence me JOIN interaction_events src "
                  "ON src.interaction_id=me.interaction_id WHERE me.entry_id=? AND "
                  "(me.interaction_id=e.interaction_id OR (src.receipt_id=e.receipt_id AND "
                  "src.owner_id=e.owner_id AND e.kind='router.input')))")
        params.append(target)
    else:
        # field is selected exclusively by _scope above.
        matches = (f"e.{field}=? OR e.receipt_id IN (SELECT receipt_id FROM message_inbox WHERE {field}=?) "
                  f"OR e.trace_id IN (SELECT x.trace_id FROM interaction_events x WHERE x.{field}=? "
                  "AND x.kind='router.decision' AND x.source=e.source AND x.owner_id=e.owner_id "
                  f"AND x.repository=e.repository AND COALESCE(x.project_id,'')=COALESCE(e.project_id,'') "
                  f"AND e.{field} IS NULL)")
        params.extend([target] * 3)
        if field == "thread_id":
            matches += " OR e.task_id IN (SELECT id FROM tickets WHERE thread_id=?)"
            params.append(target)
        where += "(" + matches + ")"
    return where, params


def _focus(db, viewer, project, field, target, identity):
    # A trace can contain many executor and verifier calls. Follow only the
    # selected root, its own tools, their attempts/dispatches and results.
    where, params = _authorized_events(viewer, project)
    scope = "e.task_id IS NULL AND e.receipt_id IS NULL" if field == "focus_id" else f"e.{field}=?"
    root = db.execute(
        "SELECT e.trace_id,e.source,e.task_id,e.receipt_id FROM interaction_events e WHERE " + where +
        scope + " AND e.interaction_id=? AND e.kind IN ('model.started','tool.proposed')",
        [*params, *([] if field == "focus_id" else [target]), identity]).fetchone()
    if not root:
        raise KeyError
    # Approval can attach only model.started to a task. The original request
    # and response still have their original trace and receipt, but no task ID.
    where += """e.trace_id=? AND e.source=? AND COALESCE(e.receipt_id,'')=?
        AND (e.task_id IS NULL OR e.task_id=?)
        AND (substr(e.kind,1,6)='model.' OR substr(e.kind,1,8)='attempt.' OR substr(e.kind,1,5)='tool.')
        AND e.interaction_id IN (
        WITH roots AS (
            SELECT interaction_id FROM interaction_events WHERE interaction_id=?
            UNION ALL
            SELECT t.interaction_id FROM interaction_events x JOIN tool_calls t ON t.interaction_id=x.interaction_id
            JOIN model_calls m ON m.call_id=t.call_id WHERE m.interaction_id=? AND x.trace_id=?
        ), children AS (
            SELECT r.origin_id AS interaction_id FROM event_relations r JOIN roots p ON p.interaction_id=r.target_id
            WHERE r.relation IN ('attempt','execution','dispatch','result')
        )
        SELECT interaction_id FROM roots UNION ALL SELECT interaction_id FROM children
        UNION ALL SELECT r.origin_id FROM event_relations r JOIN children c ON c.interaction_id=r.target_id
        WHERE r.relation='result')"""
    return where, [*params, root["trace_id"], root["source"], root["receipt_id"] or "", root["task_id"],
                   identity, identity, root["trace_id"]]


def _usage(db, where, params):
    rows = db.execute(
        "SELECT c.model_role,c.legacy_role,c.operation,COUNT(DISTINCT c.call_id) AS requests,COUNT(a.attempt_id) AS attempts,"
        "COALESCE(SUM(COALESCE(u.input_tokens,0)+COALESCE(u.output_tokens,0)),0) AS tokens,"
        "SUM(CASE WHEN a.attempt_id IS NOT NULL AND (u.input_tokens IS NULL OR u.output_tokens IS NULL) "
        "THEN 1 ELSE 0 END) AS unknown FROM interaction_events e "
        "JOIN model_calls c ON c.interaction_id=e.interaction_id "
        "LEFT JOIN model_call_attempts a ON a.call_id=c.call_id "
        "LEFT JOIN model_usage u ON u.attempt_id=a.attempt_id WHERE " + where +
        " GROUP BY c.model_role,c.legacy_role,c.operation ORDER BY c.model_role,c.legacy_role,c.operation", params)
    return [{"role": label(r["legacy_role"] or r["model_role"]), "model_role": label(r["model_role"]),
             "operation": label(r["operation"]),
             **{k: int(r[k]) for k in ("requests", "attempts", "tokens", "unknown")}} for r in rows]


def _state(row):
    if not row["redaction_state"]:
        return "not_recorded"
    if row["expires_at"] and row["expires_at"] <= now():
        return "expired"
    if row["redaction_state"] == "reference_only" and row["fragment"]:
        return "fragment"
    if row["redaction_state"] in ("reference_only", "missing", "oversize"):
        return row["redaction_state"]
    if row["visibility"] != "restricted" or row["retention_class"] != "interaction":
        return "restricted"
    if not row["stored"]:
        return "missing"
    return "available" if row["redaction_state"] == "clean" else "redacted"


_SELECT = (
    "SELECT e.interaction_id,e.recorded_at,e.kind,e.task_id,e.receipt_id,e.thread_id,"
    "c.redaction_state,c.expires_at,c.visibility,c.retention_class,c.digest,"
    "EXISTS(SELECT 1 FROM ctx_info i JOIN memory_evidence me ON me.interaction_id=e.interaction_id "
    "JOIN memory_entries m ON m.id=me.entry_id WHERE e.source='ctx_info' AND i.object_id=e.source_key "
    "AND i.task_id=e.task_id AND i.content_sha256=c.digest AND i.status='valid' AND i.info_type='user_context' "
    "AND c.visibility='task' AND me.status IN ('active','approved') AND m.status='approved' "
    "AND m.owner_id=e.owner_id AND m.repository=e.repository AND COALESCE(m.project_id,'')=COALESCE(e.project_id,'')) AS fragment,"
    "EXISTS(SELECT 1 FROM interaction_bodies b WHERE b.content_ref=c.content_ref AND b.version=c.version) AS stored,"
    "c.content_ref,c.version,mc.model_role,mc.legacy_role,mc.operation,mc.status AS model_status,"
    "tc.tool_name,tc.status AS tool_status FROM interaction_events e "
    "LEFT JOIN interaction_contents c ON c.interaction_id=e.interaction_id AND c.version=("
    "SELECT MAX(v.version) FROM interaction_contents v WHERE v.interaction_id=e.interaction_id) "
    "LEFT JOIN model_calls mc ON mc.interaction_id=e.interaction_id "
    "LEFT JOIN tool_calls tc ON tc.interaction_id=e.interaction_id WHERE ")


def _body(db, where, params, identity):
    row = db.execute(_SELECT + where + " AND e.interaction_id=?", [*params, identity]).fetchone()
    if not row:
        raise KeyError
    state = _state(row)
    data = None
    if state == "fragment":
        # A task reference can be compacted or revoked. Never substitute a new version or a summary.
        info = db.execute(
            "SELECT i.content FROM ctx_info i JOIN interaction_events e ON e.source_key=i.object_id "
            "AND e.task_id=i.task_id WHERE e.interaction_id=? AND i.status='valid' AND i.info_type='user_context'",
            (identity,)).fetchone()
        if not info or hashlib.sha256(info["content"].encode()).hexdigest() != row["digest"]:
            state = "missing"
        else:
            data = label(info["content"])
    if state in ("available", "redacted"):
        item = db.execute("SELECT body FROM interaction_bodies WHERE content_ref=? AND version=?",
                          (row["content_ref"], row["version"])).fetchone()
        if not item or hashlib.sha256(item["body"].encode()).hexdigest() != row["digest"]:
            state = "missing"
        else:
            data = json.loads(item["body"])
    return {"interaction_id": identity, "content_state": state, "body": data}


def worker_metadata(db, rows):
    """Project only bounded, machine-generated counters from authorized journal rows."""
    ids = {r["interaction_id"] for r in rows if r["kind"] in ("model.started", "step.passed", "step.rejected")}
    result = {}
    if not ids:
        return result
    for row in db.execute(
            "SELECT c.interaction_id,c.digest,b.body FROM interaction_contents c JOIN interaction_bodies b "
            "ON b.content_ref=c.content_ref AND b.version=c.version WHERE c.visibility='restricted' "
            "AND c.retention_class='interaction' AND c.redaction_state='clean' AND c.size_bytes<=2048 "
            "AND (c.expires_at IS NULL OR c.expires_at>?) AND c.version=(SELECT MAX(v.version) "
            "FROM interaction_contents v WHERE v.interaction_id=c.interaction_id) "
            "AND c.interaction_id IN (" + ",".join("?" for _ in ids) + ")", [now(), *ids]):
        if hashlib.sha256(row["body"].encode()).hexdigest() != row["digest"]:
            continue
        try:
            data = json.loads(row["body"])
        except (ValueError, RecursionError):
            continue
        if not isinstance(data, dict):
            continue
        entry = result[row["interaction_id"]] = {}
        if type(data.get("turn")) is int and 1 <= data["turn"] <= 10**7:
            entry["turn"] = data["turn"]
        if data.get("summary_only") is True:
            entry["summary_only"] = True
        if is_step_id(data.get("step_id")):
            entry["step_id"] = data["step_id"]
    return result


def _actions(db, items):
    # Resolve child events on this page only. A transport result and a registry
    # return are two edges away from the model request / tool proposal.
    ids = [key for key, item in items.items() if item["kind"].startswith(("model.", "attempt.", "tool."))]
    if not ids:
        return
    for row in db.execute("""
        SELECT e.interaction_id,m.model_role,m.legacy_role,m.operation,t.tool_name,t.step_id,
               t.interaction_id AS tool_event_id,
               a.attempt_no,a.elapsed_ms,u.input_tokens,u.output_tokens
        FROM interaction_events e
        LEFT JOIN event_relations r ON r.origin_id=e.interaction_id
            AND r.relation IN ('attempt','execution','dispatch','result')
        LEFT JOIN event_relations p ON p.origin_id=r.target_id AND p.relation IN ('attempt','dispatch')
        JOIN interaction_events root ON root.interaction_id=COALESCE(p.target_id,r.target_id,e.interaction_id)
            AND root.trace_id=e.trace_id AND root.source=e.source AND root.owner_id=e.owner_id
            AND root.repository=e.repository AND COALESCE(root.project_id,'')=COALESCE(e.project_id,'')
            AND (e.task_id IS NULL OR root.task_id=e.task_id)
            AND COALESCE(root.receipt_id,'')=COALESCE(e.receipt_id,'')
            AND (root.principal_id IS NULL OR root.principal_id=e.owner_id)
        LEFT JOIN model_calls m ON m.interaction_id=root.interaction_id
        LEFT JOIN tool_calls t ON t.interaction_id=root.interaction_id
        LEFT JOIN model_call_attempts a ON a.call_id=m.call_id AND substr(e.kind,1,8)='attempt.'
            AND a.attempt_id=substr(e.source_key,length(e.kind)+2)
        LEFT JOIN model_usage u ON u.attempt_id=a.attempt_id
        WHERE e.interaction_id IN (""" + ",".join("?" for _ in ids) + ")", ids):
        entry = items[row["interaction_id"]]
        if row["model_role"]:
            entry.update(model_role=label(row["model_role"]), role=label(row["legacy_role"] or row["model_role"]),
                         operation=label(row["operation"]))
        if row["tool_name"]:
            entry["tool"] = label(row["tool_name"])
            entry["tool_event_id"] = row["tool_event_id"]
            if is_step_id(row["step_id"]):
                entry["step_id"] = row["step_id"]
        if row["attempt_no"]:
            entry["attempt"] = row["attempt_no"]
            if entry["kind"] != "attempt.started":
                entry.update(elapsed_ms=row["elapsed_ms"], inputs=row["input_tokens"], outputs=row["output_tokens"])


def _items(db, rows, viewer, project):
    items = {}
    worker = worker_metadata(db, rows)
    for row in rows:
        identity = row["interaction_id"]
        items[identity] = {
            "interaction_id": identity, "at": row["recorded_at"], "kind": label(row["kind"]),
            "content_state": _state(row), "role": label(row["legacy_role"] or row["model_role"]),
            "model_role": label(row["model_role"]),
            "operation": label(row["operation"]), "tool": label(row["tool_name"]),
            "status": label(row["model_status"] or row["tool_status"]), "memories": [],
            **worker.get(identity, {}),
            **{name: row[name] for name in ("task_id", "receipt_id", "thread_id") if row[name]},
        }
    if items:
        _actions(db, items)
        marks = ",".join("?" for _ in items)
        for evidence in db.execute(
                "SELECT me.interaction_id,me.entry_id,me.status,me.revision,m.status AS current_status "
                "FROM memory_evidence me JOIN memory_entries m ON m.id=me.entry_id "
                f"WHERE me.interaction_id IN ({marks}) AND m.repository=? AND COALESCE(m.project_id,'')=? "
                "AND (m.owner_id=? OR (m.owner_id IS NULL AND m.project_id IS NOT NULL)) "
                "ORDER BY me.revision,me.entry_id",
                [*items, viewer.repository, project or "", viewer.actor]):
            items[evidence["interaction_id"]]["memories"].append({
                key: evidence[key] for key in ("entry_id", "revision", "status", "current_status")})
    return list(items.values())


def _page(db, viewer, projection, sign, field, target, limit, cursor, identity, focus):
    project, status, decision = _scope(db, viewer, field, target)
    if focus:
        where, params = _focus(db, viewer, project, field, target, focus)
    else:
        where, params = _filter(viewer, project, field, target)
    if identity:
        result = _body(db, where, params, identity)
        viewer.project(db, project)
        return result

    def tag(key):
        scope = [viewer.actor, viewer.channel, viewer.repository, project, field, target, key]
        return sign(scope + [focus] if focus else scope)

    window = where
    values = list(params)
    if cursor:
        anchor, _, signature = cursor.partition(".")
        if not hmac.compare_digest(tag(anchor).encode(), signature.encode()):
            raise KeyError
        row = db.execute("SELECT e.recorded_at FROM interaction_events e WHERE " + where +
                         " AND e.interaction_id=?", [*params, anchor]).fetchone()
        if not row:
            raise KeyError
        window += " AND (e.recorded_at,e.interaction_id)<(?,?)"
        values.extend([row["recorded_at"], anchor])
    rows = db.execute(_SELECT + window + " ORDER BY e.recorded_at DESC,e.interaction_id DESC LIMIT ?",
                      [*values, limit + 1]).fetchall()
    if field == "memory_id" and not rows:
        raise KeyError
    items = _items(db, rows[:limit], viewer, project)
    next_cursor = None
    if len(rows) > limit:
        key = items[-1]["interaction_id"]
        next_cursor = key + "." + tag(key)
    applied = False
    if not focus and field in ("receipt_id", "task_id"):
        applied = bool(db.execute(f"SELECT 1 FROM task_directives WHERE {field}=? AND applied_at IS NOT NULL LIMIT 1",
                                  (target,)).fetchone())
    evidence = []
    if not focus and field == "task_id":
        evidence = [dict(row) for row in db.execute(
            "SELECT checked_at,exit_code FROM delivery_checks WHERE ticket_id=?", (target,))]
    usage = _usage(db, where, params)
    viewer.project(db, project)
    return {"items": items, "next_cursor": next_cursor, "status": status, "decision": decision, "checks": evidence,
            "directive_applied": applied, "usage": usage, **projection}


class Denied(UserError):
    pass


def read(app, params, *, sign, authenticated, local_dashboard=False, operation="list", identity=None):
    config = app.engine.config
    viewer = Viewer.from_config(config)
    fields = {"receipt_id", "task_id", "thread_id", "memory_id"}
    keys = fields.intersection(params)
    if not keys and "focus_id" in params:
        keys.add("focus_id")
    if (len(keys) != 1 or set(params) - fields - {"focus_id"} - ({"limit", "cursor"} if not identity else set())
            or any(len(values) != 1 for values in params.values())):
        raise UserError("请指定唯一的回执、话题、任务或记忆。")
    field = keys.pop()
    target = params[field][0]
    focus = params.get("focus_id", [None])[0]
    if focus is not None and (field not in ("task_id", "receipt_id", "focus_id") or not re.fullmatch("[a-f0-9]{32}", focus)):
        raise UserError("请指定有效的调用记录及其所属任务或回执。")
    limit = params.get("limit", ["25"])[0]
    cursor = params.get("cursor", [""])[0]
    if (not re.fullmatch("[a-zA-Z0-9_-]{1,128}", target)
            or (identity is not None and not re.fullmatch("[a-zA-Z0-9_-]{1,128}", identity))
            or not re.fullmatch("[0-9]{1,2}", limit) or not 1 <= int(limit) <= 50 or len(cursor) > 120):
        raise UserError("时间线查询参数无效，每页允许 1 到 50 条。")
    local_call = bool(focus and local_dashboard and config.local_dashboard_access)
    capabilities = {"can_read_body": config.timeline_body_access and (authenticated or local_call),
                    "can_export": authenticated and config.timeline_export_access}
    result, failure = None, None
    with app.store.tx() as db:
        try:
            if (operation == "body" and not capabilities["can_read_body"]
                    or operation == "export" and not capabilities["can_export"]):
                raise Denied("此操作需要登录并启用对应的时间线权限。")
            result = _page(db, viewer, capabilities, sign, field, target, int(limit), cursor, identity, focus)
        except (KeyError, Denied) as exc:
            failure = exc
        # Commit denials too. No query string, body, credentials or interaction payload.
        digest = hashlib.sha256(json.dumps([target, identity, cursor, focus]).encode()).hexdigest()
        db.execute("INSERT INTO interaction_access_audit VALUES(?,?,?,?,?,?,?,?,?)",
                   (uuid.uuid4().hex, now(), viewer.actor, viewer.channel, operation, field, digest,
                    "denied" if failure else "ok", len(result.get("items", [1])) if result else 0))
    if failure:
        raise failure
    return result
