"""Answer explicit progress requests from task records, without dispatching work."""
import json
import re

from .context_builder import redact_sensitive_text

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
_FILLER = re.compile(r"^(?:另外[，, ]*|请|帮我|给我|看看|看下|检查一下|上次的?|之前的?|那个|现在|当前|目前)+")


def progress_subject(text):
    text = text.strip().rstrip("。！!？?")
    text = _FILLER.sub("", text)
    if match := re.fullmatch(_SUBJECT + r"(?:为什么失败了?|为何被阻断|卡在哪里了?|有什么阻塞|失败原因|阻断原因)", text):
        return match["subject"].removesuffix("的").strip()
    if match := re.fullmatch(_SUBJECT + r"(?:现在)?(?:能玩了吗|可以体验了吗|搞得怎么样了|有消息了吗|做完了吗|做完没有)", text):
        return match["subject"].strip()
    if re.fullmatch(r"(?:当前|目前)?" + _LABEL, text):
        return ""
    match = _REQUEST.fullmatch(text) or _QUESTION.fullmatch(text) or _MILESTONE.fullmatch(text)
    if not match and not _ACTION_PREFIX.match(text):
        match = _STATUS_PHRASE.fullmatch(text)
    if not match or re.search(r"并(?:且|完成|实现|修复|修改|提交|开发)|然后", match["subject"]):
        return None
    return match["subject"].strip()


STATES = {
    "queued": ("排队中", "等待执行，可补充需求或暂停。"),
    "running": ("执行中", "可发送「补充：…」调整需求，或发送「暂停任务」。"),
    "pausing": ("暂停中", "等待当前操作结束并保存结果。"),
    "paused": ("已暂停", "发送「恢复任务」继续。"),
    "ready_for_review": ("待验收", "请核对变更和测试记录后再验收。"),
    "blocked": ("已阻断", "请核对阻塞原因后再决定是否继续。"),
    "failed": ("执行失败", "请核对失败原因和重试次数。"),
    "cancelled": ("已取消", "如需继续，请重新授权发起任务。"),
    "accepted": ("已验收", "本次任务已结束。"),
    "inspection_completed": ("检查已完成", "请在网页查看检查报告。"),
}


def blocker(error, reason=None):
    """Only publish known failure categories. Tracebacks stay in authenticated diagnostics."""
    text = str(error or "").lower()
    if reason == "no_file_changes":
        return "本轮没有产生可验收的代码变更。"
    if "connection" in text or "network" in text:
        return "服务连接失败，请检查沙箱与依赖服务。"
    if "timeout" in text or "timed out" in text:
        return "执行超时。"
    if "mandate" in text or "authorization" in text:
        return "执行授权无效或已过期。"
    if "attempt" in text and ("max" in text or "limit" in text):
        return "已达到执行次数上限。"
    return "请在网页的执行详情中核对原因。"


