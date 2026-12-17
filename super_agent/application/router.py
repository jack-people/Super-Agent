"""Router: deterministic event admission, Slow Path orchestration, and Thread continuity."""
import json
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
from . import work_items, requirements
from .decision import decide, resolve_dispatch
from .intent import local_intent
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
    def _find_thread(db, thread_key):
        if not thread_key:
            return None
        thread = db.execute("SELECT * FROM threads WHERE external_key=?", (thread_key,)).fetchone()
        if not thread and thread_key.startswith("thread:"):
            thread = db.execute("SELECT * FROM threads WHERE id=?", (thread_key[len("thread:"):],)).fetchone()
        return dict(thread) if thread else None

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

    def _subscription_route(self, db, thread, event):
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
            return None, 0
        rows = db.execute(
            "SELECT s.id AS subscription_id,s.last_event_seq,s.event_filter,"
            "a.id AS assignment_id,a.worker_id,a.attempt_no,a.created_at,t.id AS task_id,t.actor "
            "FROM subscriptions s JOIN assignments a ON a.id=s.assignment_id "
            "JOIN tasks t ON t.id=a.ticket_id JOIN tickets tk ON tk.id=t.id "
            "WHERE s.thread_id=? AND tk.thread_id=s.thread_id AND s.status='active' "
            "AND (s.event_filter='*' OR s.event_filter=?) AND a.status='running' "
            "AND a.attempt_no=t.attempt AND t.status='running' AND t.cancel_requested=0 "
            "AND t.repository=? ORDER BY a.created_at DESC,a.id DESC",
            (thread["id"], event["kind"], event["repository"]),
        ).fetchall()
        if not rows:
            return None, 0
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
            answer = plan.get("final_answer")
            if answer:
                result["final_answer"] = answer
        return result

    def _evaluate(self, event, thread, bundle, *, session=None):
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
        project_memory = None
        if self.memory is not None:
            try:
                project_memory = self.memory.recall(
                    event["repository"], event["text"], exclude_thread_id=thread["id"] if thread else None,
                    actor=event.get("actor"),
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

    def receive(self, data, *, on_admitted=None):
        started = perf_counter()
        model_calls = 0
        event = validate_event(data)
        payload = json.dumps(event, ensure_ascii=False, sort_keys=True)
        event_id = uuid.uuid4().hex
        thread_key = event.get("thread_key")
        intent, argument = local_intent(event)
        session = None
        gated = requirements.enabled(self.config)
        while True:
            with self.store.tx(write=False) as db:
                duplicate = self._duplicate(db, event, payload)
                if duplicate is not None:
                    result = duplicate
                    break
                # The deterministic gate precedes all private Thread reads.
                fast_path = getattr(self.evaluator, "fast_path", None) or FastPathEvaluator()
                fast_decision = fast_path.evaluate(event, self.config)
                needs_context = fast_decision is None or fast_decision.decision == "defer"
                thread = self._find_thread(db, thread_key) if needs_context else None
                revision = self._thread_revision(db, thread)
                direct = intent in ("progress", "cancel", "pause", "release", "mixed", "resume", "restart", "manage") and needs_context
                subscription_intent = (intent == "resume" and not argument
                                       or intent == "update"
                                       or event["source"] == "github" and event["kind"] == "ci")
                # Priority 3 before 4: an in-scope follow-up on an active subscription goes
                # straight to its Worker. Pending drafts have no active subscription, so their
                # supplements still reach the original planning session below.
                target, subscription_candidates = (
                    self._subscription_route(db, thread, event)
                    if needs_context and subscription_intent
                    and intent not in ("pause", "release", "cancel", "manage") else (None, 0)
                )
                previous = (requirements.latest(db, thread, event)
                            if gated and needs_context and target is None else None)
                transfer = (gated and needs_context and target is None
                            and intent not in ("progress", "pause", "release", "manage"))
                if transfer and intent == "cancel" and (not previous or previous["status"] != "draft"):
                    transfer = False
                if transfer:
                    intent = intent if intent in ("inspect", "question", "fresh") else "work"
                bundle = self._load_thread_bundle(db, thread) if needs_context and not direct and not transfer and target is None else None

            paths = ["gate"]
            if needs_context and subscription_intent:
                paths.append("subscription")
            if target is not None:
                ambiguity = f"; {subscription_candidates} active subscriptions, latest selected" if subscription_candidates > 1 else ""
                evaluated = EventDecision("continued", "confirmed follow-up routed through active subscription" + ambiguity, model="subscription-fast-path")
            elif transfer:
                evaluated = requirements.route(self.config, event, previous, event_id, intent,
                                               planner=self.planner)
                paths.append("worker")
            elif direct:
                paths.append("interaction")
                decision = {"progress": "progress", "cancel": "cancel", "pause": "answered", "release": "answered",
                            "resume": "reopened", "restart": "accepted", "mixed": "progress", "manage": "answered"}[intent]
                evaluated = EventDecision(decision, "explicit interaction intent", model="interaction-fast-path",
                                          subject=argument or "")
            elif needs_context:
                if (isinstance(self.evaluator, EvaluationPipeline) and event["addressed"]
                        and self.config.evaluator_mode == "model_gateway"):
                    if session is None:
                        session = ToolSession(self.store, self.config, event, thread, self.artifacts)
                    else:
                        # Re-plan from the new revision, retaining the original call and time limits.
                        session.thread, session.subject = thread, ""
                        session.inspected.clear()
                    evaluated = self._evaluate(event, thread, bundle, session=session)
                else:
                    evaluated = self._evaluate(event, thread, bundle)
                if getattr(evaluated, "model_evaluated", False):
                    model_calls = session.calls if session else model_calls + 1
                    paths.append("model")
                else:
                    paths.append("rules" if isinstance(self.evaluator, EvaluationPipeline) else "custom")
            else:
                evaluated = fast_decision
            result = self._admit(event, payload, event_id, evaluated, needs_context, revision,
                                 target=target, intent=intent)
            if result is not None:
                break

        # Never copy event text, evaluator reasoning or model-provided names.
        duplicate = result["duplicate"]
        if duplicate:
            paths = ["duplicate"]
        fallback = "" if duplicate else getattr(evaluated, "fallback_code", "")
        if fallback in ("rules_fallback", "ambiguous"):
            paths.append("rules")
        matched_rule = paths[-1]
        if session and not duplicate:
            paths.extend("tool." + item["tool"] + ("" if item["ok"] else ".failed") for item in session.audit)
        self.traces.record(
            event_id=event["source"] + ":" + event["external_id"], intent=intent,
            candidates=paths, matched_rule=matched_rule,
            decision=result["decision"] if result["decision"] in _DECISIONS else "other",
            proposed="" if duplicate or evaluated.decision not in _DECISIONS else evaluated.decision,
            subscription_count=0 if duplicate else subscription_candidates,
            fallback_reason=fallback if fallback in ("rules_fallback", "ambiguous", "invalid_response", "unavailable") else "",
            decision_ms=(perf_counter() - started) * 1000, model_calls=model_calls,
        )
        if on_admitted is not None:
            on_admitted(result)
        if result.get("thread_id") and not result["duplicate"]:
            if intent not in ("progress", "cancel", "pause", "release", "mixed", "manage") and evaluated.decision != "progress":
                self._refresh_summary(result["thread_id"], event_id, allow_model=target is None and not gated)
        return result

    def _admit(self, event, payload, event_id, evaluated, needs_context, revision, *, target=None, intent=None):
        thread_key = event.get("thread_key")
        with self.store.tx() as db:
            self.store.lock_event_key(db, event["source"], event["external_id"])
            duplicate = self._duplicate(db, event, payload)
            if duplicate is not None:
                return duplicate

            if needs_context:
                # Serialize cross-thread resumes and explicit merges for this owner.
                self.store.lock_thread_key(db, "owner:" + event["repository"] + ":" + event["actor"])
            if target is not None:
                # Freeze subscription closure before locking the Thread. Finish
                # and Watchdog close subscriptions before updating that Thread.
                self.store.lock_subscription(db, target[0])

            thread = None
            if needs_context and thread_key:
                self.store.lock_thread_key(db, thread_key)
                thread = self._find_thread(db, thread_key)
                if thread is not None and evaluated.decision != "cancel" and intent not in ("pause", "release", "resume"):
                    self.store.lock_thread(db, thread["id"])
                    thread = self._find_thread(db, thread_key)
                # Re-evaluate outside the transaction if the Thread changed while we waited.
                if self._thread_revision(db, thread) != revision:
                    return None
                if target is not None and self._subscription_target(db, thread, event) != target:
                    return None

            if requirements.enabled(self.config) and evaluated.decision == "inspect":
                intent = "inspect"
            action = decide(event, intent, evaluated)
            decision, reason = action.decision, evaluated.reason
            action_text = action.text
            stamp = now()
            final_answer = ""
            clarification = action.question or evaluated.clarification_prompt
            work_id = task_id = resume_source = None
            login = (self.config.github_identities or {}).get(event["actor"]) if event["source"] == "feishu" else None
            matches = []
            if decision == "rejected":
                thread = None
            elif intent in ("pause", "release", "resume") and target is None:
                matches = work_items.candidates(db, event, thread, evaluated.subject, include_inspections=True)
                if len(matches) != 1:
                    decision, clarification = "clarify", work_items.choices(matches)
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

            if (creates_ticket or decision in ("clarify", "answered")) and thread is None:
                thread_id = uuid.uuid4().hex
                title = event["text"].splitlines()[0][:120]
                initial_thread_status = "awaiting_clarification" if decision == "clarify" else ("answered" if decision == "answered" else "active")
                db.execute(
                    "INSERT INTO threads(id,external_key,title,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                    (thread_id, thread_key, title, initial_thread_status, stamp, stamp),
                )
            elif thread is not None:
                thread_id = thread["id"]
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

            db.execute(
                "INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?)",
                (event_id, event["source"], event["external_id"], event["repository"], payload, decision, reason, task_id, stamp),
            )

            if thread_id:
                db.execute(
                    "INSERT INTO thread_events(thread_id,event_id,kind,received_at) VALUES(?,?,?,?)",
                    (thread_id, event_id, event["kind"], stamp),
                )

            if creates_ticket and task_id:
                plan = requirements.approved(getattr(evaluated, "requirements", None))
                task_text = plan["goal"] if plan else action_text or event["text"]
                title = task_text.splitlines()[0][:120]
                db.execute(
                    "INSERT INTO tasks(id,event_id,repository,actor,title,text,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (task_id, event_id, event["repository"], event["actor"], title, task_text, "queued", stamp, stamp),
                )
                db.execute(
                    "INSERT INTO tickets(id,thread_id,status,created_at,updated_at) VALUES(?,?,?,?,?)",
                    (task_id, thread_id, "queued", stamp, stamp),
                )
                if decision == "inspect" or action.intent == "fresh":
                    work_id = None
                attach(db, task_id, work_id)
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
                db.execute(
                    "INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                    (uuid.uuid4().hex, topic, task_id, json.dumps({"ticket_id": task_id, "thread_id": thread_id}), "pending", stamp),
                )
            elif decision == "continued" and task_id:
                db.execute(
                    "INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                    (uuid.uuid4().hex, "thread.event", thread_id, json.dumps({"thread_id": thread_id, "event_id": event_id, "ticket_id": task_id}), "pending", stamp),
                )
                self.store.log(db, task_id, f"Thread received follow-up event {event_id}; it is available to the active subscription.")
            elif decision == "clarify" and thread_id:
                question = clarification or "请明确要执行的下一项操作。"
                db.execute(
                    "INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                    (
                        uuid.uuid4().hex,
                        "thread.clarification_needed",
                        thread_id,
                        json.dumps({
                            "thread_id": thread_id,
                            "thread_key": thread_key,
                            "repository": event["repository"],
                            "actor": event["actor"],
                            "question": question,
                            "reason": reason,
                        }, ensure_ascii=False),
                        "pending",
                        stamp,
                    ),
                )

            if decision == "answered" or final_answer:
                final_answer = redact_sensitive_text(final_answer or evaluated.final_answer, max_chars=2000)
                db.execute(
                    "INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                    (uuid.uuid4().hex, "thread.answered", thread_id, json.dumps({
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
            if getattr(evaluated, "requirements", None) and (
                    evaluated.requirements["status"] != "approved" or creates_ticket):
                plan_obj["requirements"] = evaluated.requirements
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
        if decision == "clarify":
            out["clarification_prompt"] = clarification or question
        if final_answer:
            out["final_answer"] = final_answer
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
            gateway = HttpJsonModelGateway(self.config)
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
