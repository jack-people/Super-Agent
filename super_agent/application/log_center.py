"""Dashboard log feed. Scope events before paging and expose only diagnostic metadata."""
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import re
import uuid

from ..domain.clock import now
from ..domain.errors import DatabaseUnavailable, UserError
from ..infrastructure.journal import label
from . import log_diagnostics as diagnostics
from .timeline import Viewer, is_step_id, worker_metadata


CATEGORIES = {
    "model": "e.kind='model.started'",
    "tool": "e.kind='tool.proposed'",
    "route": "e.kind IN ('router.decision','router.rejected')",
    "task": ("substr(e.kind,1,10)='execution.' OR substr(e.kind,1,13)='verification.' "
             "OR e.kind IN ('step.passed','step.rejected','watchdog.action','watchdog.nudge','message.received','message.completed',"
             "'message.failed','message.needs_review','batch.failed','batch.result')"),
    "alert": "substr(e.kind,1,6)='alert.'",
    "service": "substr(e.kind,1,8)='service.' OR substr(e.kind,1,9)='delivery.'",
}
PROBLEMS = ("failed", "blocked", "unknown", "needs_review", "rejected", "open", "fallback", "timed_out", "dead")
STATUSES = set(PROBLEMS) | set(("started succeeded proposed deduplicated cancelled accepted completed paused "
                                "ready_for_review inspection_completed received resolved stopped recorded").split())


def _filters(params):
    rules = dict(category="all|" + "|".join(CATEGORIES), days="0|1|7|30", problems="0|1",
                 status="|".join(PROBLEMS),
                 task_id="[a-f0-9]{32}", trace_id="[a-f0-9]{32}", event_id="[a-f0-9]{32}",
                 project_id="[a-zA-Z0-9_-]{1,128}", cursor=r"[0-9a-f]{32}\.[0-9]{1,9}\.[0-9a-f]{64}",
                 limit="[1-9]|[1-4][0-9]|50")
    if any(k not in rules or len(v) != 1 or not re.fullmatch(rules[k], v[0]) for k, v in params.items()):
        raise UserError("请检查日志筛选条件。任务 ID 应为完整的 32 位编号。")
    return {k: v[0] for k, v in params.items()}


def _scope(viewer, filters):
    channel = "e.source=?"
    if viewer.channel == "manual":
        channel += " OR e.source='web_inbox' OR substr(e.source,1,10)='web_inbox.'"
    where = [
        "e.repository=?",
        "((e.source='service_monitor' AND e.owner_id IS NULL AND e.project_id IS NULL) OR "
        f"(e.owner_id=? AND (e.principal_id IS NULL OR e.principal_id=?) AND ({channel}) "
        "AND (e.project_id IS NULL OR EXISTS (SELECT 1 FROM projects p JOIN project_access pa "
        "ON p.id=pa.project_id WHERE p.id=e.project_id AND p.status='active' AND p.repository=e.repository "
        "AND pa.source=? AND pa.principal=e.owner_id))))",
    ]
    args = [viewer.repository, viewer.actor or None, viewer.actor, "journal:" + viewer.channel, viewer.channel]
    category = filters.get("category", "all")
    where.append("(" + (CATEGORIES[category] if category != "all" else " OR ".join(CATEGORIES.values())) + ")")
    days = int(filters.get("days", 0))
    if days:
        where.append("e.recorded_at>=?")
        args.append((datetime.now(timezone.utc) - timedelta(days=days)).isoformat())
    for key in ("project_id", "trace_id"):
        if key in filters:
            where.append("e." + key + "=?")
            args.append(filters[key])
    # A model may run before a task exists. Correlate through its own authorized route.
    for key in ("task_id", "event_id"):
        if key not in filters:
            continue
        value = filters[key]
        condition = "x.task_id=?" if key == "task_id" else "x.source_key IN (?,?)"
        linked = (f"e.trace_id IN (SELECT x.trace_id FROM interaction_events x WHERE {condition} "
                  "AND x.source=? AND x.owner_id=e.owner_id AND x.repository=e.repository "
                  "AND (x.principal_id IS NULL OR x.principal_id=x.owner_id) "
                  "AND COALESCE(x.project_id,'')=COALESCE(e.project_id,''))")
        if key == "task_id":
            # Approved plans can include attempts from earlier turns. Only follow explicit accounting links.
            where.append("(e.task_id=? OR " + linked + " OR EXISTS (SELECT 1 FROM event_relations r "
                         "JOIN interaction_events x ON x.interaction_id=r.target_id WHERE r.origin_id=e.interaction_id "
                         "AND r.relation='accounted_to' AND x.task_id=? AND x.kind='router.decision' "
                         "AND x.source=e.source AND x.owner_id=e.owner_id AND x.repository=e.repository "
                         "AND COALESCE(x.project_id,'')=COALESCE(e.project_id,'')))")
            args.extend([value, value, "journal:" + viewer.channel, value])
        else:
            where.append(linked)
            args.extend(["router.decision:" + value, "router.rejected:" + value, "journal:" + viewer.channel])
    return where, args


