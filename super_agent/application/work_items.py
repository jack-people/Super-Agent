"""Resolve durable work within an authorized conversation before dispatch."""
import json
import re

from .progress import progress_subject, format_progress, report

ID = r"[a-f0-9]{32}"
LINK = re.compile(rf"确认关联任务\s*({ID})(?:\s+别名\s+([^\n]{{1,60}}))?", re.I)
MERGE = re.compile(rf"确认合并任务\s*({ID})\s*到\s*({ID})", re.I)


def focus(db, thread_id, actor, work_id):
    db.execute("INSERT INTO work_focus(thread_id,actor,work_id) VALUES(?,?,?) "
               "ON CONFLICT(thread_id,actor) DO UPDATE SET work_id=excluded.work_id",
               (thread_id, actor, work_id))


def candidates(db, event, thread, subject="", *, github_login=None, linking=False, include_inspections=False, project_id=None):
    """IDs address one ticket. Names and context address the latest iteration."""
    actor = event["actor"]
    tid = thread["id"] if thread else ""
    key = event.get("thread_key", "")
    effective_project = project_id if project_id is not None else event.get("project_id")
    exact = bool(re.fullmatch(ID, subject, re.I))
    params = [actor, tid, event["repository"], actor, tid]
    scope = ["k.thread_id=?", "f.work_id IS NOT NULL"]
    if event["source"] == "feishu" and key.startswith("feishu:oc_") and key.count(":") >= 2:
        prefix = key.rpartition(":")[0] + ":"
        scope.append("substr(h.external_key,1,?)=?")
        params.extend((len(prefix), prefix))
    elif exact and event["source"] != "feishu":
        scope.append("1=1")
    access = "(t.actor=? AND (" + " OR ".join(scope) + "))"
    if github_login:
        access += " OR (e.source='github' AND t.actor=? AND " + ("1=1" if linking and exact else "f.work_id IS NOT NULL") + ")"
        params.append(github_login)
    sql = (
        "SELECT t.id,t.title,t.status,t.cancel_requested,k.thread_id,l.work_id,w.goal,"
        "f.work_id AS focused,t.actor,e.decision,t.project_id FROM tasks t JOIN tickets k ON k.id=t.id "
        "JOIN events e ON e.id=t.event_id JOIN threads h ON h.id=k.thread_id "
        "JOIN work_tickets l ON l.ticket_id=t.id JOIN work_items w ON w.id=l.work_id "
        "LEFT JOIN work_focus f ON f.work_id=l.work_id AND f.actor=? AND f.thread_id=? "
        "WHERE t.repository=? AND (" + access + ")"
    )
    if effective_project:
        sql += " AND t.project_id=?"
        params.append(effective_project)
    if exact:
        sql += " AND t.id=?"
        params.append(subject.lower())
    elif subject:
        pattern = "%" + subject.lower().replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
        sql += (" AND (LOWER(w.goal) LIKE ? ESCAPE '!' OR EXISTS "
                "(SELECT 1 FROM work_aliases a WHERE a.work_id=w.id AND a.alias=?))")
        params.extend((pattern, subject.lower()))
    items = {}
    for row in db.execute(sql + " ORDER BY t.created_at DESC,t.id DESC", tuple(params)):
        if not exact and (progress_subject(row["title"]) is not None or (not include_inspections and row["decision"] == "inspect" and row["status"] not in ("paused", "pausing"))):
            continue
        items.setdefault(row["work_id"], dict(row))
    matches = list(items.values())
    preferred = [r for r in matches if r["focused"]]
    local = [r for r in matches if r["thread_id"] == tid]
    return preferred or local or matches


