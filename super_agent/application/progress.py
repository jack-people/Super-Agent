"""Answer explicit progress requests from task records, without dispatching work."""
import json
import re

_LABEL = r"(?:开发进度|任务进度|任务状态|进度|进展)"
_SUBJECT = r"(?P<subject>[^，,。！？?!；;\n]{0,80}?)"
_REQUEST = re.compile(r"(?:请)?(?:给我|告诉我|汇报|查询|查看|看一下|同步一下)(?:一下)?(?:当前|目前)?" + _SUBJECT + r"的?" + _LABEL)
_QUESTION = re.compile(r"(?:当前|目前)?" + _SUBJECT + r"的?" + _LABEL + r"(?:怎么样了?|如何|到哪(?:一步|里)?了?|是什么)")
_MILESTONE = re.compile(_SUBJECT + r"(?:开发到哪(?:一步|里)?了?|做到哪(?:一步|里)?了?|上次交付了什么|有结果了吗)")
_STATUS_PHRASE = re.compile(r"(?:当前|目前|最新|现在的?)?\s*" + _SUBJECT + r"的?\s*" + _LABEL)
_ACTION_PREFIX = re.compile(
    r"^(?:请\s*)?(?:帮我\s*)?(?:新增|添加|增加|开发|新建|实现|修复|修改|改进|更新|优化|重构|"
    r"补充|继续|恢复|检查|排查|复现|审查|定位|取消|暂停|停止|调整|删除|支持|完善|从头|设计|写|做|接入|展示|显示|需要)"
)
_TASK_ID = re.compile(r"[0-9a-f]{32}", re.I)


def progress_subject(text):
    text = text.strip().rstrip("。！!？?")
    if re.fullmatch(r"(?:当前|目前)?" + _LABEL, text):
        return ""
    match = _REQUEST.fullmatch(text) or _QUESTION.fullmatch(text) or _MILESTONE.fullmatch(text)
    if not match and not _ACTION_PREFIX.match(text):
        match = _STATUS_PHRASE.fullmatch(text)
    if not match or re.search(r"并(?:且|完成|实现|修复|修改|提交|开发)|然后", match["subject"]):
        return None
    return match["subject"].strip()


def progress_answer(db, event, thread, subject):
    if _TASK_ID.fullmatch(subject):
        task = db.execute(
            "SELECT id,title,status,result FROM tasks WHERE id=? AND repository=? AND actor=?",
            (subject.lower(), event["repository"], event["actor"]),
        ).fetchone()
        return _format_progress(task) if task else "没有找到你发起的对应任务。请核对任务 ID。"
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
            "SELECT t.id,t.title,t.status,t.result,tk.thread_id FROM tasks t JOIN tickets tk ON tk.id=t.id "
            "JOIN threads th ON th.id=tk.thread_id WHERE t.repository=? AND t.actor=? "
            "AND (" + " OR ".join(scope) + ") AND LOWER(t.title) LIKE ? ESCAPE '!' "
            "ORDER BY t.created_at DESC,t.id DESC",
            (event["repository"], event["actor"], *params, "%" + pattern + "%"),
        )
        matches = {}
        for task in rows:
            # Older versions sometimes turned these queries into development tickets.
            if progress_subject(task["title"]) is None:
                matches.setdefault(task["thread_id"], task)
        if thread and thread["id"] in matches:
            return _format_progress(matches[thread["id"]])
        if len(matches) == 1:
            return _format_progress(next(iter(matches.values())))
        if matches:
            choices = "；".join(f"「{t['title']}」 `{t['id']}`" for t in list(matches.values())[:5])
            return f"找到多个对应任务。请提供任务 ID：{choices}。"
    return "当前话题或同一飞书会话里没有找到你发起的对应任务。请在原任务话题查询，或给出任务名称。"


def _format_progress(task):
    statuses = {
        "queued": "排队中", "running": "执行中", "ready_for_review": "待验收",
        "blocked": "已阻断", "failed": "执行失败", "cancelled": "已取消", "accepted": "已验收",
        "inspection_completed": "检查已完成",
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
