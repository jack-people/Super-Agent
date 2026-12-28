"""Restrained Proactive Reporting ("克制的主动汇报"): filter noise and format structured deliverables.

Design principle ("把注意力留给决策"):
- Routine background transitions (`ticket.created`, `ticket.reopened`, `assignment.started`,
  `thread.event`, bounded Watchdog `RECOVER`, human-initiated `cancelled`) are SUPPRESSED.
- Humans are notified ONLY when:
  1. Work is ready for acceptance (`ready_for_review`)
  2. Execution is blocked or needs clarification (`blocked`, `clarify`)
  3. Execution failed terminally (`failed`)
  4. An explicitly addressed ordinary question has a final answer (`answered`)
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any

from .context_builder import redact_sensitive_text
from .progress import blocker


@dataclass(frozen=True)
class ReportingDecision:
    should_notify: bool
    milestone: str
    severity: str
    dedupe_scope: str
    ticket_id: str | None
    thread_id: str | None
    reason: str


class RestrainedReportingPolicy:
    """Determines whether an internal Outbox event warrants disturbing a human."""

    SILENT_TOPICS = frozenset({
        "ticket.created",
        "ticket.reopened",
        "assignment.started",
        "thread.event",
    })

    def evaluate(self, outbox_event: dict[str, Any], payload: dict[str, Any]) -> ReportingDecision:
        topic = outbox_event.get("topic") or "unknown"
        outbox_id = outbox_event.get("id") or "unknown"
        ticket_id = payload.get("ticket_id") or (outbox_event.get("aggregate_id") if topic.startswith("ticket.") else None)
        thread_id = payload.get("thread_id") or (outbox_event.get("aggregate_id") if topic.startswith("thread.") else None)

        if topic in self.SILENT_TOPICS:
            return ReportingDecision(
                should_notify=False,
                milestone=f"suppressed:{topic}",
                severity="silent",
                dedupe_scope=f"silent:{topic}:{outbox_id}",
                ticket_id=ticket_id,
                thread_id=thread_id,
                reason="routine background lifecycle event suppressed to protect human attention",
            )

        if topic == "thread.clarification_needed":
            return ReportingDecision(
                should_notify=True,
                milestone="clarify",
                severity="warning",
                dedupe_scope=f"thread:{thread_id}:clarify:{outbox_id}",
                ticket_id=None,
                thread_id=thread_id,
                reason="router requires human clarification before starting execution",
            )

        if topic in ("thread.answered", "report.reply_hint"):
            return ReportingDecision(
                should_notify=True, milestone="answered", severity="info",
                dedupe_scope=f"thread:{thread_id}:answered:{outbox_id}",
                ticket_id=None, thread_id=thread_id,
                reason="router answered an explicitly addressed ordinary question",
            )

        if topic == "watchdog.action":
            action = str(payload.get("action") or "")
            task_status = str(payload.get("task_status") or "")
            assignment_id = str(payload.get("assignment_id") or outbox_id)
            if action in ("RECOVER", "RECOVER_BACKOFF", "NUDGE"):
                return ReportingDecision(
                    should_notify=False,
                    milestone=f"suppressed:watchdog.{action.lower()}",
                    severity="silent",
                    dedupe_scope=f"silent:watchdog.{action.lower()}:{assignment_id}",
                    ticket_id=ticket_id,
                    thread_id=thread_id,
                    reason="automatic watchdog recovery or gentle in-flight nudge handled without disturbing human",
                )
            milestone = "blocked" if task_status == "blocked" or action.startswith("ESCALATE") else "failed"
            if task_status == "cancelled":
                return ReportingDecision(
                    should_notify=False,
                    milestone="suppressed:watchdog.cancelled",
                    severity="silent",
                    dedupe_scope=f"silent:watchdog.cancelled:{assignment_id}",
                    ticket_id=ticket_id,
                    thread_id=thread_id,
                    reason="cancelled task escalation suppressed",
                )
            attempt_tag = payload.get("attempt") or assignment_id
            # Phase 4 item 4: dedupe identical anomalies within one attempt, but
            # allow re-notification after recovery (a new attempt) or a different anomaly.
            dedupe_token = str(payload.get("dedupe_token") or "").strip()
            scope = f"ticket:{ticket_id}:{milestone}:attempt-{attempt_tag}"
            if dedupe_token:
                scope = f"{scope}:{dedupe_token}"
            return ReportingDecision(
                should_notify=True,
                milestone=milestone,
                severity="warning" if milestone == "blocked" else "critical",
                dedupe_scope=scope,
                ticket_id=ticket_id,
                thread_id=thread_id,
                reason=f"watchdog escalated ({action}) requiring human intervention",
            )

        if topic == "ticket.status_changed":
            status = str(payload.get("status") or "")
            attempt = payload.get("attempt", 0)
            if status == "paused":
                return ReportingDecision(
                    should_notify=True, milestone="paused", severity="info",
                    dedupe_scope=f"ticket:{ticket_id}:paused:{outbox_id}", ticket_id=ticket_id,
                    thread_id=thread_id, reason="已到达安全暂停点。",
                )
            if status == "ready_for_review":
                return ReportingDecision(
                    should_notify=True,
                    milestone="ready_for_review",
                    severity="info",
                    dedupe_scope=f"ticket:{ticket_id}:ready_for_review:attempt-{attempt}",
                    ticket_id=ticket_id,
                    thread_id=thread_id,
                    reason="deliverable is ready for human acceptance review",
                )
            if status == "inspection_completed":
                return ReportingDecision(
                    should_notify=True, milestone="inspection_completed", severity="info",
                    dedupe_scope=f"ticket:{ticket_id}:inspection_completed:attempt-{attempt}",
                    ticket_id=ticket_id, thread_id=thread_id, reason="read-only inspection completed",
                )
            if status == "blocked":
                return ReportingDecision(
                    should_notify=True,
                    milestone="blocked",
                    severity="warning",
                    dedupe_scope=f"ticket:{ticket_id}:blocked:attempt-{attempt}",
                    ticket_id=ticket_id,
                    thread_id=thread_id,
                    reason="execution is blocked on policy boundary or runtime stall",
                )
            if status == "failed":
                return ReportingDecision(
                    should_notify=True,
                    milestone="failed",
                    severity="critical",
                    dedupe_scope=f"ticket:{ticket_id}:failed:attempt-{attempt}",
                    ticket_id=ticket_id,
                    thread_id=thread_id,
                    reason="execution attempt failed and requires operator review or retry",
                )
            return ReportingDecision(
                should_notify=False,
                milestone=f"suppressed:status.{status}",
                severity="silent",
                dedupe_scope=f"silent:status.{status}:{outbox_id}",
                ticket_id=ticket_id,
                thread_id=thread_id,
                reason=f"status {status!r} does not require proactive external alert",
            )

        return ReportingDecision(
            should_notify=False,
            milestone=f"suppressed:{topic}",
            severity="silent",
            dedupe_scope=f"silent:{topic}:{outbox_id}",
            ticket_id=ticket_id,
            thread_id=thread_id,
            reason="unclassified internal topic suppressed by default",
        )


class ReportFormatter:
    """Formats structured payloads and channel-ready Markdown/Card templates."""

    _BADGES = {
        "answered": "[答复]",
        "paused": "[已暂停]",
        "ready_for_review": "[待人工验收]",
        "inspection_completed": "[检查完成]",
        "blocked": "[需人工介入/已阻断]",
        "clarify": "[需补充澄清]",
        "failed": "[执行失败]",
    }

    @classmethod
    def format_notification(
        cls,
        decision: ReportingDecision,
        outbox_event: dict[str, Any],
        payload: dict[str, Any],
    ) -> tuple[dict[str, Any], str]:
        badge = cls._BADGES.get(decision.milestone, "[系统记录]")
        title = redact_sensitive_text(payload.get("title") or payload.get("question") or outbox_event.get("topic") or "Super-agent update", max_chars=160)
        repo = str(payload.get("repository") or "")
        thread_key = str(payload.get("thread_key") or "")
        summary = redact_sensitive_text(
            payload.get("final_answer") if decision.milestone == "answered" else
            (payload.get("summary") or payload.get("question") or payload.get("error") or decision.reason),
            max_chars=16000 if decision.milestone == "clarify" else 2000 if decision.milestone == "answered" else 1000,
        )
        error_text = redact_sensitive_text(payload.get("error") or "", max_chars=600)
        branch = str(payload.get("branch") or "")
        changed_files = [str(f) for f in (payload.get("changed_files") or [])[:30]]

        if decision.milestone == "ready_for_review":
            action_required = "请检查独立 Worktree 中的代码差异与执行报告，确认后合并或回复评审修改意见。"
        elif decision.milestone == "inspection_completed":
            action_required = "检查结论和证据保存在执行报告中。"
        elif decision.milestone == "clarify":
            action_required = "请在同一会话（Thread）回复上述澄清问题以启动执行。"
        elif decision.milestone == "blocked":
            if payload.get("block_reason") == "no_file_changes":
                badge = "[未产生代码变更]"
                action_required = "请查看执行日志，并在原话题回复。继续已有实现时请给出仓库内的源码路径；从头开发时请明确目标目录和验收要求。"
            else:
                action_required = "任务已暂停，请查看执行日志中的具体原因。"
        elif decision.milestone == "failed":
            action_required = "请检查错误日志，修复环境或确认预算后决定是否重试。"
        else:
            action_required = ""

        md_lines = [
            f"### {badge} {title}",
            f"- **里程碑**：`{decision.milestone}`（严重度：`{decision.severity}`）",
        ]
        if repo:
            md_lines.append(f"- **仓库**：`{repo}`")
        if decision.ticket_id:
            md_lines.append(f"- **Ticket ID**：`{decision.ticket_id}`（第 `{payload.get('attempt', 1)}` 次尝试）")
        if thread_key:
            md_lines.append(f"- **Thread**：`{thread_key}`")
        if branch:
            md_lines.append(f"- **隔离分支**：`{branch}`")
        if changed_files:
            preview = ", ".join(f"`{f}`" for f in changed_files[:10])
            md_lines.append(f"- **变更文件（{len(changed_files)}）**：{preview}")
        if summary:
            md_lines.append(f"- **摘要**：{summary}")
        if error_text and error_text != summary:
            md_lines.append(f"- **错误详情**：`{error_text}`")
        # Phase 4 item 4: transparent escalation diagnosis (redacted upstream).
        actions_taken = redact_sensitive_text(str(payload.get("actions_taken") or ""), max_chars=240)
        next_step = redact_sensitive_text(str(payload.get("next_step") or ""), max_chars=240)
        public_reason = redact_sensitive_text(str(payload.get("reason") or ""), max_chars=240)
        if public_reason:
            md_lines.append(f"- **诊断原因**：{public_reason}")
        if actions_taken:
            md_lines.append(f"- **已采取动作**：{actions_taken}")
        if next_step:
            md_lines.append(f"- **下一步**：{next_step}")
        if action_required:
            md_lines.append(f"\n> **下一步建议**：{action_required}")

        rendered_markdown = "\n".join(md_lines)
        if decision.milestone == "answered":
            rendered_markdown = summary

        feishu_header_color = {
            "info": "green",
            "warning": "orange",
            "critical": "red",
        }.get(decision.severity, "grey")

        # Keep operational identifiers, raw errors and local paths out of IM cards.
        compact = summary
        if decision.milestone == "answered" and payload.get("progress_query"):
            compact = summary.split("\n任务 ID：", 1)[0] if summary.startswith("「") else summary
        elif decision.milestone == "paused":
            compact = "已保存当前进度。发送「恢复任务」继续，或在网页查看本轮记录。"
        elif decision.milestone in ("failed", "blocked"):
            compact = blocker(payload.get("error"), payload.get("block_reason"))
            # Phase 4 item 4: a concise, low-distruption IM card with cause,
            # action already taken and next step — never raw errors or internals.
            if payload.get("actions_taken") or payload.get("next_step"):
                detail_lines = []
                if payload.get("actions_taken"):
                    detail_lines.append(f"已处理：{actions_taken}")
                if payload.get("next_step"):
                    detail_lines.append(f"下一步：{next_step}")
                compact = "\n".join([compact] + detail_lines)
        elif decision.milestone == "ready_for_review":
            if payload.get("mode") == "simulation":
                compact = "模拟流程已结束，没有执行真实开发或测试。"
            elif changed_files:
                compact = f"本轮有 {len(payload['changed_files'])} 项文件变更。请在网页核对执行报告和代码差异。"
            else:
                compact = "本轮已结束，未记录文件变更。请在网页核对执行报告。"
        elif decision.milestone == "inspection_completed":
            compact = "只读检查已完成，请在网页查看检查报告。"
        card_title = badge if decision.milestone in ("answered", "clarify") else f"{badge} {title[:56]}"
        if decision.milestone == "clarify" and payload.get("report_label"):
            version = payload["report_label"]
            project = redact_sensitive_text(payload.get("report_project") or "", max_chars=48)
            if payload.get("report_questions"):
                card_title = f"[待补充] {project} · {version}"
                compact = (f"请 @ 应用机器人并发送「回复 {version} 你的答案」。"
                           "只有一份待答报告时，可直接按 1、2、的顺序作答。\n\n" + compact)
            else:
                card_title = f"[待确认] {project} · {version}"
                compact = compact.removesuffix(f"如需修改，请直接回复意见。通过请回复「确认需求 {version}」。")
                compact += "请在控制台的原项目中核对并确认执行。"
        feishu_card = {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": feishu_header_color,
                "title": {"tag": "plain_text", "content": card_title},
            },
            "elements": [
                {"tag": "markdown", "content": compact},
            ],
        }

        envelope = {
            "milestone": decision.milestone,
            "severity": decision.severity,
            "should_notify": decision.should_notify,
            "policy_reason": decision.reason,
            "repository": repo,
            "ticket_id": decision.ticket_id,
            "thread_id": decision.thread_id,
            "thread_key": thread_key,
            "title": title,
            "attempt": payload.get("attempt"),
            "summary": summary,
            "error": error_text,
            "branch": branch,
            "worktree": payload.get("worktree"),
            "changed_files": changed_files,
            "conversation_id": payload.get("conversation_id"),
            "artifact": payload.get("artifact"),
            "action_required": action_required,
            "github_markdown": rendered_markdown,
            "feishu_card": feishu_card,
        }
        return envelope, rendered_markdown