def _rows(db, where, args, postgres, filters, limit):
    category = "CASE " + " ".join(f"WHEN {cond} THEN '{name}'" for name, cond in CATEGORIES.items()) + " END"

    def field(path):
        if postgres:
            return "CAST(v.plan_json AS json) #>> '{" + path.replace(".", ",") + "}'"
        return "CASE WHEN json_valid(v.plan_json) THEN json_extract(v.plan_json,'$." + path + "') END"
    status = f"""CASE
        WHEN m.call_id IS NOT NULL THEN COALESCE(a.status,m.status)
        WHEN t.tool_call_id IS NOT NULL THEN t.status
        WHEN e.kind='step.passed' THEN 'succeeded'
        WHEN e.kind='router.rejected' THEN 'rejected'
        WHEN e.kind='router.decision' THEN CASE
            WHEN {field('requirements.status')}='invalid' THEN 'blocked'
            WHEN COALESCE({field('route.fallback_reason')},'')<>'' THEN 'fallback'
            ELSE 'recorded' END
        WHEN substr(e.kind,1,11)='alert.open.' THEN 'open'
        WHEN substr(e.kind,1,15)='alert.resolved.' THEN 'resolved'
        WHEN substr(e.kind,1,16)='service.started.' THEN 'started'
        WHEN substr(e.kind,1,16)='service.stopped.' THEN 'stopped'
        ELSE substr(e.kind,instr(e.kind,'.')+1) END"""
    if postgres:
        status = status.replace("instr(e.kind,'.')", "strpos(e.kind,'.')")
    if filters.get("status"):
        where.append(status + "=?")
        args.append(filters["status"])
    elif filters.get("problems") == "1":
        where.append(status + " IN (" + ",".join("?" for _ in PROBLEMS) + ")")
        args.extend(PROBLEMS)
    # Logical records group all the journal's input/output fragments, one row per transport attempt.
    return db.execute(f"""
        SELECT e.interaction_id,e.recorded_at,e.trace_id,e.task_id,e.receipt_id,e.project_id,e.kind,
               {category} AS category,{status} AS status,v.decision,v.plan_json,
               m.legacy_role,m.call_id,m.output_ref AS call_ref,a.attempt_id,a.attempt_no,a.model_version,
               a.elapsed_ms,a.output_ref AS attempt_ref,u.input_tokens,u.output_tokens,
               t.tool_call_id,t.tool_name,t.result_ref,t.step_id
        FROM interaction_events e
        LEFT JOIN model_calls m ON e.kind='model.started' AND m.interaction_id=e.interaction_id
        LEFT JOIN model_call_attempts a ON a.call_id=m.call_id
        LEFT JOIN model_usage u ON u.attempt_id=a.attempt_id
        LEFT JOIN tool_calls t ON e.kind='tool.proposed' AND t.interaction_id=e.interaction_id
        LEFT JOIN evaluations v ON e.kind IN ('router.decision','router.rejected') AND v.id=(
            SELECT r.id FROM evaluations r WHERE r.trigger_id=substr(e.source_key,length(e.kind)+2)
            ORDER BY r.created_at DESC,r.id DESC LIMIT 1)
        WHERE {" AND ".join(where)}
        ORDER BY e.recorded_at DESC,e.interaction_id DESC,COALESCE(a.attempt_no,0) DESC LIMIT ?
    """, (*args, limit + 1)).fetchall()


