"""Recognize explicit interaction intents without inferring authorization."""
import re

from .progress import progress_subject
from .work_items import LINK, MERGE

_ID = r"[0-9a-f]{32}"
_CANCEL = re.compile(r"(?:请)?(?:取消|停止|cancel|stop)\s*(?:当前|这个|本|the current\s+)?(?:任务|task)?\s*(?:ID[:：]?\s*)?(`?" + _ID + r"`?)?", re.I)
_PAUSE = re.compile(r"(?:请)?(?:暂停(?:一下)?|pause)\s*(?:当前|这个|本)?(?:任务)?\s*(?:ID[:：]?\s*)?(" + _ID + r")?", re.I)
_RELEASE = re.compile(r"(?:请)?(?:恢复|继续)(?:当前|这个|本)?任务\s*(?:ID[:：]?\s*)?(" + _ID + r")?", re.I)
_PROGRESS_ID = re.compile(r"(?:请)?(?:查询|查看|给我)\s*(?:任务\s*)?(?:ID[:：]?\s*)?`?(" + _ID + r")`?\s*(?:状态|进度)", re.I)
_RESUME = re.compile(r"^(?:请)?(?:继续|接着|续接|恢复|resume\b|continue\b)", re.I)
_UPDATE = re.compile(r"^(?:请)?(?:补充[：:]|补充说明|(?:调整|修改|补充)要求[：:]|另外[，,：:]|also\b|(?:follow-up|additional)\s+[^\n:：]{1,40}[:：])", re.I)
_INSPECT = re.compile(r"^(?:请)?(?:检查|排查|复现|审查|定位|inspect\b|investigate\b|diagnose\b|review\b|verify\b|check\b)", re.I)
_WORK = re.compile(r"^(?:请|帮我\s*)?(?:开发|从头|新建|新增|实现|添加|修改|修复|更新|重构|删除|写一|调整|add\b|build\b|create\b|develop\b|execute\b|fix\b|implement\b|update\b|change\b|write\b|apply\b|refactor\b|run\b|remove\b|persist\b)", re.I)
_MIXED = re.compile(r"^先?(.+?)[，,。；;？?]\s*(?:然后|再|如果|若)\s*(.+)$", re.S)


def followup_action(text):
    match = _MIXED.fullmatch(text.strip())
    return match[2] if match else ""


def extract_resume_extra(text, task_id):
    """Return any trailing instruction after an explicit task ID in a resume message."""
    if not text or not task_id:
        return ""
    match = re.search(re.escape(task_id) + r"\b", text, re.I)
    if not match:
        return ""
    tail = text[match.end():].strip()
    return re.sub(r"^[，,。；;：:\s]+", "", tail).strip()


def local_intent(event):
    # Chat clients may preserve a single outer Markdown emphasis pair on a request.
    bold = re.fullmatch(r"\*\*([^*\n]+)\*\*", event["text"].strip())
    if bold and _WORK.match(bold[1].strip()):
        event = dict(event, text=bold[1].strip())
    text = event["text"].strip().rstrip("。！!？?")
    text = re.sub(r"^@super-agent\s+", "", text, flags=re.I)
    if not event["addressed"]:
        return ("update", None) if _UPDATE.match(text) else (None, None)
    if LINK.fullmatch(event["text"].strip()) or MERGE.fullmatch(event["text"].strip()):
        return "manage", None
    if event["source"] in ("manual", "feishu", "github") and event["kind"] != "ci":
        mixed = _MIXED.fullmatch(text)
        if mixed and progress_subject(mixed[1]) is not None:
            return "mixed", progress_subject(mixed[1])
        if match := _PROGRESS_ID.fullmatch(text):
            return "progress", match[1].lower()
        if match := _CANCEL.fullmatch(text):
            return "cancel", (match[1] or "").strip("`").lower()
        if match := _PAUSE.fullmatch(text):
            return "pause", (match[1] or "").lower()
        if match := _RELEASE.fullmatch(text):
            return ("release" if "恢复" in text else "resume"), (match[1] or "").lower()
        if (subject := progress_subject(text)) is not None:
            return "progress", subject
    if re.search(r"怎么实现|如何实现|怎么做|为什么|只(?:给|要)方案|先别改|不要改代码|不要修改", text):
        if not _INSPECT.match(text):
            return "question", None
    if re.search(r"[?？]$|吗$|如何|怎么样", event["text"]) and not _INSPECT.match(text):
        return "question", None
    if _UPDATE.match(text):
        return "update", None
    if match := re.fullmatch(r"(?:那就|请)?(?:按原需求)?重新开始(?:开发)?(?:\s+(" + _ID + r"))?(?:[，,].+)?", text, re.I):
        return "restart", match[1] or ""
    if _RESUME.match(text):
        task_id = re.search(r"\b" + _ID + r"\b", text, re.I)
        if task_id:
            return "resume", task_id[0].lower()
        name = re.sub(r"^(?:[，, ]|上次的?|之前的?|那个|未完成的?|开发|完成|实现|这个|当前|任务|项目)+", "", _RESUME.sub("", text))
        return "resume", name.strip()
    if re.match(r"^(?:请)?(?:从头(?:开始)?|重新从头|start from scratch\b)", text, re.I):
        return "fresh", None
    if event.get("read_only") or _INSPECT.match(text):
        if not event.get("read_only") and re.search(r"并(?:且)?(?:修复|修改|实现|添加)|\band (?:fix|update|modify|add)\b", text, re.I):
            return "work", None
        return "inspect", None
    if _WORK.match(text):
        return "work", None
    return None, None
