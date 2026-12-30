"""Logical calls, physical sends and tool execution. Never hold a transaction over I/O."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
import json
from time import monotonic
from urllib.error import HTTPError, URLError
import uuid

from ..domain.clock import now
from ..model_roles import OPERATIONS
from . import journal
from .traffic import Overloaded

_CALL = ContextVar("logical_model_call", default=None)
_ATTEMPT = ContextVar("model_attempt", default=None)
_TOOL = ContextVar("tool_invocation", default=None)


class SendDeferred(Overloaded):
    """Admission failed before this logical call made any transport attempt."""


def attempt_id():
    return _ATTEMPT.get()


def _status(error):
    if error is None:
        return "succeeded"
    if isinstance(error, Overloaded) or type(error).__name__ == "BudgetExceeded":
        return "blocked"
    if isinstance(error, HTTPError):
        return "failed"
    if isinstance(error, (TimeoutError, URLError, ConnectionError, OSError)):
        return "unknown"
    if type(error).__name__ in ("CancelledError", "KeyboardInterrupt"):
        return "cancelled"
    return "failed"


@dataclass
class Call:
    scope: journal.Scope
    key: str
    event: str
    role: str
    attempt: int = 0
    last_status: str = ""


@dataclass
class Response:
    data: object = None
    usage: object = None
    status: str = ""
    reservation: str | None = None


def postgres_accounting(budget=None):
    scope = journal.current()
    return (getattr(budget, "postgres", False) is True or
            getattr(getattr(scope.store if scope else None, "budget_ledger", None), "postgres", False) is True)


def _usage(raw):
    data = raw if isinstance(raw, dict) else {}
    inputs = data.get("prompt_tokens", data.get("input_tokens", data.get("promptTokenCount")))
    outputs = data.get("completion_tokens", data.get("output_tokens", data.get("candidatesTokenCount")))
    if all(type(x) is int and 0 <= x < 2**53 for x in (inputs, outputs)):
        return inputs, outputs
    return None, None


@contextmanager
def send(client, payload, budget=None, *, request_bytes=None):
    """Open one durable attempt for this transport invocation, including compatibility retries."""
    result = Response()
    call = _CALL.get()
    if not call:
        yield result
        return
    traffic = getattr(call.scope.store, "traffic", None)
    try:
        permit = traffic.before_model(call.role) if traffic else None
    except Overloaded as exc:
        if call.attempt:
            raise
        raise SendDeferred(exc.status, exc.retry_after, model_http_status=exc.model_http_status) from None
    entered = False
    try:
        with _send(call, result, client, payload, budget, request_bytes) as response:
            entered = True
            started = monotonic()
            error = None
            try:
                yield response
            except BaseException as exc:
                error = exc
                raise
            finally:
                status = response.status or _status(error)
                if traffic and status != "blocked":
                    traffic.model_finished(permit, (monotonic() - started) * 1000, status,
                                           error.code if isinstance(error, HTTPError) else None,
                                           *_usage(response.usage))
                elif traffic:
                    traffic.cancel_trial(permit)
    finally:
        if traffic and not entered:
            traffic.cancel_trial(permit)
            traffic.count("attempt_not_started")


@contextmanager
def _send(call, result, client, payload, budget, request_bytes):
    scope = call.scope
    accounting = getattr(scope.store, "budget_ledger", None)
    pooled = getattr(accounting, "postgres", False) is True
    if budget and (pooled or getattr(budget, "postgres", False) is True):
        if not pooled or budget.ledger is not accounting or (scope.task and scope.task != budget.task_id):
            raise RuntimeError("Mismatched model budget scope")
    key = uuid.uuid4().hex
    call.attempt += 1
    provider = getattr(client, "profile_id", None) or getattr(client, "provider", "openai_compatible")
    model = getattr(client, "model_name", None) or getattr(client, "model", None)
    if isinstance(payload, bytes):
        request_bytes = len(payload)
        payload = json.loads(payload)
    observer = getattr(client, "usage_observer", None) or getattr(client, "observe", None)
    ledger = "charge" if budget else "activity" if pooled or (observer and scope.channel != "batch") else None
    reconciliation = "pending" if ledger else "unlinked"
    if not pooled and ledger == "activity" and not (scope.task or getattr(observer, "journal_task", None)):
        reconciliation = "unassigned"
    if pooled and request_bytes is None:
        request_bytes = len(json.dumps(payload, default=str).encode())
    with (scope.store.independent_tx() if pooled else scope.store.tx()) as db:
        from .execution_lease import require
        require(db)
        if scope.channel == "memory":
            from .memory_feed import check_send
            check_send(db, scope)
        event, ref = scope.event(db, "attempt.started", key, payload, parent=call.event, relation="attempt")
        db.execute(
            "INSERT INTO model_call_attempts(attempt_id,call_id,attempt_no,provider,model_version,status,"
            "started_at,input_manifest_ref,usage_ref) VALUES(?,?,?,?,?,'started',?,?,?)",
            (key, call.key, call.attempt, journal.label(provider), journal.label(model), now(), ref, key))
        db.execute("INSERT INTO model_usage(attempt_id,ledger,reconciliation) VALUES(?,?,?)",
                   (key, ledger, reconciliation))
        if call.attempt == 1:
            db.execute("UPDATE model_calls SET input_manifest_ref=? WHERE call_id=?", (ref, call.key))
        if pooled:
            db.execute("UPDATE model_usage SET budget_ledger_id=? WHERE attempt_id=?", (accounting.id, key))
            if budget:
                maximum = getattr(client, "max_tokens", None)
                if type(maximum) is not int:
                    maximum = budget.config.executor_max_tokens
                result.reservation = budget.reserve_in(db, request_bytes, maximum, key, call.key, scope.trace)
            else:
                source = getattr(observer, "journal_provider", None) or provider
                output_limit = getattr(client, "max_tokens", None)
                if type(output_limit) is not int or output_limit <= 0:
                    output_limit = accounting.config.evaluator_max_tokens
                accounting.begin_activity(db, key, call.key, call.role, journal.label(source), scope,
                                          request_bytes + 256 + output_limit)
    token = _ATTEMPT.set(key)
    started = monotonic()
    error = None
    try:
        yield result
    except BaseException as exc:
        error = exc
        raise
    finally:
        _ATTEMPT.reset(token)
        elapsed = int((monotonic() - started)*1000)
        call.last_status = result.status or _status(error)
        inputs, outputs = _usage(result.usage)

        def record_usage(db):
            if pooled:
                # Keep the same lock order as settlement and the recovery scan.
                db.execute("SELECT 1 FROM budget_entries WHERE ledger_id=? AND attempt_id=? FOR UPDATE",
                           (accounting.id, key))
            db.execute("UPDATE model_call_attempts SET status=?,finished_at=?,elapsed_ms=? WHERE attempt_id=?",
                       (call.last_status, now(), elapsed, key))
            db.execute("UPDATE model_usage SET input_tokens=?,output_tokens=? WHERE attempt_id=? AND input_tokens IS NULL",
                       (inputs, outputs, key))
            if pooled:
                usage = result.usage if isinstance(result.usage, dict) else {}
                accounting.finish_attempt(db, key, inputs, outputs,
                                          usage.get("total_tokens", usage.get("totalTokenCount")))

        def finish(db):
            if not pooled:
                record_usage(db)
            _, ref = scope.event(db, "attempt." + call.last_status, key,
                                 {"response": result.data, "error_type": type(error).__name__ if error else None,
                                  "http_status": error.code if isinstance(error, HTTPError) else None},
                                 parent=event)
            db.execute("UPDATE model_call_attempts SET output_ref=? WHERE attempt_id=?", (ref, key))
        if pooled:
            journal.after(scope, record_usage)
        journal.after(scope, finish)


def invoke(role, method, *args, members=None, operation=None, worker_turn=None, **kwargs):
    """One call per operation. A merged request has a private parent and per-member views."""
    scope = journal.current()
    if not scope:
        return method(*args, **kwargs)
    key = uuid.uuid4().hex
    if members:
        scope = journal.Scope(scope.store, key, "batch")
    method_name = getattr(method, "__name__", "invoke")
    _, group, default_operation = OPERATIONS.get(role, ("", role, method_name))
    operation = operation or default_operation
    if role == "planner" and operation == "analyze_requirements":
        from ..model_management import current
        session = current()
        if session and session.follows_worker():
            group = "worker"
    with scope.store.tx() as db:
        metadata = {"role": role, "model_role": group, "operation": operation}
        if worker_turn is not None:
            metadata.update(turn=worker_turn[0], step_id=worker_turn[1], summary_only=worker_turn[2])
        event, _ = scope.event(db, "model.started", key, metadata)
        db.execute("INSERT INTO model_calls(call_id,interaction_id,model_role,operation,legacy_role,"
                   "template_version,status) VALUES(?,?,?,?,?,'manifest-v1','started')",
                   (key, event, group, operation, role))
        for member in members or ():
            member.parent, _ = member.scope.event(db, "batch.input", key + member.event_id,
                                                   member.payload, parent=event, relation="member",
                                                   fragment=member.event_id)
    if role in ("executor", "tool_planner", "router"):
        scope.last_call = key
    call = Call(scope, key, event, role)
    token = _CALL.set(call)
    output = error = None
    try:
        if getattr(method, "_records_transport", False) is True:
            output = method(*args, **kwargs)
        else:
            # Injected gateways expose a single invocation. Never serialize their Python objects.
            client = getattr(method, "__self__", None)
            visible = args[:1] if method_name == "evaluate_trigger" else args
            budget = kwargs.get("budget")
            if getattr(budget, "postgres", False) is not True:
                budget = None
            with send(client, {"input": visible, "max_tokens": kwargs.get("max_tokens")}, budget) as response:
                output = response.data = method(*args, **kwargs)
                if isinstance(output, dict):
                    response.usage = output.get("usage", output)
                    if budget and response.reservation and _usage(response.usage)[0]:
                        budget.settle(response.reservation, response.usage)
        return output
    except BaseException as exc:
        error = exc
        raise
    finally:
        _CALL.reset(token)
        status = _status(error)
        if error and call.last_status in ("unknown", "cancelled", "blocked"):
            status = call.last_status

        def finish(db):
            details = {"role": role, "output": output, "error_type": type(error).__name__ if error else None}
            if isinstance(error, Overloaded):
                details.update(retry_after=error.retry_after, previous_http_status=error.model_http_status)
            _, ref = scope.event(db, "model." + status, key, details, parent=event)
            db.execute("UPDATE model_calls SET status=?,output_ref=? WHERE call_id=?", (status, ref, key))
        journal.after(scope, finish)


def transport(method):
    @wraps(method)
    def wrapped(client, *args, **kwargs):
        if _CALL.get():
            return method(client, *args, **kwargs)
        observer = getattr(client, "usage_observer", None) or getattr(client, "observe", None)
        budget = kwargs.get("budget")
        role = getattr(observer, "journal_role", None) or getattr(budget, "role", None)
        if not journal.current():
            ledger = getattr(budget, "ledger", None) or getattr(observer, "budget_ledger", None)
            if getattr(ledger, "postgres", False) is not True:
                return method(client, *args, **kwargs)
            task = getattr(budget, "task_id", None) or getattr(observer, "journal_task", None)
            with journal.bind(journal.Scope(ledger.store, uuid.uuid4().hex, "internal", task=task)):
                return invoke(role or "executor", wrapped.__get__(client), *args, **kwargs)
        return invoke(role or ("executor" if method.__name__ == "complete" else "router"),
                      wrapped.__get__(client), *args, **kwargs)
    wrapped._records_transport = True
    return wrapped


def batch_result(member):
    if member.scope and member.parent:
        journal.after(member.scope, lambda db: member.scope.event(
            db, "batch.failed" if member.error else "batch.result", member.parent,
            {"result": member.result}, parent=member.parent))


class Tool:
    def __init__(self, name, arguments, *, proposal=None, step=None, permission=None, model=True):
        self.scope = journal.current()
        self.started = False
        if not self.scope:
            return
        self.key = uuid.uuid4().hex
        with self.scope.store.tx() as db:
            self.event, ref = self.scope.event(db, "tool.proposed", self.key,
                                               {"name": name, "arguments": arguments, "proposal": proposal})
            db.execute("INSERT INTO tool_calls(tool_call_id,interaction_id,call_id,tool_name,args_ref,"
                       "permission_version,step_id,status) VALUES(?,?,?,?,?,?,?,'proposed')",
                       (self.key, self.event, self.scope.last_call if model else None, journal.label(name),
                        ref, str(permission) if permission is not None else None, step))

    def start(self, intent=None):
        if self.scope:
            with self.scope.store.tx() as db:
                from .execution_lease import require
                require(db)
                self.scope.event(db, "tool.started", self.key, parent=self.event, relation="execution")
                db.execute("UPDATE tool_calls SET status='started',intent_ref=? WHERE tool_call_id=?",
                           (intent, self.key))
        self.started = True

    @contextmanager
    def dispatch(self):
        token = _TOOL.set(self)
        try:
            yield
        finally:
            _TOOL.reset(token)

    def finish(self, value, status=None, *, intent=None, snapshot=None, artifact=None):
        if not self.scope:
            return
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (ValueError, RecursionError):
                pass
        details = value if isinstance(value, dict) else {}
        if status is None:
            if not self.started:
                status = "deduplicated" if details.get("deduplicated") else "blocked"
            elif details.get("code") in ("SKIPPED", "PERMISSION_DENIED", "PATH_NOT_ALLOWED",
                                          "INVALID_ARGUMENTS", "TOOL_NOT_FOUND"):
                status = "blocked"
            elif details.get("code") == "TIMEOUT":
                status = "unknown"
            elif details.get("code") == "CANCELLED":
                status = "cancelled"
            elif details.get("error") or details.get("ok") is False or details.get("exit_code"):
                status = "failed"
            else:
                status = "succeeded"

        snapshot = snapshot or journal.label(details.get("snapshot_id")) or None
        artifact = artifact or journal.label(details.get("artifact_id")) or None

        def write(db):
            _, ref = self.scope.event(db, "tool." + status, self.key, {"result": value}, parent=self.event)
            db.execute("UPDATE tool_calls SET status=?,result_ref=?,intent_ref=COALESCE(intent_ref,?),"
                       "snapshot_ref=?,artifact_ref=? WHERE tool_call_id=?",
                       (status, ref, intent, snapshot, artifact, self.key))
        journal.after(self.scope, write)


def authorized(name, arguments, permissions):
    """The registry may retry one proposal after rebuilding a lost sandbox."""
    tool = _TOOL.get()
    if not tool or not tool.scope:
        return None
    with tool.scope.store.tx() as db:
        from .execution_lease import require
        require(db)
        event, _ = tool.scope.event(db, "tool.authorized", uuid.uuid4().hex, {
            "tool": name, "arguments": arguments, "permissions": sorted(permissions or ()),
        }, parent=tool.event, relation="dispatch")
    return event


def returned(event, result):
    tool = _TOOL.get()
    if event and tool:
        journal.after(tool.scope, lambda db: tool.scope.event(
            db, "tool.returned", event, {"ok": result.ok, "code": result.code, "data": result.data,
                                         "duration_ms": result.duration_ms, "artifact_id": result.artifact_id},
            parent=event))