def planning_targets(db, event, thread, subject=""):
    """Offer the last usable base alongside a failed, empty web follow-up."""
    rows = candidates(db, event, thread, subject, include_inspections=True)
    if (subject or not thread or event["source"] != "manual" or event["kind"] != "comment"
            or len(rows) != 1 or rows[0]["thread_id"] != thread["id"] or rows[0]["status"] != "blocked"):
        return rows
    latest = db.execute(
        "SELECT t.id,t.result FROM tasks t JOIN tickets k ON k.id=t.id "
        "WHERE k.thread_id=? AND t.repository=? AND t.actor=? "
        "ORDER BY t.created_at DESC,t.id DESC LIMIT 2",
        (thread["id"], event["repository"], event["actor"]),
    ).fetchall()
    if len(latest) != 2 or latest[0]["id"] != rows[0]["id"]:
        return rows
    try:
        failed, prior = (json.loads(row["result"] or "{}") for row in latest)
    except (TypeError, ValueError):
        return rows
    if (not isinstance(failed, dict) or failed.get("block_reason") != "no_file_changes"
            or failed.get("snapshot_id") or failed.get("changed_files")
            or not isinstance(prior, dict) or not prior.get("snapshot_id")):
        return rows
    previous = candidates(db, event, thread, latest[1]["id"])
    if (len(previous) == 1 and previous[0]["thread_id"] == thread["id"]
            and previous[0]["status"] in ("ready_for_review", "accepted") and not previous[0]["cancel_requested"]):
        return [rows[0], dict(previous[0], previous_artifact=True)]
    return rows


def choices(matches):
    if not matches:
        return "没有找到对应任务，请说明任务名称或提供任务 ID。"
    return "找到多个对应任务，请指定任务 ID：" + "；".join(
        f"「{r['title']}」 {r['id']}" for r in matches[:5])


def progress(db, matches):
    if len(matches) != 1:
        return choices(matches)
    ticket_id = matches[0]["id"]
    return format_progress(report(db, ticket_id), ticket_id)


def manage(db, event, thread, github_login):
    text = event["text"].strip()
    link = LINK.fullmatch(text)
    if link:
        matches = candidates(db, event, thread, link[1], github_login=github_login, linking=True)
        if not matches:
            return "未找到可关联的任务。", None
        item = matches[0]
        if link[2]:
            if item["actor"] != event["actor"]:
                return "跨渠道关联只允许查看进度。", None
            db.execute("INSERT INTO work_aliases(work_id,alias) VALUES(?,?) ON CONFLICT DO NOTHING",
                       (item["work_id"], link[2].strip().lower()))
        return "已关联该任务，后续可在此话题查询进度。", item["work_id"]
    merge = MERGE.fullmatch(text)
    if not merge:
        return "请提供需要关联的任务 ID。", None
    pair = [candidates(db, event, thread, key) for key in merge.groups()]
    if not all(pair):
        return "未找到可合并的任务。", None
    if pair[0][0].get("project_id") != pair[1][0].get("project_id"):
        return "不同项目下的任务不能合并。", None
    src, dst = (rows[0]["work_id"] for rows in pair)
    if src == dst:
        return "两个工单已经属于同一任务。", dst
    if db.execute("SELECT 1 FROM work_tickets l JOIN tasks t ON t.id=l.ticket_id "
                  "WHERE l.work_id IN (?,?) AND t.status IN ('queued','running','pausing','paused')", (src, dst)).fetchone():
        return "请等待任务结束后再合并。", None
    db.execute("INSERT INTO work_aliases(work_id,alias) SELECT ?,alias FROM work_aliases "
               "WHERE work_id=? ON CONFLICT DO NOTHING", (dst, src))
    db.execute("DELETE FROM work_aliases WHERE work_id=?", (src,))
    db.execute("UPDATE work_focus SET work_id=? WHERE work_id=?", (dst, src))
    db.execute("UPDATE work_tickets SET work_id=? WHERE work_id=?", (dst, src))
    db.execute("DELETE FROM work_items WHERE id=?", (src,))
    return "已合并历史工单，原工单和执行记录已保留。", dst
