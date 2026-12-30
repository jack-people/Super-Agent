"""Read-only, task-scoped incident detection shared by reflection and offline replay."""
from collections import deque
from datetime import datetime

INTERRUPTION = "investigate_interruption"
DUPLICATE = "investigate_duplicate_execution"
LOOP = "investigate_tool_loop"
READS = {"read_file", "list_files", "search_text"}
MAX_CALLS = 512
SCOPE = ("e.repository=? AND e.task_id=? AND e.owner_id=? AND e.principal_id=? "
         "AND COALESCE(e.project_id,'')=? AND e.source_epoch='live' AND e.source LIKE ?")


def scope(task):
    return (task["repository"], task["id"], task["actor"], task["actor"], task["project_id"] or "", "journal:%")


def _calls(db, task, now):
    # Keep non-read tools and incomplete proposals in the sequence as barriers.
    # tool.proposed includes the provider's changing call ID. tool.authorized
    # covers only the dispatched tool, arguments and effective permissions.
    rows = db.execute(
        "WITH proposals AS (SELECT e.interaction_id,e.assignment_id,e.generation,e.recorded_at,"
        "e.source,c.call_id,c.tool_name,c.step_id,c.permission_version,c.intent_ref,c.status,"
        "c.snapshot_ref,c.artifact_ref,c.result_ref FROM interaction_events e "
        "JOIN tool_calls c ON c.interaction_id=e.interaction_id "
        "JOIN assignments a ON a.id=e.assignment_id AND a.ticket_id=e.task_id "
        "WHERE e.kind='tool.proposed' AND " + SCOPE +
        " ORDER BY e.recorded_at DESC,e.interaction_id DESC LIMIT ?) "
        "SELECT p.*,x.kind,x.digest,x.content_ref FROM proposals p LEFT JOIN ("
        "SELECT l.target_id,e.kind,e.assignment_id,e.generation,e.source,b.digest,b.content_ref "
        "FROM event_relations l JOIN interaction_events e ON e.interaction_id=l.origin_id "
        "LEFT JOIN interaction_contents b ON b.interaction_id=e.interaction_id AND b.version=1 "
        "AND b.redaction_state='clean' AND b.expires_at>? "
        "WHERE " + SCOPE + " AND ((l.relation='execution' AND e.kind='tool.started') "
        "OR (l.relation='dispatch' AND e.kind='tool.authorized') "
        "OR (l.relation='result' AND e.kind IN ('tool.succeeded','tool.failed')))) x "
        "ON x.target_id=p.interaction_id AND x.assignment_id=p.assignment_id AND x.source=p.source "
        "AND (p.generation=x.generation OR (p.generation IS NULL AND x.generation IS NULL)) "
        "ORDER BY p.recorded_at,p.interaction_id", (*scope(task), MAX_CALLS + 1, now, *scope(task)))
    calls = {}
    for row in rows:
        call = calls.setdefault(row["interaction_id"], dict(row, started=False, dispatches=0, args=None, result=None))
        if row["kind"] == "tool.started":
            call["started"] = True
        elif row["kind"] == "tool.authorized":
            call["dispatches"] += 1
            call["args"] = row["digest"]
        elif row["kind"] == "tool." + row["status"] and row["content_ref"] == row["result_ref"]:
            call["result"] = row["digest"]
    return list(calls.values())


def _cycle(window):
    for width in (1, 2):
        if len(window) < width * 3:
            continue
        run = list(window)[-width * 3:]
        if any(entry[0] != run[0][0] for entry in run):
            continue
        # Multiple proposals from one model response do not show a repeated decision.
        turns = [{row[2] for row in run[i:i+width] if row[2]} for i in range(0, len(run), width)]
        if any(turns[i] & turns[j] for i, j in ((0, 1), (0, 2), (1, 2))):
            continue
        if (run[-1][3] - run[0][3]).total_seconds() > 300:
            continue
        pattern = [entry[1] for entry in run]
        if len(set(pattern)) == width and pattern == pattern[:width] * 3:
            return [entry[4] for entry in run]
    return []


def analyze(db, task, now):
    """Return bounded references and coverage. Never return arguments, results or intent keys."""
    issues = {}
    coverage = dict(tool_calls=0, truncated=0, intent_starts=0, comparable_reads=0, read_calls=0, stalled=0)

    def flag(category, reason, *refs):
        issue = issues.setdefault(category, {"reasons": [], "refs": []})
        if reason not in issue["reasons"]:
            issue["reasons"].append(reason)
        for ref in refs:
            if ref not in issue["refs"] and len(issue["refs"]) < 12:
                issue["refs"].append(ref)

    now_ms = round(datetime.fromisoformat(now).timestamp() * 1000)
    for row in db.execute("SELECT id,status,lease_until_ms FROM assignments WHERE ticket_id=? "
                          "AND status IN ('running','stale','interrupted','stalled')", (task["id"],)):
        if row["status"] == "stalled":
            coverage["stalled"] += 1
        elif row["status"] in ("stale", "interrupted"):
            flag(INTERRUPTION, row["status"], "assignment:" + row["id"])
        elif (row["id"] == task["current_assignment_id"] and task["status"] == "running"
              and row["lease_until_ms"] is not None and row["lease_until_ms"] <= now_ms):
            flag(INTERRUPTION, "lost", "lost:" + row["id"])
    for row in db.execute("SELECT e.kind,e.interaction_id FROM interaction_events e WHERE " + SCOPE +
                          " AND e.kind IN ('execution.interrupted','attempt.unresolved') "
                          "ORDER BY e.recorded_at DESC LIMIT 12", scope(task)):
        flag(INTERRUPTION, row["kind"], row["interaction_id"])

    window = deque(maxlen=6)
    previous = {}
    calls = _calls(db, task, now)
    coverage["truncated"] = int(len(calls) > MAX_CALLS)
    for call in calls[-MAX_CALLS:]:
        coverage["tool_calls"] += 1
        key, status, name = call["interaction_id"], call["status"], call["tool_name"]
        if call["started"] and status == "unknown":
            flag(INTERRUPTION, "tool.unknown", key)
        # A failed attempt may legitimately retry. An unknown receipt requires
        # reconciliation. Neither two starts nor two successes prove two effects.
        if (call["started"] and status in ("succeeded", "unknown", "started", "failed")
                and call["intent_ref"] and call["intent_ref"].strip()):
            coverage["intent_starts"] += 1
            intent = (name, call["intent_ref"])
            if intent in previous:
                prior, outcome = previous[intent]
                reason = "restart_after_success" if outcome == "succeeded" else "unconfirmed_restart"
                flag(DUPLICATE, reason, prior, key)
            if status != "failed":
                previous[intent] = (key, status)

        if name in READS:
            coverage["read_calls"] += 1
        if (name not in READS or not call["started"] or call["dispatches"] != 1
                or not call["args"] or not call["result"] or status not in ("succeeded", "failed")):
            window.clear()
            continue
        try:
            stamp = datetime.fromisoformat(call["recorded_at"])
        except ValueError:
            window.clear()
            continue
        if stamp.tzinfo is None or (window and stamp <= window[-1][3]):
            window.clear()
        if stamp.tzinfo is None:
            continue
        coverage["comparable_reads"] += 1
        context = (call["assignment_id"], call["generation"], call["step_id"], call["permission_version"],
                   call["snapshot_ref"], call["artifact_ref"])
        signature = (name, call["args"], status, call["result"])
        window.append((context, signature, call["call_id"], stamp, key))
        refs = _cycle(window)
        if refs:
            flag(LOOP, "repeated_read" if len(refs) == 3 else "alternating_reads", *refs)
    return issues, coverage
