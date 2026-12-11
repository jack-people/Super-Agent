"""Recognize explicit interaction intents without inferring authorization."""
import re

from .progress import progress_subject

_ID = r"[0-9a-f]{32}"
_CANCEL = re.compile(r"(?:请)?(?:取消|停止|cancel|stop)\s*(?:当前|这个|本|the current\s+)?(?:任务|task)?\s*(?:ID[:：]?\s*)?(`?" + _ID + r"`?)?", re.I)
_PAUSE = re.compile(r"(?:请)?暂停(?:当前|这个|本)?任务")
_PROGRESS_ID = re.compile(r"(?:请)?(?:查询|查看|给我)\s*(?:任务\s*)?(?:ID[:：]?\s*)?`?(" + _ID + r")`?\s*(?:状态|进度)", re.I)
_RESUME = re.compile(r"^(?:请)?(?:继续|接着|续接|恢复|resume\b|continue\b)", re.I)
_UPDATE = re.compile(r"^(?:请)?(?:补充[：:]|补充说明|另外[，,：:]|also\b|(?:follow-up|additional)\s+[^\n:：]{1,40}[:：])", re.I)
_INSPECT = re.compile(r"^(?:请)?(?:检查|排查|复现|审查|定位|inspect\b|investigate\b|diagnose\b|review\b|verify\b|check\b)", re.I)
_WORK = re.compile(r"^(?:请|帮我\s*)?(?:开发|从头|新建|新增|实现|添加|修改|修复|更新|重构|删除|写一|调整|add\b|build\b|create\b|develop\b|execute\b|fix\b|implement\b|update\b|change\b|write\b|apply\b|refactor\b|run\b|remove\b|persist\b)", re.I)
_MIXED = re.compile(r"^先(.+?)[，,。；;]\s*(?:然后|再)\s*(.+)$", re.S)


def followup_action(text):
    match = _MIXED.fullmatch(text.strip())
    return match[2] if match else ""


def local_intent(event):
    text = event["text"].strip().rstrip("。！!？?")
    text = re.sub(r"^@super-agent\s+", "", text, flags=re.I)
    if _UPDATE.match(text):
        return "update", None
    if not event["addressed"]:
        return None, None
    if event["source"] in ("manual", "feishu"):
        mixed = _MIXED.fullmatch(text)
        if mixed and progress_subject(mixed[1]) is not None:
            return "mixed", progress_subject(mixed[1])
        if match := _PROGRESS_ID.fullmatch(text):
            return "progress", match[1].lower()
        if match := _CANCEL.fullmatch(text):
            return "cancel", (match[1] or "").strip("`").lower()
        if _PAUSE.fullmatch(text):
            return "pause", None
        if (subject := progress_subject(text)) is not None:
            return "progress", subject
    if _RESUME.match(text):
        task_id = re.search(r"\b" + _ID + r"\b", text, re.I)
        return "resume", task_id[0].lower() if task_id else ""
    if re.match(r"^(?:请)?(?:从头(?:开始)?|重新从头|start from scratch\b)", text, re.I):
        return "fresh", None
    if event.get("read_only") or _INSPECT.match(text):
        if not event.get("read_only") and re.search(r"并(?:且)?(?:修复|修改|实现|添加)|\band (?:fix|update|modify|add)\b", text, re.I):
            return "work", None
        return "inspect", None
    if _WORK.match(text):
        return "work", None
    return None, None
