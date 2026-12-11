"""Router: deterministic event admission, Slow Path orchestration, and Thread continuity."""
import json
import uuid
from ..config import Config
from ..domain.clock import now
from ..domain.errors import UserError
from ..domain.events import clarification_from_plan, validate_event
from ..domain.mandates import clamp_permissions, compute_expiry
from ..ports.repositories import Repository
from .context_builder import ThreadContextBuilder, redact_sensitive_text
from .evaluation import EvaluationPipeline, EventDecision, FastPathEvaluator
from .progress import progress_answer, progress_subject


class Router:
    def __init__(self, store: Repository, config: Config, evaluator=None, memory=None):
        self.store, self.config = store, config
        self.evaluator = evaluator or EvaluationPipeline()
        self.memory = memory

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
            "SELECT t.id,t.status,t.attempt FROM tickets tk JOIN tasks t ON t.id=tk.id "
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

    def _subscription_target(self, db, thread, event):
        if thread is None:
            return None
        row = db.execute(
            "SELECT s.id AS subscription_id,a.id AS assignment_id,t.id AS task_id,t.actor "
            "FROM subscriptions s JOIN assignments a ON a.id=s.assignment_id "
            "JOIN tasks t ON t.id=a.ticket_id JOIN tickets tk ON tk.id=t.id "
            "WHERE s.thread_id=? AND tk.thread_id=s.thread_id AND s.status='active' "
            "AND (s.event_filter='*' OR s.event_filter=?) AND a.status='running' "
            "AND a.attempt_no=t.attempt AND t.status='running' AND t.cancel_requested=0 "
            "AND t.repository=? ORDER BY a.created_at DESC,a.id DESC LIMIT 1",
            (thread["id"], event["kind"], event["repository"]),
        ).fetchone()
        if row is None or row["actor"] not in self.config.allowed_actors:
            return None
        return (row["subscription_id"], row["assignment_id"], row["task_id"])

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
        if existing["decision"] in ("clarify", "answered"):
            evaluation = db.execute(
                "SELECT thread_id,plan_json FROM evaluations WHERE trigger_id=? ORDER BY created_at DESC,id DESC LIMIT 1",
                (existing["id"],),
            ).fetchone()
            if evaluation:
                result["thread_id"] = evaluation["thread_id"]
                if existing["decision"] == "clarify":
                    result["clarification_prompt"] = clarification_from_plan(evaluation["plan_json"], existing["reason"])
                else:
                    result["final_answer"] = json.loads(evaluation["plan_json"])["final_answer"]
        return result

    def _evaluate(self, event, thread, bundle):
        router_budget = int(getattr(self.config, "router_context_token_budget", 3200))
        snapshot = ThreadContextBuilder.build_thread_snapshot(bundle, token_budget=max(250, int(router_budget * 0.45)))
        project_memory = None
        if self.memory is not None:
            try:
                project_memory = self.memory.recall(
                    event["repository"], event["text"], exclude_thread_id=thread["id"] if thread else None,
                )
            except Exception:
                project_memory = None
        try:
            return self.evaluator.evaluate(event, self.config, thread_context=snapshot, project_memory=project_memory)
        except TypeError:
            try:
                return self.evaluator.evaluate(event, self.config, thread_context=snapshot)
            except TypeError:
                # Compatibility with custom 2-argument evaluators.
                return self.evaluator.evaluate(event, self.config)

    def receive(self, data, *, on_admitted=None):
        event = validate_event(data)
        payload = json.dumps(event, ensure_ascii=False, sort_keys=True)
        event_id = uuid.uuid4().hex
        thread_key = event.get("thread_key")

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
                subject = progress_subject(event["text"]) if needs_context and event["addressed"] and event["source"] in ("manual", "feishu") else None
                target = self._subscription_target(db, thread, event) if needs_context and subject is None else None
                bundle = self._load_thread_bundle(db, thread) if target is None and subject is None else None

            evaluated = (
                EventDecision("answered", "explicit task progress request", model="task-progress")
                if subject is not None else
                EventDecision("continued", "event routed directly through an active Worker subscription", model="subscription-fast-path")
                if target is not None else
                (self._evaluate(event, thread, bundle) if needs_context else fast_decision)
            )
            result = self._admit(event, payload, event_id, evaluated, needs_context, revision, target=target, subject=subject)
            if result is not None:
                break

        if on_admitted is not None:
            on_admitted(result)
        if result.get("thread_id") and not result["duplicate"]:
            if subject is None:
                self._refresh_summary(result["thread_id"], event_id, allow_model=target is None)
        return result

    def _admit(self, event, payload, event_id, evaluated, needs_context, revision, *, target=None, subject=None):
        thread_key = event.get("thread_key")
        with self.store.tx() as db:
            self.store.lock_event_key(db, event["source"], event["external_id"])
            duplicate = self._duplicate(db, event, payload)
            if duplicate is not None:
                return duplicate

            if target is not None:
                # Freeze subscription closure before locking the Thread. Finish
                # and Watchdog close subscriptions before updating that Thread.
                self.store.lock_subscription(db, target[0])

            thread = None
            if needs_context and thread_key:
                self.store.lock_thread_key(db, thread_key)
                thread = self._find_thread(db, thread_key)
                if thread is not None:
                    self.store.lock_thread(db, thread["id"])
                    thread = self._find_thread(db, thread_key)
                # Re-evaluate outside the transaction if the Thread changed while we waited.
                if self._thread_revision(db, thread) != revision:
                    return None
                if target is not None and self._subscription_target(db, thread, event) != target:
                    return None

            decision, reason = evaluated.decision, evaluated.reason
            stamp = now()

            # Rejected events are never allowed to attach to an existing Thread.
            if decision == "rejected":
                thread = None

            task_id = None
            # An active queued/running Ticket on the same Thread receives follow-ups as `continued`.
            if target is not None:
                task_id = target[2]
            elif thread is not None and decision != "rejected" and subject is None:
                active = db.execute(
                    "SELECT tk.id FROM tickets tk JOIN tasks t ON t.id=tk.id "
                    "WHERE tk.thread_id=? AND t.status IN ('queued','running') ORDER BY tk.created_at DESC,tk.id DESC LIMIT 1",
                    (thread["id"],),
                ).fetchone()
                if active:
                    task_id = active["id"]
                    decision = "continued"
                    reason = "event attached to an active Thread; available to its subscribed Worker"

            creates_ticket = decision in ("accepted", "reopened")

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
                elif decision == "clarify":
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
                title = event["text"].splitlines()[0][:120]
                db.execute(
                    "INSERT INTO tasks(id,event_id,repository,actor,title,text,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (task_id, event_id, event["repository"], event["actor"], title, event["text"], "queued", stamp, stamp),
                )
                db.execute(
                    "INSERT INTO tickets(id,thread_id,status,created_at,updated_at) VALUES(?,?,?,?,?)",
                    (task_id, thread_id, "queued", stamp, stamp),
                )
                req_perms = getattr(evaluated, "requested_permissions", ())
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
                question = getattr(evaluated, "clarification_prompt", "") or reason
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

            final_answer = ""
            if decision == "answered" and thread_id:
                answer = progress_answer(db, event, thread, subject) if subject is not None else evaluated.final_answer
                final_answer = redact_sensitive_text(answer, max_chars=2000)
                db.execute(
                    "INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                    (uuid.uuid4().hex, "thread.answered", thread_id, json.dumps({
                        "thread_id": thread_id, "thread_key": thread_key,
                        "repository": event["repository"], "title": event["text"].splitlines()[0][:120],
                        "final_answer": final_answer,
                    }, ensure_ascii=False), "pending", stamp),
                )

            eval_model = getattr(evaluated, "model", "rule-based-fast-slow-pipeline")
            eval_conf = getattr(evaluated, "confidence", 1.0)
            plan_obj = {}
            if getattr(evaluated, "structured_plan", ""):
                plan_obj["structured_plan"] = evaluated.structured_plan
            if getattr(evaluated, "clarification_prompt", ""):
                plan_obj["clarification_prompt"] = evaluated.clarification_prompt
            if final_answer:
                plan_obj["final_answer"] = final_answer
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
        if decision == "clarify":
            out["clarification_prompt"] = getattr(evaluated, "clarification_prompt", "") or reason
        if decision == "answered":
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