def report(db, task_id):
    row = db.execute(
        "SELECT t.status,t.result,t.error,t.attempt,t.updated_at,t.cancel_requested,w.goal,w.id AS work_id,"
        "p.outcome FROM tasks t JOIN work_tickets l ON l.ticket_id=t.id "
        "JOIN work_items w ON w.id=l.work_id LEFT JOIN task_pauses p ON p.ticket_id=t.id WHERE t.id=?",
        (task_id,),
    ).fetchone()
    if not row:
        return None
    history = [dict(r) for r in db.execute(
        "SELECT t.id,t.title,t.status,t.attempt,t.updated_at FROM tasks t JOIN work_tickets l ON l.ticket_id=t.id "
        "WHERE l.work_id=? ORDER BY t.created_at DESC,t.id DESC", (row["work_id"],),
    )]
    try:
        latest = db.execute(
            "SELECT progress_at,heartbeat_at,effective_progress_at,progress_evidence "
            "FROM assignments WHERE ticket_id=? ORDER BY created_at DESC,id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
    except (Exception,):
        # Defensive: older stores created before Phase 4 columns.
        latest = db.execute(
            "SELECT progress_at,heartbeat_at FROM assignments WHERE ticket_id=? ORDER BY created_at DESC,id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
    state = row["status"]
    label, next_action = STATES.get(state, (state, "请查看执行记录。"))
    try:
        result = json.loads(row["result"] or "{}")
    except (TypeError, ValueError):
        result = {}
    result = result if isinstance(result, dict) else {}
    changed = result.get("changed_files")
    evidence = []
    if result.get("mode") == "simulation":
        evidence.append("仅模拟调度，未执行真实开发或测试。")
    if isinstance(changed, list):
        if changed:
            evidence.append(f"记录中有 {len(changed)} 项文件变更。")
        else:
            evidence.append("本轮未产生文件变更。")
            if state == "ready_for_review":
                label, next_action = "执行已结束", "请核对报告，本轮没有可确认的代码交付。"
    if result.get("snapshot_id"):
        evidence.append("已记录工作区快照。")
    if result.get("artifact"):
        evidence.append("已有执行报告。")

    # Phase 4: surface verifiable, structured evidence when available.
    evidence_obj = None
    if latest is not None:
        try:
            raw_evidence = latest["progress_evidence"] if "progress_evidence" in latest.keys() else None
            if raw_evidence:
                parsed_evidence = json.loads(raw_evidence)
                if isinstance(parsed_evidence, dict):
                    evidence_obj = parsed_evidence
        except (ValueError, TypeError, KeyError):
            evidence_obj = None
    if evidence_obj:
        _EVIDENCE_LABEL = {
            "code_changes": "可核验的代码变更",
            "test_results": "测试结果变化",
            "snapshot": "可恢复的工作区快照",
            "conclusion": "只读检查结论",
            "none": "无可核验进展证据",
        }
        label_evidence = _EVIDENCE_LABEL.get(evidence_obj.get("evidence_type"), "进展证据")
        if evidence_obj.get("effective"):
            evidence.append(f"有效进展证据：{label_evidence}。")
        else:
            evidence.append(f"未记录有效进展证据（{label_evidence}）。")
        if evidence_obj.get("current_step"):
            evidence.append(f"最近步骤：{evidence_obj['current_step']}。")
        repeat_count = int(evidence_obj.get("repeat_count") or 0)
        if repeat_count > 0:
            evidence.append(f"相同结果已连续出现 {repeat_count + 1} 次。")

    if state == "paused" and row["outcome"] not in (None, "queued"):
        next_action = "发送「恢复任务」处理已保存的结果，不会重复执行。"
        if row["outcome"] == "failed":
            next_action = "本轮执行未成功。恢复后会记录失败，可再检查是否重试。"
    if row["cancel_requested"] and state in ("running", "pausing"):
        label, next_action = "取消中", "等待执行器停止。"
    if not evidence and state in ("running", "pausing"):
        evidence.append("已领取任务，尚无可核验的交付记录。")
    last = (result.get("rechecks") or [{}])[-1]
    if state == "blocked" and result.get("block_reason") == "evaluator_review_failed":
        if last.get("status") == "running":
            label, next_action = "独立复验中", "正在检查封存快照，可在复验记录查看状态。"
        elif any(item.get("failure_kind") == "product" for item in result.get("review_summary", {}).get("failures", [])):
            next_action = "请核对产品缺陷，确认是否需要修复。复验不会修改交付文件。"
        elif result.get("snapshot_id"):
            next_action = "核对脚本和验收环境后，可在原快照上重新验收。"
    if last.get("status") == "approved":
        evidence.append(f"原快照独立复验通过 {last['passed']}/{last['total']} 项。")
    return {
        "work_id": row["work_id"], "goal": redact_sensitive_text(row["goal"], max_chars=240),
        "status": label, "attempt": row["attempt"], "history": history,
        "evidence": evidence, "next_action": next_action,
        "blocker": blocker(row["error"], result.get("block_reason")) if state in ("failed", "blocked")
        and last.get("status") != "running" else "",
        "last_progress_at": latest["progress_at"] if latest else None,
        "effective_progress_at": (latest["effective_progress_at"] if latest and "effective_progress_at" in latest.keys() else None),
        "progress_evidence": evidence_obj if evidence_obj else None,
        "heartbeat_at": latest["heartbeat_at"] if latest else None,
        "updated_at": row["updated_at"],
    }


def format_progress(info, ticket_id):
    lines = [f"「{info['goal'].splitlines()[0][:60]}」{info['status']}"]
    if len(info["history"]) > 1:
        lines.append(f"关联 {len(info['history'])} 轮执行记录。")
    lines.extend(info["evidence"])
    if info["blocker"]:
        lines.append(info["blocker"])
    lines.append(info["next_action"])
    lines.append(f"任务 ID：`{ticket_id}`。")
    return "\n".join(lines)