def _failure_details(db, rows):
    # Restrict reads to the matching outcome of a failed call. Never serialize these bodies.
    details = {}
    executions = [r["interaction_id"] for r in rows if r["kind"] in ("execution.blocked", "execution.failed")]
    if executions:
        # Execution events carry their own outcome. Only read IDs from the authorized page.
        for rec in db.execute("""
            SELECT c.interaction_id,c.digest,b.body FROM interaction_contents c JOIN interaction_bodies b
            ON b.content_ref=c.content_ref AND b.version=c.version
            WHERE c.visibility='restricted' AND c.retention_class='interaction' AND c.expires_at>?
            AND c.size_bytes<=65536 AND c.version=(SELECT MAX(version) FROM interaction_contents WHERE content_ref=c.content_ref)
            AND c.interaction_id IN (""" + ",".join("?" for _ in executions) + ")", (now(), *executions)).fetchall():
            if hashlib.sha256(rec["body"].encode()).hexdigest() == rec["digest"]:
                result = diagnostics.parsed(rec["body"]).get("result")
                if isinstance(result, dict):
                    details[rec["interaction_id"]] = result
    refs = {}
    for row in rows:
        if row["status"] not in PROBLEMS:
            continue
        for kind, key, ref in (("attempt", "attempt_id", "attempt_ref"), ("model", "call_id", "call_ref"),
                               ("tool", "tool_call_id", "result_ref")):
            if row[key]:
                if row[ref]:
                    refs[row[ref]] = (row["interaction_id"], kind + "." + row["status"] + ":" + row[key])
                break
    if not refs:
        return details
    found = {}
    for record in db.execute("""
        SELECT c.content_ref,c.digest,b.body,x.source_key,e.interaction_id
        FROM interaction_contents c JOIN interaction_bodies b ON b.content_ref=c.content_ref AND b.version=c.version
        JOIN interaction_events x ON x.interaction_id=c.interaction_id
        JOIN event_relations r ON r.origin_id=x.interaction_id AND r.relation='result'
        JOIN interaction_events parent ON parent.interaction_id=r.target_id
        JOIN interaction_events e ON e.interaction_id=COALESCE(
            (SELECT target_id FROM event_relations WHERE origin_id=parent.interaction_id AND relation='attempt'
             LIMIT 1),parent.interaction_id)
        WHERE c.visibility='restricted' AND c.retention_class='interaction' AND c.expires_at>?
        AND c.size_bytes<=16384 AND c.version=(SELECT MAX(version) FROM interaction_contents WHERE content_ref=c.content_ref)
        AND x.source=e.source AND x.trace_id=e.trace_id AND x.owner_id=e.owner_id AND x.repository=e.repository
        AND (x.principal_id IS NULL OR x.principal_id=e.owner_id) AND COALESCE(x.project_id,'')=COALESCE(e.project_id,'')
        AND c.content_ref IN (""" + ",".join("?" for _ in refs) + ")", (now(), *refs)).fetchall():
        if (refs[record["content_ref"]] == (record["interaction_id"], record["source_key"])
                and hashlib.sha256(record["body"].encode()).hexdigest() == record["digest"]):
            found[record["interaction_id"], record["source_key"]] = diagnostics.parsed(record["body"])
    details.update({ref: found[key] for ref, key in refs.items() if key in found})
    return details


def _tool_summaries(db, rows):
    # One bounded preview per successful model response. Keep retries and
    # independently dispatched checks out of the model's action list.
    calls = {r["call_id"] for r in rows if r["call_id"] and r["status"] == "succeeded"}
    summaries = {}
    if not calls:
        return summaries
    for row in db.execute("""
        SELECT * FROM (
            SELECT t.call_id,t.tool_name,t.status,
                   ROW_NUMBER() OVER (PARTITION BY t.call_id ORDER BY e.recorded_at,e.interaction_id) AS position,
                   COUNT(*) OVER (PARTITION BY t.call_id) AS total
            FROM model_calls m JOIN interaction_events root ON root.interaction_id=m.interaction_id
            JOIN interaction_events e ON e.trace_id=root.trace_id AND e.kind='tool.proposed'
                AND e.source=root.source AND e.owner_id=root.owner_id AND e.repository=root.repository
                AND (e.principal_id IS NULL OR e.principal_id=e.owner_id)
                AND COALESCE(e.project_id,'')=COALESCE(root.project_id,'')
                AND COALESCE(e.task_id,'')=COALESCE(root.task_id,'')
                AND COALESCE(e.receipt_id,'')=COALESCE(root.receipt_id,'')
            JOIN tool_calls t ON t.interaction_id=e.interaction_id AND t.call_id=m.call_id
            WHERE m.call_id IN (""" + ",".join("?" for _ in calls) + """)
        ) actions WHERE position<=6 ORDER BY call_id,position""", list(calls)):
        entry = summaries.setdefault(row["call_id"], {"actions": [], "action_count": row["total"]})
        entry["actions"].append({"tool": row["tool_name"] if row["tool_name"] in diagnostics.TOOLS else "unknown",
                                 "status": row["status"] if row["status"] in STATUSES else "recorded"})
    return summaries


