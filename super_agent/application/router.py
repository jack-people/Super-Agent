"""Router: deterministic event admission, Slow Path orchestration, and Thread continuity."""
from ..infrastructure import journal, service_accounts
import json
import re
import uuid
from time import perf_counter
from .route_trace import RouteTraceCollector
from ..config import Config
from ..domain.clock import now
from ..domain.errors import UserError
from ..domain.events import clarification_from_plan, validate_event
from ..domain.mandates import clamp_permissions, compute_expiry
from ..ports.repositories import Repository
from .context_builder import ThreadContextBuilder, redact_sensitive_text
from .evaluation import EvaluationPipeline, EventDecision, FastPathEvaluator
from ..infrastructure.work_items import attach
from . import directives, feishu_reports, work_items, requirements
from .. import agent_flows, model_management as models
from dataclasses import replace
from .projects import bind_thread, verify_project_binding
from .decision import decide, resolve_dispatch
from .intent import extract_resume_extra, local_intent
from .recovery import consume_recovery_choice, create_recovery_choices, resolve_recovery
from .subscription_policy import SubscriptionView, eligible_subscribers
from .ticket_manager import TicketManager
from .tool_session import ToolSession


_DECISIONS = {"rejected", "ignored", "answered", "progress", "accepted", "continued",
              "reopened", "inspect", "clarify", "cancel"}


