"""Answer explicit progress requests from task records, without dispatching work."""
import json
import re

_LABEL = r"(?:开发进度|任务进度|任务状态|进度|进展)"
_SUBJECT = r"(?P<subject>[^，,。！？?!；;\n]{0,80}?)"
_REQUEST = re.compile(r"(?:请)?(?:给我|告诉我|汇报|查询|查看|看一下|同步一下)(?:一下)?(?:当前|目前)?" + _SUBJECT + r"的?" + _LABEL)
_QUESTION = re.compile(r"(?:当前|目前)?" + _SUBJECT + r"的?" + _LABEL + r"(?:怎么样了?|如何|到哪(?:一步|里)?了?|是什么)")


def progress_subject(text):
    text = text.strip().rstrip("。！!？?")
    if re.fullmatch(r"(?:当前|目前)?" + _LABEL, text):
        return ""
    match = _REQUEST.fullmatch(text) or _QUESTION.fullmatch(text)
    if not match or re.search(r"并(?:且|完成|实现|修复|修改|提交|开发)|然后", match["subject"]):
        return None
    return match["subject"].strip()


def progress_answer(db, event, thread, subject):
    scope, params = [], []
    if thread:
        scope.append("tk.thread_id=?")
        params.append(thread["id"])
    if subject and event["source"] == "feishu":
        chat_prefix = (event.get("thread_key") or "").rpartition(":")[0] + ":"
        if chat_prefix.startswith("feishu:oc_"):
            scope.append("substr(th.external_key,1,?)=?")
            params.extend((len(chat_prefix), chat_prefix))
    if scope:
        pattern = subject.lower().replace("!", "!!").replace("%", "!%").replace("_", "!_")
        rows = db.execute(
            "SELECT t.id,t.title,t.status,t.result FROM tasks t JOIN tickets tk ON tk.id=t.id "
            "JOIN threads th ON th.id=tk.thread_id WHERE t.repository=? AND t.actor=? "
            "AND (" + " OR ".join(scope) + ") AND LOWER(t.title) LIKE ? ESCAPE '!' "
            "ORDER BY t.created_at DESC,t.id DESC",
            (event["repository"], event["actor"], *params, "%" + pattern + "%"),
        )
        for task in rows:
            # Older versions sometimes turned these queries into development tickets.
            if progress_subject(task["title"]) is None:
                return _format_progress(task)
    return "当前话题或同一飞书会话里没有找到你发起的对应任务。请在原任务话题查询，或给出任务名称。"


def _format_progress(task):
    statuses = {
        "queued": "排队中", "running": "执行中", "ready_for_review": "待验收",
        "blocked": "已暂停", "failed": "执行失败", "cancelled": "已取消", "accepted": "已验收",
    }
    try:
        result = json.loads(task["result"] or "{}")
    except (TypeError, ValueError):
        result = {}
    changed = result.get("changed_files") if isinstance(result, dict) else None
    status = statuses.get(task["status"], task["status"])
    detail = ""
    if isinstance(changed, list):
        if changed:
            detail = f"。记录中有 {len(changed)} 项文件变更"
        else:
            detail = "。本轮未产生文件变更"
            if task["status"] == "ready_for_review":
                status = "执行已结束"
    return f"「{task['title']}」{status}{detail}。任务 ID：`{task['id']}`。"