def _item(row, details):
    group, status, kind = row["category"], row["status"], row["kind"]
    item = dict(at=row["recorded_at"], category=group, status=status if status in STATUSES else "recorded",
                problem=status in PROBLEMS, project_id=row["project_id"])
    for key in ("task_id", "trace_id"):
        if group != "alert" and not kind.startswith("service.") and re.fullmatch("[0-9a-f]{32}", row[key] or ""):
            item[key] = row[key]
    if group in ("model", "tool"):
        if "task_id" not in item and re.fullmatch("[0-9a-f]{32}", row["receipt_id"] or ""):
            item["receipt_id"] = row["receipt_id"]
        if "task_id" in item or "receipt_id" in item:
            item["focus_id"] = row["interaction_id"]
        if is_step_id(row["step_id"]):
            item["step_id"] = row["step_id"]
    if group == "route":
        diagnostics.route(item, row)
    elif group == "model":
        diagnostics.model(item, row, details.get(row["attempt_ref"] or row["call_ref"], {}))
    elif group == "tool":
        diagnostics.tool(item, row["tool_name"], details.get(row["result_ref"], {}))
    elif group == "alert":
        item.update(diagnostics.alert(kind.split(".")[2], status == "resolved"))
    elif kind.startswith("service."):
        item.update(title="服务监控" + ("已启动" if status == "started" else "已关闭"))
    else:
        diagnostics.task(item, kind, details.get(row["interaction_id"], {}))
    if group == "alert" or kind.startswith("service."):
        role = kind.split(".")[-1]
        item["role"] = {"all": "主服务", "worker": "Worker", "web": "控制台", "api": "接口服务"}.get(role, "后台服务")
    return item


def _page(db, viewer, filters, sign, postgres):
    where, args = _scope(viewer, filters)
    limit = int(filters.get("limit", 25))
    scope = ["logs", viewer.actor, viewer.repository, viewer.channel, sorted((k, v) for k, v in filters.items() if k != "cursor")]
    if "cursor" in filters:
        key, attempt, tag = filters["cursor"].split(".")
        if not hmac.compare_digest(sign([scope, key, attempt]), tag):
            raise UserError("筛选条件已变化，请重新查询。")
        anchor = db.execute("SELECT recorded_at FROM interaction_events WHERE interaction_id=?", (key,)).fetchone()
        if not anchor:
            raise UserError("日志页已失效，请刷新。")
        where.append("(e.recorded_at,e.interaction_id,COALESCE(a.attempt_no,0)) < (?,?,?)")
        args.extend((anchor["recorded_at"], key, int(attempt)))
    rows = _rows(db, where, args, postgres, filters, limit)
    cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        key, attempt = rows[-1]["interaction_id"], str(rows[-1]["attempt_no"] or 0)
        cursor = ".".join((key, attempt, sign([scope, key, attempt])))
    details = _failure_details(db, rows)
    projects = db.execute("SELECT p.id,p.display_name FROM projects p JOIN project_access a ON a.project_id=p.id "
                          "WHERE p.repository=? AND p.status='active' AND a.source=? AND a.principal=? "
                          "ORDER BY p.display_name,p.id", (viewer.repository, viewer.channel, viewer.actor or None))
    worker = worker_metadata(db, rows)
    summaries = _tool_summaries(db, rows)
    items = []
    for row in rows:
        item = _item(row, details)
        item.update(worker.get(row["interaction_id"], {}))
        if row["status"] == "succeeded":
            item.update(summaries.get(row["call_id"], {}))
        items.append(item)
    return dict(items=items, next_cursor=cursor,
                projects=[dict(id=p["id"], name=label(p["display_name"])) for p in projects.fetchall()])


def read(app, params, *, sign):
    viewer = Viewer.from_config(app.engine.config)
    filters = _filters(params)
    snapshot = app.monitor.alerts()
    active = [dict(diagnostics.alert(a["code"]), at=a["at"], critical=a["severity"] == "critical")
              for a in snapshot["active"]]
    try:
        with app.store.tx() as db:
            result = _page(db, viewer, filters, sign, app.store.backend == "postgresql")
            digest = hashlib.sha256(json.dumps(filters, sort_keys=True).encode()).hexdigest()
            db.execute("INSERT INTO interaction_access_audit VALUES(?,?,?,?,?,?,?,?,?)",
                       (uuid.uuid4().hex, now(), viewer.actor, viewer.channel, "logs", "dashboard", digest,
                        "ok", len(result["items"])))
    except DatabaseUnavailable:
        result = dict(items=[], projects=[], next_cursor=None, unavailable=True)
    return dict(result, active=active, fresh=snapshot["fresh"], identity_bound=bool(viewer.actor))