class Router:
    def __init__(self, store: Repository, config: Config, evaluator=None, memory=None, planner=None):
        self.store, self.config = store, config
        self.evaluator = evaluator or EvaluationPipeline()
        self.memory = memory
        # Injectable planning client; None builds the isolated planner gateway from config.
        self.planner = planner
        self.traces = RouteTraceCollector()
        self.artifacts = None

    @staticmethod
    def _thread_accessible(db, thread, event) -> bool:
        if not thread or not event:
            return bool(thread)
        binding = db.execute("SELECT * FROM thread_bindings WHERE thread_id=?", (thread["id"],)).fetchone()
        if binding:
            if binding["owner"] and binding["owner"] != event["actor"] and event.get("source") == "manual":
                return False
            if event.get("project_id") and binding["project_id"] and binding["project_id"] != event["project_id"]:
                return False
            if event.get("project_id") and binding["scope_status"] == "legacy_unresolved":
                return False
            return True
        if event.get("source") == "manual":
            other = db.execute(
                "SELECT 1 FROM events e JOIN thread_events te ON te.event_id=e.id "
                "WHERE te.thread_id=? AND e.source='manual' LIMIT 1",
                (thread["id"],),
            ).fetchone()
            if other:
                rows = db.execute(
                    "SELECT e.payload FROM events e JOIN thread_events te ON te.event_id=e.id "
                    "WHERE te.thread_id=? AND e.source='manual' ORDER BY te.seq DESC LIMIT 5",
                    (thread["id"],),
                ).fetchall()
                actors = {json.loads(r["payload"]).get("actor") for r in rows}
                if actors and event["actor"] not in actors:
                    return False
        return True

    @staticmethod
    def _find_thread(db, thread_key, *, event=None):
        if not thread_key:
            return None
        thread = db.execute("SELECT * FROM threads WHERE external_key=?", (thread_key,)).fetchone()
        if not thread and thread_key.startswith("thread:"):
            thread = db.execute("SELECT * FROM threads WHERE id=?", (thread_key[len("thread:"):],)).fetchone()
        if not thread:
            return None
        row = dict(thread)
        if event is not None and not Router._thread_accessible(db, row, event):
            return None
        return row

    @staticmethod
    def _authorized_project(db, event):
        pid = event.get("project_id")
        if not pid:
            return None
        row = db.execute(
            "SELECT p.* FROM projects p JOIN project_access a ON a.project_id=p.id "
            "WHERE p.id=? AND a.principal=? AND a.source=? AND p.repository=? AND p.status='active'",
            (pid, event["actor"], event["source"], event["repository"]),
        ).fetchone()
        return dict(row) if row else False

    @staticmethod
    def _thread_revision(db, thread):
        if thread is None:
            return None
        thread_id = thread["id"]
        event_seq = db.execute(
            "SELECT MAX(seq) AS seq FROM thread_events WHERE thread_id=?", (thread_id,),
        ).fetchone()["seq"]
        ticket = db.execute(
            "SELECT t.id,t.status,t.attempt,t.cancel_requested FROM tickets tk JOIN tasks t ON t.id=tk.id "
            "WHERE tk.thread_id=? ORDER BY tk.created_at DESC,tk.id DESC LIMIT 1",
            (thread_id,),
        ).fetchone()
        return (
            thread_id, thread["status"], thread["last_branch"], thread["last_conversation_id"],
            thread["summary"], event_seq, dict(ticket) if ticket else None,
        )

    def _load_thread_bundle(self, db, thread):
        if thread is None:
            return None
        events = self.store.thread_events(db, thread["id"])
        tickets = [dict(r) for r in db.execute(
            "SELECT tk.*,t.status AS execution_status,t.title,t.text,t.repository,t.actor,t.attempt,t.result,t.error "
            "FROM tickets tk JOIN tasks t ON t.id=tk.id WHERE tk.thread_id=? ORDER BY tk.created_at,tk.id",
            (thread["id"],),
        ).fetchall()]
        return {"thread": thread, "events": events, "tickets": tickets}

    def _subscription_route(self, db, thread, event, *, all_targets=False):
        """Resolve the active subscription that may receive this event.

        Returns ``(target, candidate_count)``. The target is always a single
        subscription: a write instruction is never broadcast to several Workers.
        Candidates are first filtered by the subscription policy (event filter,
        repository scope, cross-channel identity mapping) and then by the
        Router's own rules; among several candidates the most recently created
        assignment is selected deterministically and the count is reported so
        the decision reason can make the ambiguity visible.
        """
        if thread is None:
            return [] if all_targets else (None, 0)
        rows = db.execute(
            "SELECT s.id AS subscription_id,s.last_event_seq,s.event_filter,"
            "a.id AS assignment_id,a.worker_id,a.attempt_no,a.created_at,t.id AS task_id,t.actor,"
            "t.project_id,t.binding_version "
            "FROM subscriptions s JOIN assignments a ON a.id=s.assignment_id "
            "JOIN tasks t ON t.id=a.ticket_id JOIN tickets tk ON tk.id=t.id "
            "WHERE s.thread_id=? AND tk.thread_id=s.thread_id AND s.status='active' "
            "AND (s.event_filter='*' OR s.event_filter=?) AND a.status='running' "
            "AND a.attempt_no=t.attempt AND t.status='running' AND t.cancel_requested=0 "
            "AND t.current_assignment_id=a.id AND t.repository=? ORDER BY a.created_at DESC,a.id DESC",
            (thread["id"], event["kind"], event["repository"]),
        ).fetchall()
        if not rows:
            return [] if all_targets else (None, 0)
        views = [
            SubscriptionView(
                subscription_id=row["subscription_id"], thread_id=thread["id"],
                assignment_id=row["assignment_id"], worker_id=row["worker_id"] or "",
                actor=row["actor"], repository=event["repository"], cursor_seq=int(row["last_event_seq"] or 0),
                status="active", event_filter=row["event_filter"], attempt_no=int(row["attempt_no"] or 0),
                assignment_status="running",
            )
            for row in rows
        ]
        allowed = {view.subscription_id for view in eligible_subscribers(
            views, event, identity_map=getattr(self.config, "github_identities", None) or {},
            thread_id=thread["id"],
        )}
        candidates = [dict(row) for row in rows if row["subscription_id"] in allowed]
        passing = []
        for row in candidates:
            if event.get("project_id") and event["project_id"] != row["project_id"]:
                continue
            if not verify_project_binding(db, row)[0]:
                continue
            if event.get("target_task_id") and event["target_task_id"] != row["task_id"]:
                continue
            if row["actor"] not in self.config.allowed_actors:
                continue
            if row["actor"] != event["actor"] and event["kind"] != "ci":
                continue
            if event["kind"] != "ci":
                selected = db.execute(
                    "SELECT f.work_id,l.work_id AS running FROM work_focus f JOIN work_tickets l ON l.ticket_id=? "
                    "WHERE f.thread_id=? AND f.actor=?", (row["task_id"], thread["id"], event["actor"]),
                ).fetchone()
                if selected and selected["work_id"] != selected["running"]:
                    continue
            passing.append((row["subscription_id"], row["assignment_id"], row["task_id"]))
        if all_targets:
            return passing
        if not passing:
            return None, 0
        return passing[0], len(passing)

    def _subscription_target(self, db, thread, event):
        return self._subscription_route(db, thread, event)[0]

    @staticmethod
    def _duplicate(db, event, payload):
        existing = db.execute(
            "SELECT * FROM events WHERE source=? AND external_id=?",
            (event["source"], event["external_id"]),
        ).fetchone()
        if not existing:
            return None
        if existing["payload"] != payload:
            raise UserError("external_id already exists with a different payload")
        result = {
            "duplicate": True,
            "decision": existing["decision"],
            "reason": existing["reason"],
            "task_id": existing["task_id"],
        }
        evaluation = db.execute(
                "SELECT thread_id,plan_json FROM evaluations WHERE trigger_id=? ORDER BY created_at DESC,id DESC LIMIT 1",
                (existing["id"],),
            ).fetchone()
        if evaluation:
            result["thread_id"] = evaluation["thread_id"]
            plan = json.loads(evaluation["plan_json"] or "{}")
            work_id = plan.get("work_id")
            if work_id:
                result["work_id"] = work_id
            if existing["decision"] == "clarify":
                result["clarification_prompt"] = clarification_from_plan(evaluation["plan_json"], existing["reason"])
                if (plan.get("requirements") or {}).get("status") == "invalid":
                    result["analysis_failed"] = True
            answer = plan.get("final_answer")
            if answer:
                result["final_answer"] = answer
            if isinstance(plan.get("recovery"), dict):
                result["recovery"] = plan["recovery"]
        return result

    def receipt(self, source: str, external_id: str, *, actor: str | None = None,
                project_id: str | None = None):
        """Return the persisted decision for a previously admitted event, if any."""
        with self.store.tx(write=False) as db:
            row = db.execute(
                "SELECT payload FROM events WHERE source=? AND external_id=?",
                (source, external_id),
            ).fetchone()
            if row is None:
                return None
            if actor is not None or project_id:
                try:
                    payload = json.loads(row["payload"])
                except (TypeError, ValueError):
                    return None
                if not isinstance(payload, dict) or (actor is not None and payload.get("actor") != actor):
                    return None
                if project_id and payload.get("project_id") != project_id:
                    return None
            event = {"source": source, "external_id": external_id}
            return self._duplicate(db, event, row["payload"])

    def _evaluate(self, event, thread, bundle, *, session=None, event_id=None):
        router_budget = int(getattr(self.config, "router_context_token_budget", 3200))
        snapshot = ThreadContextBuilder.build_thread_snapshot(bundle, token_budget=max(250, int(router_budget * 0.45)))
        if event["source"] == "feishu" and event["addressed"] and event.get("thread_key"):
            with self.store.tx(write=False) as db:
                items = work_items.candidates(db, event, thread)
            if items:
                snapshot = dict(snapshot or {})
                snapshot["related_work"] = [
                    {"title": redact_sensitive_text(row["goal"], max_chars=80), "status": row["status"]}
                    for row in items[:4]
                ]
        # Stage A blocks implicit project files and global memory only on the
        # unbound manual *requirements* path (`requirements.route`). Informational
        # manual messages still use the repository/actor-scoped chain recall here.
        project_memory = None
        if self.memory is not None and not service_accounts.reserved(event):
            try:
                project_memory = self.memory.recall(
                    event["repository"], event["text"], exclude_thread_id=thread["id"] if thread else None,
                    actor=event.get("actor"), project_id=event.get("project_id"),
                    route_event_id=event_id,
                )
            except Exception:
                project_memory = None
        if session is not None:
            return self.evaluator.evaluate(event, self.config, thread_context=snapshot,
                                           project_memory=project_memory, session=session)
        try:
            return self.evaluator.evaluate(event, self.config, thread_context=snapshot, project_memory=project_memory)
        except TypeError:
            try:
                return self.evaluator.evaluate(event, self.config, thread_context=snapshot)
            except TypeError:
                # Compatibility with custom 2-argument evaluators.
                return self.evaluator.evaluate(event, self.config)

    def _cancel_task(self, db, event, thread, task_id):
        scope = "t.id=?" if task_id else "tk.thread_id=?"
        key = task_id or (thread["id"] if thread else None)
        if key:
            rows = db.execute(
                "SELECT t.id FROM tasks t JOIN tickets tk ON t.id=tk.id "
                "WHERE " + scope + " AND t.actor=? AND t.repository=? "
                "AND t.status IN ('queued','running','pausing','paused') AND t.cancel_requested=0 LIMIT 2",
                (key, event["actor"], event["repository"]),
            ).fetchall()
            if len(rows) == 1 and TicketManager.request_cancel(db, self.store, rows[0]["id"]):
                return "已提交取消请求。排队任务会立即取消，执行中的任务会在停止后确认状态。"
        return "找不到唯一可取消的任务。请在原任务话题操作，或提供你发起的任务 ID。"

    def receive(self, data, *, on_admitted=None, intake=None):
        with journal.bind(journal.Scope(self.store, uuid.uuid4().hex, "internal")), \
                models.model_session(getattr(self.store, "model_settings_dir", None), self.config) as session:
            result = self._receive(data, on_admitted=on_admitted, intake=intake)
            if not result["duplicate"] and result.get("task_id"):
                session.store(result["task_id"], session.entries)
            return result

    def _receive(self, data, *, on_admitted=None, intake=None):
        started = perf_counter()
        model_calls = 0
        event = validate_event(data)
        service = service_accounts.reserved(event)
        if service and (not intake or not event["actor"].startswith(service_accounts.PREFIX)):
            raise UserError("reserved service identity or identifier")
        if "agent_flow_id" in event:
            agent_flows.available(self.config)
        if "executor_provider" in event and self.config.executor_mode != "direct_model":
            raise UserError("当前执行模式不支持按任务选择模型。")
        if "executor_provider" in event:
            models.current().choose("executor", event["executor_provider"])
        payload = json.dumps(event, ensure_ascii=False, sort_keys=True)
        scope = journal.current()
        event_id = scope.trace
        scope.actor, scope.channel, scope.repository = event["actor"], event["source"], event["repository"]
        scope.project = event.get("project_id")
        if intake:
            scope.trace = scope.receipt = intake.claim["receipt_id"]
            scope.generation = intake.claim.get("generation")
        thread_key = event.get("thread_key")
        intent, argument = local_intent(event)
        if service and intent not in (None, "work", "fresh", "question", "inspect"):
            raise UserError("only new requests are allowed")
        extra_text = extract_resume_extra(event["text"], argument) if intent == "resume" and argument else ""
        session = None
        gated = requirements.enabled(self.config)
        reference = (feishu_reports.resolve(self.store, self.config, event)
                     if gated and event["source"] == "feishu" and not intake else None)
        report_target = reference if isinstance(reference, feishu_reports.Target) else None
        report_hint = reference if isinstance(reference, str) else ""
        if reference:
            intent, argument = "work", None
        while True:
            recovery_decision = None
            revise_previous = None
            revise_event = event
            with self.store.tx(write=intake is not None) as db:
                if intake:
                    intake.check(db, event)
                duplicate = self._duplicate(db, event, payload)
                if duplicate is not None:
                    if intake:
                        intake.complete_duplicate(db, event, duplicate)
                    result = duplicate
                    break
                # The deterministic gate precedes all private Thread reads.
                fast_path = getattr(self.evaluator, "fast_path", None) or FastPathEvaluator()
                fast_decision = fast_path.evaluate(event, self.config)
                needs_context = fast_decision is None or fast_decision.decision == "defer"
                if report_target and not feishu_reports.current(db, self.config, event, report_target):
                    report_target, report_hint = None, feishu_reports.STALE
                thread_key = report_target.thread_key if report_target else event.get("thread_key")
                proj = self._authorized_project(db, event) if needs_context else None
                project_denied = proj is False
                thread = None if project_denied else (self._find_thread(db, thread_key, event=event) if needs_context else None)
                scope.thread = thread["id"] if thread else None
                scope.project = event.get("project_id")
                if scope.thread and not scope.project:
                    binding = db.execute("SELECT project_id FROM thread_bindings WHERE thread_id=?",
                                         (scope.thread,)).fetchone()
                    scope.project = binding["project_id"] if binding else None
                key_conflict = bool(
                    not project_denied and needs_context and thread is None and thread_key
                    and (
                        db.execute("SELECT 1 FROM threads WHERE external_key=?", (thread_key,)).fetchone()
                        or (thread_key.startswith("thread:") and db.execute("SELECT 1 FROM threads WHERE id=?", (thread_key[len("thread:"):],)).fetchone())
                    )
                )
                revision = self._thread_revision(db, thread)
                controls = intake.controls(db) if intake else []
                # A control can also carry a substantive amendment. Keep the
                # permission fence and route the text only to the same ticket.
                amendment = (len(controls) == 1 and controls[0]["kind"] == "readonly"
                             and (intent == "update" or directives.is_preference(event)))
                if controls:
                    intent = "update" if amendment else "control"
                elif not service and event["source"] == "manual" and intent is None and directives.is_preference(event):
                    intent = "update" if self._subscription_target(db, thread, event) else None
                direct = intent in ("progress", "cancel", "pause", "release", "mixed", "resume", "restart", "manage") and needs_context
                subscription_intent = (intent == "update"
                                       or event["source"] == "github" and event["kind"] == "ci")
                # Priority 3 before 4: an in-scope follow-up on an active subscription goes
                # straight to its Worker. Pending drafts have no active subscription, so their
                # supplements still reach the original planning session below.
                target, subscription_candidates = (
                    self._subscription_route(db, thread, event)
                    if needs_context and subscription_intent
                    and intent not in ("pause", "release", "cancel", "manage") else (None, 0)
                )
                if amendment and (target is None or target[2] != controls[0]["task_id"]):
                    target, subscription_candidates, intent = None, 0, "control"
                draft_actor = (dict(event, source="manual", actor=report_target.owner) if report_target else event)
                previous = (requirements.latest(db, thread, draft_actor)
                            if gated and needs_context and target is None else None)
                has_draft = bool(previous and previous.get("status") == "draft")
                explicit_id_resume = intent == "resume" and bool(argument and re.fullmatch(r"[0-9a-f]{32}", argument, re.I))
                transfer = (gated and needs_context and target is None
                            and intent not in ("progress", "pause", "release", "manage", "mixed", "control"))
                if transfer and intent == "cancel" and not has_draft:
                    transfer = False
                if transfer and intent == "resume":
                    if not argument and has_draft:
                        transfer = True
                    elif argument and not explicit_id_resume and has_draft:
                        transfer = True
                    else:
                        transfer = False
                if transfer and intent == "restart" and not has_draft:
                    transfer = requirements.restart_request(event)
                if (needs_context and not controls and target is None and not (project_denied or key_conflict)
                        and (intent == "resume" or event.get("choice_id") or event.get("target_task_id"))):
                    recovery_decision = resolve_recovery(
                        db, event, thread, intent, argument,
                        gated=gated, previous_draft=previous, extra_text=extra_text,
                    )
                    if recovery_decision.allowed_action == "revise" and gated and recovery_decision.task_id:
                        trow = db.execute(
                            "SELECT v.plan_json FROM tasks t JOIN evaluations v ON v.trigger_id=t.event_id WHERE t.id=?",
                            (recovery_decision.task_id,),
                        ).fetchone()
                        if trow and trow["plan_json"]:
                            try:
                                revise_previous = json.loads(trow["plan_json"]).get("requirements")
                            except (TypeError, ValueError):
                                revise_previous = None
                        revise_event = dict(event, text=recovery_decision.extra_text or event["text"])
                        transfer = True
                        intent = "work"
                if transfer:
                    intent = intent if intent in ("inspect", "question", "fresh", "resume") else "work"
                bundle = self._load_thread_bundle(db, thread) if needs_context and not direct and not transfer and target is None else None

            paths = ["gate"]
            if project_denied or key_conflict:
                evaluated = EventDecision("clarify", "project or thread scope unavailable", model="scope-gate",
                                          clarification_prompt="无法访问指定项目或会话，请确认项目权限后重试。")
                intent = "clarify"
            else:
                if needs_context and subscription_intent:
                    paths.append("subscription")
                if report_hint and needs_context:
                    evaluated = EventDecision("answered", "report reference required", model="feishu-report",
                                              final_answer=report_hint)
                    paths.append("interaction")
                elif controls and target is None:
                    paths.append("interaction")
                    answer = directives.response(controls)
                    hold = controls[0]["kind"] == "hold"
                    evaluated = EventDecision("clarify" if hold else "answered", "restrictive control applied",
                                              model="interaction-fast-path", final_answer="" if hold else answer,
                                              clarification_prompt=answer if hold else "")
                elif target is not None:
                    ambiguity = ""
                    if subscription_candidates > 1:
                        mode = "shared observation" if event["kind"] == "ci" else "latest selected"
                        ambiguity = f"; {subscription_candidates} active subscriptions, {mode}"
                    evaluated = EventDecision("continued", "confirmed follow-up routed through active subscription" + ambiguity, model="subscription-fast-path")
                elif transfer:
                    allow_project_context = event.get("source") != "manual" and not report_target
                    eff_prev = revise_previous if revise_previous is not None else previous
                    if report_target:
                        # Treat even command-shaped text as draft feedback, never as approval.
                        revise_event = dict(event, text="请根据以下补充更新需求报告 " + report_target.label
                                            + "。\n" + event["text"])
                    evaluated = requirements.route(self.config, revise_event, eff_prev, event_id, intent,
                                                   planner=self.planner, allow_project_context=allow_project_context)
                    state = getattr(evaluated, "requirements", None)
                    if state and state.get("status") in ("draft", "approved"):
                        ctx = models.current()
                        prior = eff_prev if eff_prev and eff_prev.get("status") == "draft" and intent not in (
                            "fresh", "restart") else {}
                        choice = prior.get("execution_model") or state.get("execution_model")
                        flow = prior.get("agent_flow") or state.get("agent_flow")
                        if event.get("agent_flow_id") and (prior or state["status"] == "approved"):
                            if not flow or flow["id"] != event["agent_flow_id"]:
                                raise UserError("待确认的任务已锁定工作流，请新建任务切换。")
                        if flow and choice and event.get("executor_provider") not in (None, choice["provider"]):
                            raise UserError("工作流已锁定任务模型，请新建任务切换。")
                        if not choice or event.get("executor_provider") not in (None, choice["provider"]):
                            choice = ctx.choose("executor", event.get("executor_provider"))
                        state["execution_model"] = choice
                        if not flow and event.get("agent_flow_id"):
                            flow = agent_flows.freeze(ctx, event["agent_flow_id"], choice, event["text"])
                        if flow:
                            state["agent_flow"] = flow
                            if state["status"] == "draft":
                                steps = " → ".join(n["name"] for n in flow["nodes"])
                                evaluated = replace(evaluated, clarification_prompt=(
                                    f"工作流「{flow['name']}」 · {steps}\n\n" + evaluated.clarification_prompt))
                        state["planning_usage"] = [*prior.get("planning_usage", []), *ctx.entries]
                    paths.append("worker")
                elif recovery_decision is not None and recovery_decision.allowed_action in ("clarify", "confirm_link", "progress"):
                    paths.append("recovery")
                    if recovery_decision.allowed_action == "progress":
                        evaluated = EventDecision(
                            "answered", recovery_decision.reason_code, model="recovery-gate",
                            final_answer=recovery_decision.final_answer,
                        )
                    else:
                        evaluated = EventDecision(
                            "clarify", recovery_decision.reason_code, model="recovery-gate",
                            clarification_prompt=recovery_decision.clarification_prompt,
                        )
                elif direct:
                    paths.append("interaction")
                    decision = {"progress": "progress", "cancel": "cancel", "pause": "answered", "release": "answered",
                                "resume": "reopened", "restart": "accepted", "mixed": "progress", "manage": "answered"}[intent]
                    evaluated = EventDecision(decision, "explicit interaction intent", model="interaction-fast-path",
                                              subject=argument or "")
                elif needs_context:
                    if (not service and isinstance(self.evaluator, EvaluationPipeline) and event["addressed"]
                            and self.config.evaluator_mode == "model_gateway"):
                        if session is None:
                            session = ToolSession(self.store, self.config, event, thread, self.artifacts)
                        else:
                            # Re-plan from the new revision, retaining the original call and time limits.
                            session.thread, session.subject = thread, ""
                            session.inspected.clear()
                        evaluated = self._evaluate(event, thread, bundle, session=session, event_id=event_id)
                    else:
                        evaluated = self._evaluate(event, thread, bundle, event_id=event_id)
                    if getattr(evaluated, "model_evaluated", False):
                        model_calls = session.calls if session else model_calls + 1
                        paths.append("model")
                    else:
                        paths.append("rules" if isinstance(self.evaluator, EvaluationPipeline) else "custom")
                else:
                    evaluated = fast_decision
            fallback = getattr(evaluated, "fallback_code", "")
            if fallback in ("rules_fallback", "ambiguous"):
                paths.append("rules")
            matched_rule = paths[-1]
            if session:
                paths.extend("tool." + item["tool"] + ("" if item["ok"] else ".failed") for item in session.audit)
            trace = dict(candidates=paths[:12], matched_rule=matched_rule,
                         proposed=evaluated.decision if evaluated.decision in _DECISIONS else "",
                         subscription_count=subscription_candidates, model_calls=model_calls,
                         fallback_reason=fallback if fallback in (
                             "rules_fallback", "ambiguous", "invalid_response", "unavailable") else "")
            result = self._admit(event, payload, event_id, evaluated, needs_context, revision,
                                 intake=intake, target=target, intent=intent, recovery_decision=recovery_decision,
                                 trace=trace, started=started, report_target=report_target)
            if result is not None:
                break

        # Never copy event text, evaluator reasoning or model-provided names.
        if result["duplicate"]:
            trace = dict(candidates=["duplicate"], matched_rule="duplicate", model_calls=model_calls)
        self.traces.record(
            event_id=event["source"] + ":" + event["external_id"], intent=intent,
            decision=result["decision"] if result["decision"] in _DECISIONS else "other",
            decision_ms=(perf_counter() - started) * 1000, **trace,
        )
        if on_admitted is not None:
            on_admitted(result)
        if result.get("thread_id") and not result["duplicate"]:
            if intent not in ("progress", "cancel", "pause", "release", "mixed", "manage", "control") and evaluated.decision != "progress":
                self._refresh_summary(result["thread_id"], event_id,
                                      allow_model=not service and target is None and not gated)
        return result

    def _admit(self, event, payload, event_id, evaluated, needs_context, revision, *,
               target=None, intent=None, recovery_decision=None, intake=None, trace=None, started=None,
               report_target=None):
        thread_key = report_target.thread_key if report_target else event.get("thread_key")
        draft_owner = report_target.owner if report_target else event["actor"]
        draft_source = "manual" if report_target else event["source"]
        with self.store.tx() as db:
            self.store.lock_event_key(db, event["source"], event["external_id"])
            if intake:
                self.store.lock_thread_key(db, "inbox:" + intake.claim["ordering_key"])
                intake.check(db, event)
            duplicate = self._duplicate(db, event, payload)
            if duplicate is not None:
                if intake:
                    intake.complete_duplicate(db, event, duplicate)
                return duplicate

            if needs_context and not service_accounts.reserved(event):
                # Serialize cross-thread resumes and explicit merges for this owner.
                # v1 has a fresh server-issued topic per request and is forbidden
                # to resume, merge, or dispatch to an existing thread below.
                self.store.lock_thread_key(db, "owner:" + event["repository"] + ":" + draft_owner)
            observation = bool(target and event["source"] == "github" and event["kind"] == "ci")
            recipients = []
            if target is not None:
                # Freeze subscription closure before locking the Thread. Finish
                # and Watchdog close subscriptions before updating that Thread.
                recipients = self._subscription_route(db, self._find_thread(db, thread_key, event=event),
                                                      event, all_targets=True) if observation else [target]
                for subscription, _, _ in sorted(recipients):
                    self.store.lock_subscription(db, subscription)

            thread = None
            if needs_context and thread_key and getattr(evaluated, "model", "") != "scope-gate":
                self.store.lock_thread_key(db, thread_key)
                thread = self._find_thread(db, thread_key, event=event)
                if thread is not None and evaluated.decision != "cancel" and intent not in ("pause", "release", "resume"):
                    self.store.lock_thread(db, thread["id"])
                    thread = self._find_thread(db, thread_key, event=event)
                # Re-evaluate outside the transaction if the Thread changed while we waited.
                if self._thread_revision(db, thread) != revision:
                    return None
                if target is not None and self._subscription_target(db, thread, event) != target:
                    return None
                if observation and self._subscription_route(db, thread, event, all_targets=True) != recipients:
                    return None

            if report_target:
                if not feishu_reports.current(db, self.config, event, report_target):
                    return None
                if (not thread or thread["id"] != report_target.thread_id or evaluated.decision != "clarify"
                        or (evaluated.requirements or {}).get("status") not in ("draft", "invalid")):
                    raise UserError("Feishu report replies may only revise the referenced draft")
            if requirements.enabled(self.config) and evaluated.decision == "inspect":
                intent = "inspect"
            # The explicit read_only flag normally creates an inspection.
            # An admitted amendment already narrowed the existing task.
            action = decide(dict(event, read_only=False) if intake and target and intake.controls(db)
                            else event, intent, evaluated)
            decision, reason = action.decision, evaluated.reason
            # A model proposal can never grant a service account a control or continuation.
            if service_accounts.reserved(event) and (
                    thread is not None or target is not None or recovery_decision is not None
                    or decision not in ("accepted", "inspect", "clarify", "answered", "ignored", "rejected")
                    or (getattr(evaluated, "requirements", None) or {}).get("status") == "approved"):
                decision, reason = "rejected", "service action outside scope"
            action_text = action.text
            stamp = now()
            final_answer = ""
            clarification = action.question or evaluated.clarification_prompt
            outbound_ids = []
            work_id = task_id = resume_source = None
            base_commit = ""
            resume_authorization = None
            login = (self.config.github_identities or {}).get(event["actor"]) if event["source"] == "feishu" else None
            matches = []
            if decision == "rejected":
                thread = None
            elif (intake and intent != "control" and intake.superseded(db)
                  and (decision in ("accepted", "reopened", "inspect", "cancel")
                       or intent in ("release", "resume", "restart", "mixed", "manage"))):
                decision, reason = "clarify", "superseded by a newer restriction"
                clarification = "已收到更新的限制指令，旧请求未执行。请确认下一步操作。"
            elif event.get("choice_id"):
                err_codes = ("choice_not_found", "choice_forbidden", "choice_project_mismatch",
                             "choice_access_revoked", "choice_already_consumed", "choice_expired")
                if recovery_decision is not None and recovery_decision.reason_code in err_codes:
                    pass
                elif not consume_recovery_choice(db, event["choice_id"], event["source"] + ":" + event["external_id"]):
                    decision, clarification = "clarify", "该选择已失效、过期或已被使用，请重新选择目标任务。"
            elif event.get("expected_revision") is not None and thread is not None:
                tb = db.execute("SELECT revision FROM thread_bindings WHERE thread_id=?", (thread["id"],)).fetchone()
                if tb and int(tb["revision"]) != int(event["expected_revision"]):
                    decision, clarification = "clarify", "会话状态已更新，请刷新后重试。"
            elif intent in ("pause", "release", "resume") and target is None and getattr(evaluated, "model", "") not in (requirements.MODEL_NAME, requirements.PLANNER_NAME, "recovery-gate", "scope-gate"):
                matches = work_items.candidates(db, event, thread, evaluated.subject, include_inspections=True)
                if len(matches) != 1:
                    if not matches and intent == "resume" and not evaluated.subject:
                        decision, clarification = "clarify", "要继续哪项任务？请提供任务名称或编号，也可以回到原对话继续。"
                    else:
                        decision, clarification = "clarify", work_items.choices(matches)
                elif intake and intent in ("release", "resume") and intake.newer_control(db, matches[0]["id"]):
                    decision, clarification = "clarify", "已收到更新的限制指令，请重新确认恢复操作。"
                elif intent == "release" and matches[0]["status"] not in ("paused", "pausing"):
                    decision, final_answer = "answered", "该任务未暂停，无需恢复。要继续开发，请发送「继续」并指定目标。"
                elif intent == "pause" or matches[0]["status"] in ("paused", "pausing"):
                    selected = matches[0]
                    work_id = selected["work_id"]
                    decision = "answered"
                    try:
                        state = TicketManager(self.store, self.config).control(
                            selected["id"], "pause" if intent == "pause" else "resume", transaction=db,
                        )["status"]
                        final_answer = {
                            "pausing": "已请求暂停。当前命令结束并保存结果后会通知你。",
                            "paused": "任务已暂停。发送「恢复任务」可继续。",
                            "queued": "任务已恢复排队，保留原需求和已保存的进度。",
                        }.get(state, "已恢复并处理暂停前保存的执行结果，未重复运行命令。")
                    except UserError as exc:
                        final_answer = str(exc)
            elif intent == "manage":
                final_answer, work_id = work_items.manage(db, event, thread, login)
            elif decision == "cancel":
                final_answer = self._cancel_task(db, event, thread, evaluated.subject)
                decision = "answered"
            elif decision == "progress" or intent == "mixed":
                matches = work_items.candidates(db, event, thread, evaluated.subject, github_login=login)
                final_answer = work_items.progress(db, matches)
                if len(matches) == 1:
                    work_id = matches[0]["work_id"]
                if decision == "progress":
                    decision = "answered"
                elif len(matches) != 1 or matches[0]["actor"] != event["actor"]:
                    decision, clarification = "clarify", "请先确认本渠道中唯一可操作的任务。"
                elif action.condition and matches[0]["status"] != action.condition:
                    decision = "answered"
                    final_answer += " 条件未满足，未执行后续操作。"

            if target is not None and decision == "continued":
                task_id = target[2]
            elif decision in ("accepted", "continued", "reopened"):
                decision, task_id, clarification, resume_source, work_id = resolve_dispatch(
                    db, event, thread, action, evaluated.subject, matches, work_id, intent == "mixed",
                    inspected=getattr(evaluated, "inspected", ()),
                    approved_revision=bool(getattr(evaluated, "requirements", None)),
                )
            if task_id:
                link = db.execute("SELECT work_id FROM work_tickets WHERE ticket_id=?", (task_id,)).fetchone()
                work_id = link["work_id"] if link else None

            creates_ticket = decision in ("accepted", "reopened", "inspect")

            hint_only = getattr(evaluated, "model", "") == "feishu-report"
            if ((creates_ticket or decision in ("clarify", "answered")) and thread is None
                    and not hint_only and getattr(evaluated, "model", "") != "scope-gate"):
                thread_id = uuid.uuid4().hex
                title = event["text"].splitlines()[0][:120]
                initial_thread_status = "awaiting_clarification" if decision == "clarify" else ("answered" if decision == "answered" else "active")
                db.execute(
                    "INSERT INTO threads(id,external_key,title,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                    (thread_id, thread_key, title, initial_thread_status, stamp, stamp),
                )
                bind_thread(db, thread_id, event.get("project_id"), event["actor"], event["source"])
            elif thread is not None:
                thread_id = thread["id"]
                if event.get("project_id"):
                    bind_thread(db, thread_id, event.get("project_id"), event["actor"], event["source"])
                if creates_ticket:
                    db.execute("UPDATE threads SET status='active', updated_at=? WHERE id=?", (stamp, thread_id))
                elif decision == "clarify" and not db.execute(
                    "SELECT 1 FROM tickets tk JOIN tasks t ON t.id=tk.id WHERE tk.thread_id=? "
                    "AND t.status IN ('queued','running','pausing','paused')", (thread_id,),
                ).fetchone():
                    db.execute("UPDATE threads SET status='awaiting_clarification', updated_at=? WHERE id=?", (stamp, thread_id))
                else:
                    db.execute("UPDATE threads SET updated_at=? WHERE id=?", (stamp, thread_id))
            else:
                thread_id = None

            if creates_ticket:
                task_id = uuid.uuid4().hex

            effective_project_id = event.get("project_id")
            if not effective_project_id and thread_id:
                tb = db.execute("SELECT project_id FROM thread_bindings WHERE thread_id=?", (thread_id,)).fetchone()
                effective_project_id = tb["project_id"] if tb else None

            db.execute(
                "INSERT INTO events(id,source,external_id,repository,payload,decision,reason,task_id,created_at,project_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (event_id, event["source"], event["external_id"], event["repository"], payload, decision, reason, task_id, stamp, effective_project_id),
            )

            if thread_id:
                db.execute(
                    "INSERT INTO thread_events(thread_id,event_id,kind,received_at) VALUES(?,?,?,?)",
                    (thread_id, event_id, event["kind"], stamp),
                )

            if creates_ticket and task_id:
                base_commit = ""
                resume_authorization = None
                if effective_project_id:
                    from ..runtime.workspace_binding import read_repo_head, verify_base_commit
                    from .projects import capture_local_baseline, local_baseline_root, validate_registered_root
                    from ..infrastructure.projects import active_for_admission
                    project = active_for_admission(db, self.store.backend, effective_project_id)
                    if project is None:
                        raise UserError("Project is unavailable at task approval")
                    source_root = validate_registered_root(project["root_ref"])
                    local = project["kind"] == "local"
                    repo_root = local_baseline_root(self.store, effective_project_id) if local else source_root
                    project_version = int(project["binding_version"] or 0)
                    if resume_source:
                        source = db.execute(
                            "SELECT base_commit, binding_version, result FROM tasks "
                            "WHERE id=? AND project_id=? AND actor=? AND repository=?",
                            (resume_source, effective_project_id, event["actor"], event["repository"]),
                        ).fetchone()
                        if source is None or not source["base_commit"]:
                            raise UserError("Recovery source has no fixed baseline")
                        if int(source["binding_version"] or 0) != project_version:
                            raise UserError("Recovery source is not authorized for the current project binding")
                        base_commit = verify_base_commit(repo_root, source["base_commit"])
                        try:
                            anchor = json.loads(source["result"] or "{}")
                        except (TypeError, ValueError):
                            anchor = {}
                        if not isinstance(anchor, dict):
                            anchor = {}
                        resume_authorization = {
                            "source_task_id": resume_source,
                            "project_id": effective_project_id,
                            "binding_version": project_version,
                            "base_commit": base_commit,
                            "repository": event["repository"],
                            "actor": event["actor"],
                            "snapshot_id": str(anchor.get("snapshot_id") or ""),
                            "snapshot_sha256": str(anchor.get("snapshot_sha256") or ""),
                        }
                    else:
                        base_commit = capture_local_baseline(source_root, repo_root) if local else read_repo_head(repo_root)
                if resume_source and resume_authorization is None:
                    # Legacy unbound tasks keep ticket-scoped recovery without a project baseline.
                    source = db.execute(
                        "SELECT result FROM tasks WHERE id=? AND actor=? AND repository=? "
                        "AND (project_id IS NULL OR project_id='')",
                        (resume_source, event["actor"], event["repository"]),
                    ).fetchone()
                    if source is None:
                        raise UserError("Recovery source is not authorized")
                    try:
                        anchor = json.loads(source["result"] or "{}")
                    except (TypeError, ValueError):
                        anchor = {}
                    if not isinstance(anchor, dict):
                        anchor = {}
                    resume_authorization = {
                        "source_task_id": resume_source,
                        "project_id": "",
                        "binding_version": 0,
                        "base_commit": "",
                        "repository": event["repository"],
                        "actor": event["actor"],
                        "snapshot_id": str(anchor.get("snapshot_id") or ""),
                        "snapshot_sha256": str(anchor.get("snapshot_sha256") or ""),
                    }
                plan = requirements.approved(getattr(evaluated, "requirements", None))
                task_text = plan["goal"] if plan else action_text or event["text"]
                title = task_text.splitlines()[0][:120]
                proj_row = (
                    db.execute("SELECT binding_version FROM projects WHERE id=?", (effective_project_id,)).fetchone()
                    if effective_project_id else None
                )
                b_ver = proj_row["binding_version"] if proj_row else 0
                db.execute(
                    "INSERT INTO tasks(id,event_id,repository,actor,title,text,status,created_at,updated_at,project_id,binding_version,base_commit) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (task_id, event_id, event["repository"], event["actor"], title, task_text, "queued", stamp, stamp, effective_project_id, b_ver, base_commit),
                )
                db.execute(
                    "INSERT INTO tickets(id,thread_id,status,created_at,updated_at) VALUES(?,?,?,?,?)",
                    (task_id, thread_id, "queued", stamp, stamp),
                )
                if decision == "inspect" or action.intent == "fresh":
                    work_id = None
                attach(db, task_id, work_id, project_id=effective_project_id)
                work_id = work_id or task_id
                req_perms = getattr(evaluated, "requested_permissions", ())
                if decision == "inspect" or event.get("read_only"):
                    req_perms = ("workspace.read", "checks.run") if "checks.run" in req_perms else ("workspace.read",)
                permissions = list(clamp_permissions(req_perms, self.config))
                expires_at = compute_expiry(self.config.mandate_ttl_seconds)
                db.execute(
                    "INSERT INTO mandates(id,ticket_id,scope,permissions_json,expires_at,created_at) VALUES(?,?,?,?,?,?)",
                    (uuid.uuid4().hex, task_id, event["repository"], json.dumps(permissions), expires_at, stamp),
                )
                verb = "reopened" if decision == "reopened" else "accepted"
                self.store.log(db, task_id, f"Router {verb}: {reason}. Executor mode: {self.config.executor_mode}.")
                topic = "ticket.reopened" if decision == "reopened" else "ticket.created"
                outbound_ids.append(uuid.uuid4().hex)
                db.execute(
                    "INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                    (outbound_ids[-1], topic, task_id, json.dumps({"ticket_id": task_id, "thread_id": thread_id}), "pending", stamp),
                )
            elif decision == "continued" and task_id:
                for recipient in sorted({item[2] for item in recipients} or {task_id}):
                    directives.deliver(db, self.store, recipient, event, event_id,
                                       intake.claim["receipt_id"] if intake else None,
                                       observation=observation)
                outbound_ids.append(uuid.uuid4().hex)
                db.execute(
                    "INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                    (outbound_ids[-1], "thread.event", thread_id, json.dumps({"thread_id": thread_id, "event_id": event_id, "ticket_id": task_id}), "pending", stamp),
                )
                self.store.log(db, task_id, f"Thread received follow-up event {event_id}; it is available to the active subscription.")
            elif decision == "clarify" and thread_id:
                question = clarification or "请明确要执行的下一项操作。"
                outbound_ids.append(uuid.uuid4().hex)
                db.execute(
                    "INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                    (
                        outbound_ids[-1],
                        "thread.clarification_needed",
                        thread_id,
                        json.dumps({
                            "thread_id": thread_id,
                            "thread_key": thread_key,
                            "repository": event["repository"],
                            "actor": event["actor"],
                            "question": question,
                            "reason": reason,
                            **(feishu_reports.notification(db, self.config, effective_project_id,
                                                            draft_owner, event_id, evaluated.requirements)
                               if draft_source == "manual" else {}),
                        }, ensure_ascii=False),
                        "pending",
                        stamp,
                    ),
                )

            if decision == "answered" or final_answer:
                final_answer = redact_sensitive_text(final_answer or evaluated.final_answer, max_chars=2000)
                outbound_ids.append(uuid.uuid4().hex)
                db.execute(
                    "INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                    (outbound_ids[-1], "report.reply_hint" if hint_only else "thread.answered", thread_id or event_id, json.dumps({
                        "thread_id": thread_id, "thread_key": thread_key,
                        "repository": event["repository"], "title": event["text"].splitlines()[0][:120],
                        "final_answer": final_answer, "progress_query": evaluated.decision == "progress",
                    }, ensure_ascii=False), "pending", stamp),
                )

            if work_id and thread_id and decision in ("accepted", "reopened", "answered", "continued", "clarify"):
                work_items.focus(db, thread_id, event["actor"], work_id)

            eval_model = getattr(evaluated, "model", "rule-based-fast-slow-pipeline")
            eval_conf = getattr(evaluated, "confidence", 1.0)
            plan_obj = {"intent": intent or evaluated.decision, "proposal": evaluated.decision}
            if creates_ticket and self.config.executor_mode == "direct_model":
                approval = getattr(evaluated, "requirements", None) or {}
                ctx = models.current()
                plan_obj["execution_model"] = (approval.get("execution_model") or
                                                ctx.choose("executor", event.get("executor_provider")))
                if approval.get("agent_flow"):
                    plan_obj["agent_flow"] = approval["agent_flow"]
                elif event.get("agent_flow_id"):
                    plan_obj["agent_flow"] = agent_flows.freeze(
                        ctx, event["agent_flow_id"], plan_obj["execution_model"], event["text"])
                if "planning_usage" in approval:
                    ctx.entries = approval["planning_usage"]
            if getattr(evaluated, "requirements", None) and (
                    evaluated.requirements["status"] != "approved" or creates_ticket):
                plan_obj["requirements"] = evaluated.requirements
                if thread_id:
                    req_state = evaluated.requirements
                    req_plan = req_state.get("plan") if isinstance(req_state.get("plan"), dict) else {}
                    draft_rev = int(req_plan.get("number") or 1)
                    if report_target:
                        plan_obj["report_owner"] = draft_owner
                    draft_id = f"{thread_id}:{draft_source}:{draft_owner}"
                    db.execute(
                        "INSERT INTO draft_index(draft_id,thread_id,project_id,actor,source,work_id,latest_event_id,revision,status,updated_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(draft_id) DO UPDATE SET "
                        "project_id=excluded.project_id, work_id=excluded.work_id, latest_event_id=excluded.latest_event_id, "
                        "revision=excluded.revision, status=excluded.status, updated_at=excluded.updated_at",
                        (draft_id, thread_id, effective_project_id, draft_owner, draft_source,
                         work_id, event_id, draft_rev, req_state.get("status", "draft"), stamp),
                    )
            if getattr(evaluated, "planning_errors", ()):
                plan_obj["planning_errors"] = evaluated.planning_errors
                plan_obj["model_calls"] = evaluated.model_calls
            if getattr(evaluated, "tool_calls", ()):
                plan_obj["tools"] = evaluated.tool_calls
                plan_obj["model_calls"] = evaluated.model_calls
            if action.condition:
                plan_obj["condition"] = action.condition
            if work_id:
                plan_obj["work_id"] = work_id
            if getattr(evaluated, "structured_plan", ""):
                plan_obj["structured_plan"] = evaluated.structured_plan
            if decision == "clarify":
                plan_obj["clarification_prompt"] = clarification or question
            if final_answer:
                plan_obj["final_answer"] = final_answer
            if resume_source:
                plan_obj["resume_source"] = resume_source
            if resume_authorization:
                plan_obj["resume_authorization"] = resume_authorization
            if base_commit:
                plan_obj["base_commit"] = base_commit
            recovery_payload = None
            if recovery_decision is not None:
                recovery_payload = recovery_decision.to_public_dict()
                if recovery_decision.requires_selection:
                    cand_list = list(recovery_decision.candidates)
                    if not cand_list and recovery_decision.task_id:
                        cand_list = [{"id": recovery_decision.task_id, "title": recovery_decision.task_id,
                                      "status": recovery_decision.stage, "project_id": recovery_decision.project_id}]
                    if cand_list:
                        persisted_choices = create_recovery_choices(
                            db,
                            principal=event["actor"],
                            source=event["source"],
                            thread_id=thread_id,
                            project_id=effective_project_id,
                            candidates=cand_list,
                        )
                        recovery_payload["candidates"] = persisted_choices
                plan_obj["recovery"] = recovery_payload
            if trace is not None:
                # Commit the route with the decision. Replays never rewrite the original route.
                plan_obj["route"] = dict(trace, decision_ms=round((perf_counter() - started) * 1000, 3))
            plan_json = json.dumps(plan_obj, ensure_ascii=False) if plan_obj else None
            db.execute(
                "INSERT INTO evaluations(id,trigger_id,thread_id,decision,reason,model,confidence,plan_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, event_id, thread_id, decision, reason, eval_model, eval_conf, plan_json, stamp),
            )

            out = {
                "duplicate": False,
                "decision": decision,
                "reason": reason,
                "task_id": task_id,
                "thread_id": thread_id,
            }
            if work_id:
                out["work_id"] = work_id
            if effective_project_id:
                out["project_id"] = effective_project_id
            if recovery_payload is not None:
                out["recovery"] = recovery_payload
            if decision == "clarify":
                out["clarification_prompt"] = clarification or question
                if (plan_obj.get("requirements") or {}).get("status") == "invalid":
                    out["analysis_failed"] = True
            if final_answer:
                out["final_answer"] = final_answer
            if intake:
                intake.complete(db, event, event_id, out)
            scope = journal.current()
            scope.task, scope.thread, scope.project = task_id, thread_id, effective_project_id
            if decision == "rejected" or eval_model == "scope-gate":
                scope.event(db, "router.rejected", event_id)
            else:
                generated = event["source"] == "manual" and event["external_id"].startswith("watchdog-nudge-")
                received, _ = scope.event(db, "watchdog.input" if generated else "router.input", event_id, event)
                chosen, _ = scope.event(db, "router.decision", event_id, {
                    "decision": decision, "intent": intent, "reason": reason, "work_id": work_id,
                    "plan": plan_obj, "task_id": task_id,
                }, parent=received)
                if task_id:
                    journal.attach_usage(db, scope, chosen, models.current().entries)
                    ledger = getattr(self.store, "budget_ledger", None)
                    if getattr(ledger, "postgres", False):
                        # Also bind failed attempts without an observer result. A shared
                        # batch keeps its private trace and one unallocated total.
                        db.execute("UPDATE budget_entries SET task_id=? WHERE ledger_id=? AND trace_id=? "
                                   "AND task_id IS NULL AND kind='activity'", (task_id, ledger.id, scope.trace))
                        db.execute("UPDATE interaction_events SET task_id=? WHERE trace_id=? AND task_id IS NULL "
                                   "AND kind='batch.input' AND owner_id=? AND repository=?",
                                   (task_id, scope.trace, scope.actor, scope.repository))
                if final_answer or out.get("clarification_prompt"):
                    scope.event(db, "router.answer", event_id, final_answer or out["clarification_prompt"],
                                parent=chosen)
                for outbound in outbound_ids:
                    scope.event(db, "outbox.queued", outbound, parent=chosen)
            return out

    def _refresh_summary(self, thread_id, event_id, *, allow_model=True):
        threshold = int(getattr(self.config, "memory_thread_summary_threshold", 8))
        if not getattr(self.config, "semantic_thread_summary_enabled", True) or threshold <= 0:
            return

        with self.store.tx(write=False) as db:
            stats = db.execute(
                "SELECT COUNT(*) AS event_count,MAX(seq) AS latest_seq FROM thread_events WHERE thread_id=?",
                (thread_id,),
            ).fetchone()
            row = db.execute("SELECT summary FROM threads WHERE id=?", (thread_id,)).fetchone()
            previous = row["summary"] or ""
            count = stats["event_count"]
            if count < threshold or (previous.strip() and count % threshold):
                return
            latest = db.execute(
                "SELECT event_id FROM thread_events WHERE thread_id=? AND seq=?",
                (thread_id, stats["latest_seq"]),
            ).fetchone()
            if latest["event_id"] != event_id:
                return
            events = [dict(row) for row in db.execute(
                "SELECT te.seq,te.kind,te.received_at,e.payload,e.decision "
                "FROM thread_events te JOIN events e ON e.id=te.event_id "
                "WHERE te.thread_id=? ORDER BY te.seq",
                (thread_id,),
            ).fetchall()]
            tickets = [dict(row) for row in db.execute(
                "SELECT tk.id,tk.status,t.status AS execution_status,t.result,t.error "
                "FROM tickets tk JOIN tasks t ON t.id=tk.id WHERE tk.thread_id=? ORDER BY tk.created_at,tk.id",
                (thread_id,),
            ).fetchall()]

        gateway = getattr(self.evaluator, "model_gateway", None) if allow_model else None
        if allow_model and gateway is None and getattr(self.config, "evaluator_mode", "rules") == "model_gateway":
            from ..adapters.models import HttpJsonModelGateway
            gateway = models.gateway(self.config, "summary", HttpJsonModelGateway)
        older_events = events[:-threshold] if len(events) > threshold else events
        rolling = ThreadContextBuilder.summarize_older_events(
            older_events, tickets=tickets, existing_summary=previous.strip(), gateway=gateway,
        )
        if not rolling:
            return

        with self.store.tx() as db:
            self.store.lock_thread(db, thread_id)
            # A newer event or summary may have committed during generation.
            db.execute(
                "UPDATE threads SET summary=? WHERE id=? AND COALESCE(summary,'')=? "
                "AND (SELECT MAX(seq) FROM thread_events WHERE thread_id=?)=?",
                (rolling, thread_id, previous, thread_id, stats["latest_seq"]),
            )
