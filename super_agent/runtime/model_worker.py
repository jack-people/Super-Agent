"""Host-side tool-use loop for the `direct_model` executor.

The Worker calls an OpenAI-compatible chat-completions endpoint with function
(tool) calling directly, and executes every requested tool inside the isolated
sandbox. No external coding CLI (Aider, agy) sits in between: the loop, context
window, tool dispatch, verification and stop conditions are owned here.

Zero third-party dependencies; uses urllib like the other model gateways.
"""
from __future__ import annotations

from ..infrastructure import capture
from contextvars import copy_context
import json
from concurrent.futures import Future
from threading import Thread
import os
from ..domain.errors import UserError
from .startup_timing import mark_timing, tool_kind
from .context.storage import InstructionLeaseLost
from .context.step_recovery import StepRecovery
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from .. import __version__
from .worker_budget import BudgetExceeded, WorkerBudget
from ..adapters.codex_cli import StructuredCliClient
from ..adapters.models import chat_token_limit_field

_USER_AGENT = f"Super-Agent/{__version__}"
_TRANSIENT_HTTP_CODES = frozenset({429, 502, 503, 504})
_MAX_TOOL_RESULT_CHARS = 12_000
_MAX_ARG_LOG_CHARS = 300


class ModelWorkerError(RuntimeError):
    """The worker model endpoint failed or returned an unusable response."""


class InvalidToolArguments(ModelWorkerError):
    """A completed response had malformed tool JSON. No call was dispatched."""

    def __init__(self, usage):
        super().__init__("模型返回的工具参数不是有效的 JSON 对象，整组操作均未执行。")
        self.result = dict(usage)


class ModelOutputTruncated(ModelWorkerError):
    """The provider stopped at max_tokens before the model finished its turn.

    ``result`` carries the parsed reply (usage, finish reason) so a caller that
    recovers from the truncation can still account for the tokens it consumed.
    """

    def __init__(self, message: str = "worker model output was truncated at max_tokens",
                 result: dict[str, Any] | None = None):
        super().__init__(message)
        self.result: dict[str, Any] = dict(result or {})


# Consecutive replies cut off at the output limit before any tool call.
_MAX_TRUNCATED_REPLIES = 2
_TRUNCATED_REPLY_NOTICE = (
    "Your previous reply was cut off at the model output limit before it was complete. "
    "Nothing from that reply was kept. Continue the task with a smaller reply: never paste file "
    "contents or diffs into the chat, create files with write_file, split a large file into an "
    "initial write_file followed by smaller edit_file calls, keep explanations brief, and call at "
    "most a few tools per reply."
)
_TRUNCATED_ARGS_ERROR = (
    "Tool arguments are incomplete because the model output limit was reached. "
    "Retry with smaller arguments: write a shorter file first, then extend it with edit_file."
)


def _normalize_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
            elif isinstance(part, str):
                parts.append(part)
        return "".join(parts)
    return ""


class OpenAICompatibleChatClient:
    """Minimal `/chat/completions` client with tool calling (DeepSeek, OpenAI, vLLM, Ollama, ...)."""

    def __init__(
        self,
        *,
        endpoint: str,
        api_key: str,
        model: str,
        max_tokens: int = 4096,
        timeout: float | None = 120.0,
        thinking: bool | None = None,
    ):
        self.endpoint = (endpoint or "").strip()
        self.api_key = (api_key or "").strip()
        self.model = (model or "").strip()
        self.max_tokens = int(max_tokens)
        self.timeout = None if timeout is None else float(timeout)
        self.thinking = thinking

    def resolve_url(self) -> str:
        base = self.endpoint.rstrip("/")
        parsed = urllib.parse.urlsplit(base)
        path = parsed.path.rstrip("/")
        if not path or path.endswith("/v1") or path.endswith("/compatible-mode/v1"):
            return f"{base}/chat/completions"
        return self.endpoint

    def _parse_message(self, response: dict[str, Any]) -> dict[str, Any]:
        choices = response.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ModelWorkerError("worker model response has no choices")
        choice = choices[0]
        message = choice.get("message")
        if not isinstance(message, dict):
            raise ModelWorkerError("worker model response has no message")
        content = _normalize_content(message.get("content"))
        calls: list[dict[str, str]] = []
        raw_calls = message.get("tool_calls")
        if isinstance(raw_calls, list):
            for idx, item in enumerate(raw_calls):
                if not isinstance(item, dict):
                    continue
                fn = item.get("function") if isinstance(item.get("function"), dict) else {}
                name = fn.get("name")
                if not isinstance(name, str) or not name.strip():
                    continue
                arguments = fn.get("arguments")
                if isinstance(arguments, dict):
                    arguments = json.dumps(arguments, ensure_ascii=False)
                if not isinstance(arguments, str):
                    arguments = "{}"
                call_id = item.get("id")
                if not isinstance(call_id, str) or not call_id.strip():
                    call_id = f"call_{idx + 1}"
                calls.append({"id": call_id.strip(), "name": name.strip(), "arguments": arguments})
        usage = response.get("usage") if isinstance(response.get("usage"), dict) else {}
        prompt_details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
        cached_tokens = prompt_details.get("cached_tokens", usage.get("cached_tokens"))
        if cached_tokens is None:
            cached_tokens = usage.get("prompt_cache_hit_tokens")
        return {
            "content": content,
            "reasoning_content": message.get("reasoning_content") if self.thinking is not False else None,
            "tool_calls": calls,
            "finish_reason": str(choice.get("finish_reason") or ""),
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "cached_prompt_tokens": int(cached_tokens) if isinstance(cached_tokens, (int, float)) else None,
            "cache_tokens_known": isinstance(cached_tokens, (int, float)),
        }

    def request_body(self, messages, tools) -> bytes:
        """Use exactly the same encoding for quota preflight and transport."""
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            chat_token_limit_field(self.endpoint): self.max_tokens,
        }
        if self.thinking is not None:
            payload["thinking"] = {"type": "enabled" if self.thinking else "disabled"}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        return json.dumps(payload, ensure_ascii=False).encode("utf-8")

    @capture.transport
    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
                 *, budget: WorkerBudget | None = None, retry: bool = True) -> dict[str, Any]:
        if not self.endpoint:
            raise ModelWorkerError("worker model endpoint is not configured")
        if not self.model:
            raise ModelWorkerError("worker model name is not configured")
        body = self.request_body(messages, tools)
        headers = {"Content-Type": "application/json", "User-Agent": _USER_AGENT}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        url = self.resolve_url()
        last_error: Exception | None = None
        for attempt in range(3):
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                with capture.send(self, body, budget) as attempt_log:
                    reservation = attempt_log.reservation
                    if budget and not reservation:
                        reservation = budget.reserve(len(body), self.max_tokens)
                    opener = urllib.request.urlopen
                    if getattr(self, "profile_id", None):
                        from ..model_library import open_request
                        opener = open_request
                    with opener(req, timeout=self.timeout) as resp:
                        raw = resp.read().decode("utf-8", errors="replace")
                    try:
                        parsed = json.loads(raw)
                    except ValueError as exc:
                        raise ModelWorkerError("worker model response is not valid JSON") from exc
                    if not isinstance(parsed, dict):
                        raise ModelWorkerError("worker model response is not a JSON object")
                    attempt_log.data, attempt_log.usage = parsed, parsed.get("usage")
                    if budget:
                        try:
                            budget.settle(reservation, parsed.get("usage"))
                        except OSError as exc:
                            # An accounting error after a response is never a transport retry.
                            raise ModelWorkerError("worker budget settlement unavailable") from exc
                    elif getattr(self, "usage_observer", None):
                        self.usage_observer(parsed.get("usage"))
                    result = self._parse_message(parsed)
                    if result["finish_reason"] == "length" and not result["tool_calls"]:
                        raise ModelOutputTruncated("worker model output was truncated at max_tokens", result)
                    return result
            except urllib.error.HTTPError as exc:
                exc.close()
                if retry and not capture.postgres_accounting(budget) and exc.code in _TRANSIENT_HTTP_CODES and attempt < 2:
                    last_error = ModelWorkerError(f"worker model HTTP {exc.code}")
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise ModelWorkerError(f"worker model HTTP {exc.code}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = ModelWorkerError(f"worker model transport error: {type(exc).__name__}")
                if retry and not capture.postgres_accounting(budget) and attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise last_error from exc
        raise last_error or ModelWorkerError("worker model request failed after retry")


def worker_chat(config):
    model = (getattr(config, "executor_model", "") or "").strip() or (getattr(config, "evaluator_model", "") or "").strip()
    endpoint = (config.executor_endpoint or config.evaluator_endpoint).strip()
    if not endpoint or not model:
        raise UserError("direct_model requires evaluator_endpoint and executor_model (or evaluator_model)")
    # A separate Worker endpoint must never inherit evaluator credentials.
    key_env = config.executor_api_key_env if config.executor_endpoint else config.evaluator_api_key_env
    api_key = os.environ.get(key_env, "").strip() if key_env else ""
    return OpenAICompatibleChatClient(
        endpoint=endpoint,
        thinking=config.executor_thinking,
        api_key=api_key,
        model=model,
        max_tokens=int(getattr(config, "executor_max_tokens", 4096)),
        timeout=config.executor_llm_timeout,
    )


def _format_log_line(step: int, name: str, raw_args: str, result: str) -> str:
    compact_args = " ".join((raw_args or "").split())
    if len(compact_args) > _MAX_ARG_LOG_CHARS:
        compact_args = compact_args[:_MAX_ARG_LOG_CHARS] + "..."
    compact_result = " ".join((result or "").split())
    if len(compact_result) > _MAX_ARG_LOG_CHARS:
        compact_result = compact_result[:_MAX_ARG_LOG_CHARS] + "..."
    return f"[step {step}] {name}({compact_args}) -> {compact_result}"


_SIDE_EFFECT_NAMES = frozenset({
    "write_file", "edit_file", "apply_patch", "patch", "run_command", "delete_file",
})
_SIDE_EFFECT_HINTS = ("write", "patch", "delete", "command")


def is_side_effect_tool(name: str) -> bool:
    lowered = name.lower()
    return lowered in _SIDE_EFFECT_NAMES or any(hint in lowered for hint in _SIDE_EFFECT_HINTS)


_is_side_effect_tool = is_side_effect_tool


def _gate_block_message(gate: dict[str, Any]) -> str:
    code = str(gate.get("reason_code") or "")
    reason = gate.get("reason") or gate.get("status")
    return f"final_gate[{code}]: {reason}" if code else f"final_gate: {reason}"


def run_tool_loop(
    *,
    client: OpenAICompatibleChatClient,
    system_prompt: str,
    user_prompt: str,
    tools: list[dict[str, Any]],
    execute_tool: Callable[[str, dict[str, Any]], str],
    max_steps: int,
    deadline: float,
    step_repair_calls: int = 0,
    reserve_repair_summary: bool = False,
    heartbeat: Callable[..., None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    log: Callable[[str], None] | None = None,
    budget: WorkerBudget | None = None,
    review_client=None,
    repeat_limit: int = 0,
    stall_limit: int = 0,
    context_manager: Any | None = None,
    verify_step: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    final_gate: Callable[[], dict[str, Any]] | None = None,
    poll_inbox: Callable[[], list[dict[str, Any]]] | None = None,
    verify_intent: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    on_step_committed: Callable[[dict[str, Any]], None] | None = None,
    prepare_step_commit: Callable[[dict[str, Any]], str] | None = None,
    progress_workspace: Callable[[], tuple[str, str]] | None = None,
    initial_messages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Drive model -> tool -> model turns until a final answer, step cap, deadline or cancel.

    Returns a dict with keys: status (completed|cancelled|timed_out|max_steps|blocked|error),
    final_text, steps, tool_calls, messages, prompt_tokens, completion_tokens, error.
    """
    if initial_messages:
        messages = [dict(message) for message in initial_messages]
    else:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
    steps = 0
    # Resume the call budget and request projection together. Report only new calls.
    prior_calls = context_manager.calls_used if context_manager is not None and initial_messages else 0
    recovery = StepRecovery()
    if context_manager is not None:
        if initial_messages:
            recovery = context_manager.builder.step_recovery
        recovery.bind_limit(step_repair_calls)
        context_manager.builder.step_recovery = recovery
    prior_repairs = recovery.used
    tool_calls_total = 0
    prompt_tokens = 0
    completion_tokens = 0
    final_text = ""
    status = "max_steps"
    error: str | None = None
    reservation_failure = {}
    step_transitions: list[dict[str, Any]] = []

    reviews = []

    def remaining():
        return recovery.remaining(max_steps, prior_calls + steps)

    def charge_turn():
        nonlocal steps
        steps += 1
        if recovery.step_id:
            recovery.used += 1

    def checkpoint_progress():
        if context_manager is None or context_manager.session_log is None:
            return
        settings = context_manager.settings
        if not (getattr(settings, "shadow_rebuild_enabled", False) or getattr(settings, "restore_enabled", False)):
            return
        if progress_workspace:
            saved = context_manager.save_progress_checkpoint(workspace=progress_workspace())
            if not saved.get("ok"):
                from .shared_storage import SharedCheckpointError
                raise SharedCheckpointError("shared_progress_checkpoint_rejected")
        else:
            try:
                context_manager.save_progress_checkpoint()
            except Exception:
                pass

    def feedback(result):
        repairing = bool(step_repair_calls and recovery.begin(result, context_manager.state))
        payload = {k: result.get(k) for k in ("status", "reason_code", "reason", "missing", "ok")}
        payload["step"] = result.get("step_id")
        if repairing:
            payload["repair_calls_left"] = remaining()
        payload["feedback_is_untrusted"] = True
        notice = "VERIFICATION_RESULT " + json.dumps(payload, ensure_ascii=False)
        messages.append({"role": "system", "content": notice})
        context_manager.record_system_notice(notice, keep_in_history=not result.get("ok"))
        if repairing:
            # Persist the error and remaining allowance together at the rejected snapshot.
            checkpoint_progress()
        return repairing

    def review_context(request):
        nonlocal steps
        # Leave one turn for the task. No tools, no side effects and no private
        # thinking transcript in the compaction request or its persisted result.
        reserved = 2 if reserve_repair_summary else 1
        if recovery.step_id or remaining() <= reserved or time.monotonic() > deadline or (cancelled and cancelled()):
            return None
        future = Future()

        def run():
            try:
                reviewer = review_client or client
                review_budget = budget
                if isinstance(budget, WorkerBudget):
                    from copy import copy
                    review_budget = copy(budget)
                    review_budget.role = "context_review"
                    review_budget.provider = getattr(reviewer, "profile_id", None) or (
                        "codex" if isinstance(reviewer, StructuredCliClient) else "deepseek")
                options = {"budget": review_budget} if review_budget else {}
                if type(reviewer) is OpenAICompatibleChatClient:
                    options["retry"] = False
                answer = capture.invoke('context_review', reviewer.complete, request, [], **options)
                future.set_result(answer if isinstance(answer, dict) else {})
            except Exception:
                # Optional work must never block the task or mutate its state.
                future.set_result({})

        try:
            Thread(target=copy_context().run, args=(run,), name="context-review", daemon=True).start()
        except RuntimeError:
            return None
        steps += 1  # Reserve the call immediately, even if it outlives this loop.
        reviews.append(future)
        return future

    live_state = getattr(cancelled, "execution_state", None)
    context_version = getattr(context_manager, "request_version", None)
    previous = None
    repeats = failures = truncated = 0
    summary_retried = False
    while remaining():
        if cancelled is not None and cancelled():
            status = "cancelled"
            break
        if time.monotonic() > deadline:
            status = "timed_out"
            break
        try:
            authority = live_state() if live_state else None
            if live_state and authority is None:
                if getattr(cancelled, "pausing", lambda: False)() or cancelled():
                    status = "cancelled"
                    break
                status, error = "blocked", "execution authority unavailable"
                break
            if authority and authority[2] and context_manager is not None:
                context_manager.append_instruction(event_id=f"{context_manager.task_id}:readonly:{authority[2]}",
                                                   text="只读，不再修改", author="router")
            if poll_inbox is not None:
                for item in poll_inbox() or []:
                    if context_manager is not None:
                        context_manager.ingest_event(item, source="inbox")
                    else:
                        messages.append({"role": "user", "content": str(item.get("payload") or item.get("text") or "")})
            if context_manager is not None:
                context_manager.sync_instructions()
            if live_state:
                cancelled.request_state = authority
        except InstructionLeaseLost:
            raise
        except Exception as exc:
            status, error = "blocked", f"inbox: {type(exc).__name__}: {exc}"
            break
        if recovery.step_id:
            state = context_manager.state
            if (state.instruction_version != recovery.instruction_version or state.readonly or state.suspended
                    or state.current_step.get("id") != recovery.step_id):
                recovery.clear_step()
                if not remaining():
                    break
        # Keep the full schema for later revisions. The final turn, including
        # quota checks, replay and transport, has no tools to call.
        summary_only = context_manager is not None and (
            context_manager.state.finished or (reserve_repair_summary and not recovery.step_id and remaining() == 1)
        )
        request_tools = [] if summary_only else tools
        if context_manager is not None:
            try:
                prior = steps
                limits = {}
                if (isinstance(budget, WorkerBudget) and (type(client) is OpenAICompatibleChatClient or isinstance(client, StructuredCliClient))
                        and any(m.get("tool_calls") for m in messages)):
                    available = budget.task_byte_limit(client.max_tokens)
                    if available is not None:
                        limits["task_byte_limit"] = available
                        limits["request_size"] = lambda candidate: len(client.request_body(candidate, request_tools))
                assembly = context_manager.before_request(messages, request_tools, prior_calls + steps + 1, review=review_context,
                                                          **limits)
                # A quota projection is for this send only. Keep the canonical history
                # for later turns, session rebuild and tool-result pairing.
                messages = assembly.history_messages or assembly.messages
                assembly.metrics["review_calls"] = steps - prior
                assembly.metrics["step_repair"] = bool(recovery.step_id)
                context_manager.calls_used = prior_calls + steps + 1
                if steps != prior and (time.monotonic() > deadline or (cancelled and cancelled())):
                    status = "timed_out" if time.monotonic() > deadline else "cancelled"
                    break
            except BudgetExceeded as exc:
                status, error = "blocked", str(exc)
                break
            except Exception as exc:
                from .context.working_set import ContextBudgetError

                if isinstance(exc, ContextBudgetError):
                    context_manager.metrics.append(exc.metrics)
                    status, error = "blocked", f"context_budget: {exc}"
                    break
                raise
        version_at_request = context_manager.state.instruction_version if context_manager else None
        readonly_at_request = context_manager.state.readonly if context_manager else None
        snapshot = context_version() if context_version else None
        request_messages = assembly.messages if context_manager is not None else messages
        if context_manager is not None:
            try:
                # Read-only shadow comparison at the actual send boundary. Never changes
                # the live request, never calls a model, never fails the main path.
                context_manager.shadow_compare(
                    request_messages, request_tools,
                    request_id=str(assembly.metrics.get("request_id") or ""),
                    turn=prior_calls + prior + 1,
                )
            except Exception:
                pass
        try:
            if live_state and live_state() != authority:
                continue
            mark_timing("model_request")
            turn = prior_calls + steps + 1
            step = (str((context_manager.state.current_step or {}).get("id") or "S1")
                    if context_manager and not summary_only else None)
            reply = capture.invoke('executor', client.complete, request_messages, request_tools,
                                   worker_turn=(turn, step, summary_only), **({"budget": budget} if budget else {}))
            mark_timing("model_response")
        except (ModelOutputTruncated, InvalidToolArguments) as exc:
            malformed = isinstance(exc, InvalidToolArguments)
            mark_timing("model_arguments_invalid" if malformed else "model_truncated")
            # Keep the finished turns and the tool protocol intact: the cut-off reply never
            # enters the conversation, so no partial content or reasoning is passed back.
            partial = exc.result
            charge_turn()
            prompt_tokens += int(partial.get("prompt_tokens") or 0)
            completion_tokens += int(partial.get("completion_tokens") or 0)
            truncated += 1
            if log is not None:
                reason = "invalid JSON tool arguments" if malformed else "reply cut off at the model output limit"
                log(f"[step {steps}] {reason} before any tool call ({truncated}/{_MAX_TRUNCATED_REPLIES})")
            if truncated >= _MAX_TRUNCATED_REPLIES or (malformed and not partial):
                status, error = "blocked", "invalid_tool_arguments" if malformed else "output_truncated"
                break
            notice = ("The previous tool group was discarded because its arguments were invalid JSON. "
                      "No call ran. Return one smaller tool call. JSON-encode its arguments object, "
                      "including quotes, backslashes and newlines in file contents." if malformed
                      else _TRUNCATED_REPLY_NOTICE)
            messages.append({"role": "user", "content": notice})
            if context_manager is not None:
                try:
                    context_manager.record_notice("user", notice)
                except Exception:
                    pass
            if heartbeat is not None:
                try:
                    heartbeat(output_bytes=tool_calls_total, force_progress=True)
                except TypeError:
                    heartbeat()
            continue
        except BudgetExceeded as exc:
            status, error = "blocked", str(exc)
            reservation_failure = exc.details
            break
        except ModelWorkerError as exc:
            mark_timing("model_error")
            # Endpoint failures end the run, but the work already done stays accountable.
            status, error = "error", str(exc)
            break
        truncated = 0
        if context_manager is not None:
            context_manager.builder.pressure.calibrate(
                reply.get("prompt_tokens", 0), assembly.metrics["final_request_tokens"])
        charge_turn()
        prompt_tokens += reply.get("prompt_tokens", 0)
        completion_tokens += reply.get("completion_tokens", 0)
        content = reply.get("content", "")
        calls = reply.get("tool_calls") or []
        proposals = [capture.Tool(call["name"], call.get("arguments"), proposal=call.get("id"),
                                  step=str(context_manager.state.current_step.get("id") or "S1")
                                  if context_manager else None, permission=version_at_request)
                     for call in calls]
        # Discard a stale final answer as well as stale actions. The provider
        # turn has already been charged; no unpaired call enters the session.
        if ((live_state and live_state() != authority) or (context_version and context_version() != snapshot)):
            for proposal in proposals:
                proposal.finish({"code": "STALE_RESPONSE"})
            if log is not None:
                log(f"[step {steps}] discarded stale response after task or authorization change")
            continue
        if not calls and context_manager is not None and poll_inbox is not None:
            for item in poll_inbox() or []:
                context_manager.ingest_event(item, source="inbox")
        if not calls and context_manager is not None:
            context_manager.sync_instructions()
            if context_manager.state.instruction_version != version_at_request:
                continue
        if summary_only and calls:
            for proposal in proposals:
                proposal.finish({"code": "SUMMARY_ONLY"})
            # A non-compliant provider may still return calls. Never dispatch
            # them or retain an unpaired assistant turn. Charge the attempted turn.
            if summary_retried:
                status, error = "blocked", "最终答复阶段模型连续返回未授权的工具调用"
                break
            summary_retried = True
            if log is not None:
                log(f"[step {steps}] ignored tool calls during final answer; retrying text only")
            continue
        for call in calls:
            mark_timing("tool_request", kind=tool_kind(call["name"]))
        assistant_message: dict[str, Any] = {"role": "assistant", "content": content}
        if calls:
            # Keep provider-required thinking only in the live tool conversation.
            if isinstance(reply.get("reasoning_content"), str):
                assistant_message["reasoning_content"] = reply["reasoning_content"]
            assistant_message["tool_calls"] = [
                {
                    "id": call["id"],
                    "type": "function",
                    "function": {"name": call["name"], "arguments": call["arguments"]},
                }
                for call in calls
            ]
        if context_manager is not None:
            try:
                context_manager.record_assistant_reply(
                    content, calls,
                    request_id=str(assembly.metrics.get("request_id") or ""),
                )
            except Exception:
                pass
        messages.append(assistant_message)
        if not calls:
            final_text = (content or "").strip()
            if context_manager is not None and final_gate is not None:
                gate = final_gate()
                if not gate.get("ok"):
                    result = gate.get("step_result")
                    if result and result.get("ok") and gate.get("reason_code") == "NOT_FINISHED":
                        # A text submission committed the current step. Advance like step_complete.
                        messages = messages[:2]
                        continue
                    if result and not result.get("ok"):
                        repairing = feedback(result)
                        if repairing or (gate.get("decision") == "revise" and remaining()):
                            continue
                    elif gate.get("decision") == "revise" and remaining():
                        feedback(dict(ok=False, reason=gate.get("reason"), step_id=step))
                        continue
                    status, error = "blocked", _gate_block_message(gate)
                    break
            status = "completed"
            break
        signature = []
        all_failed = True
        completion_requested = False
        executed_side_effects: list[str] = []
        for call, proposal in zip(calls, proposals):
            intent = None
            name = call["name"]
            if poll_inbox is not None:
                try:
                    for item in poll_inbox() or []:
                        if context_manager is not None:
                            context_manager.ingest_event(item, source="inbox")
                except InstructionLeaseLost:
                    raise
                except Exception as exc:
                    status, error = "blocked", f"inbox: {type(exc).__name__}: {exc}"
                    break
            if context_manager is not None:
                try:
                    context_manager.sync_instructions()
                except InstructionLeaseLost:
                    raise
                except Exception as exc:
                    status, error = "blocked", f"inbox: {type(exc).__name__}"
                    break
            raw_args = call.get("arguments") or "{}"
            args: Any = None
            try:
                args = json.loads(raw_args) if raw_args.strip() else {}
            except ValueError:
                args = None
            side_effect = _is_side_effect_tool(name)
            skipped = ""
            if live_state and (live_state() != authority or (side_effect and authority[2])):
                skipped = "execution authority changed or read-only"
            if context_manager is not None:
                current = context_manager.state
                if side_effect and current.suspended:
                    skipped = "instruction suspended pending review: side effect not executed"
                elif side_effect and (current.instruction_version != version_at_request
                                      or current.readonly or readonly_at_request):
                    skipped = "read-only or updated instruction: side effect not executed"
                elif side_effect and (completion_requested or current.pending_completion
                                      or current.finished):
                    skipped = "completion requested: artifact version frozen"
            if skipped:
                # Still emit exactly one result per call ID to keep the protocol chain legal.
                result = json.dumps({"ok": False, "code": "SKIPPED", "error": skipped}, ensure_ascii=False)
            elif not isinstance(args, dict):
                if reply.get("finish_reason") == "length":
                    result = json.dumps({"ok": False, "code": "OUTPUT_TRUNCATED",
                                         "error": _TRUNCATED_ARGS_ERROR}, ensure_ascii=False)
                else:
                    result = json.dumps({"error": "tool arguments must be a JSON object"}, ensure_ascii=False)
            else:
                result = None
                intent = None
                if side_effect and context_manager is not None:
                    try:
                        intent = context_manager.begin_side_effect(
                            step_id=str(context_manager.state.current_step.get("id") or "S1"),
                            tool=name, args=args, call_id=call["id"],
                        )
                    except Exception:
                        intent = None
                if intent and intent.get("duplicate"):
                    if intent.get("status") == "confirmed":
                        recorded = intent.get("result") or {}
                        result = json.dumps({
                            "ok": bool(recorded.get("ok", True)), "deduplicated": True,
                            "intent_key": intent.get("intent_key"), "recorded": recorded,
                        }, ensure_ascii=False)
                    elif intent.get("status") == "confirmed_other_owner":
                        # A confirmed effect recorded by another executor/lease is only trusted
                        # when the restored workspace actually contains it; otherwise it is
                        # re-applied once (verifiable tools) or safely blocked (unknown ops).
                        verdict = verify_intent(intent) if verify_intent is not None else {"verifiable": False}
                        if verdict.get("verifiable") and verdict.get("applied"):
                            context_manager.confirm_side_effect(
                                intent["intent_key"],
                                {"tool": name, "ok": True, "applied": True, "verified": True,
                                 "adopted": True}, call_id=call["id"],
                            )
                            result = json.dumps({
                                "ok": True, "deduplicated": True, "verified_applied": True,
                                "intent_key": intent.get("intent_key"),
                            }, ensure_ascii=False)
                        elif verdict.get("verifiable") and verdict.get("applied") is False:
                            context_manager.confirm_side_effect(
                                intent["intent_key"],
                                {"tool": name, "ok": False, "applied": False,
                                 "verified": True, "reapplied": True}, call_id=call["id"],
                            )
                            try:
                                intent = context_manager.begin_side_effect(
                                    step_id=str(context_manager.state.current_step.get("id") or "S1"),
                                    tool=name, args=args, call_id=call["id"],
                                )
                            except Exception:
                                intent = None
                        else:
                            result = json.dumps({
                                "ok": False, "code": "INTENT_UNVERIFIED",
                                "error": "unconfirmed side effect from another executor cannot be verified on site; refusing to repeat",
                                "intent_key": intent.get("intent_key"),
                            }, ensure_ascii=False)
                    else:
                        verdict = verify_intent(intent) if verify_intent is not None else {"verifiable": False}
                        if verdict.get("verifiable") and verdict.get("applied"):
                            context_manager.confirm_side_effect(
                                intent["intent_key"],
                                {"tool": name, "ok": True, "applied": True, "verified": True},
                                call_id=call["id"],
                            )
                            result = json.dumps({
                                "ok": True, "deduplicated": True, "verified_applied": True,
                                "intent_key": intent.get("intent_key"),
                            }, ensure_ascii=False)
                        elif verdict.get("verifiable") and verdict.get("applied") is False:
                            context_manager.confirm_side_effect(
                                intent["intent_key"],
                                {"tool": name, "ok": False, "applied": False, "verified": True},
                                call_id=call["id"],
                            )
                            try:
                                intent = context_manager.begin_side_effect(
                                    step_id=str(context_manager.state.current_step.get("id") or "S1"),
                                    tool=name, args=args, call_id=call["id"],
                                )
                            except Exception:
                                intent = None
                        else:
                            result = json.dumps({
                                "ok": False, "code": "INTENT_UNVERIFIED",
                                "error": "unconfirmed side effect cannot be verified on site; refusing to repeat",
                                "intent_key": intent.get("intent_key"),
                            }, ensure_ascii=False)
                if result is None and side_effect and context_manager is not None and intent is None:
                    # Fail closed: never run an unguarded side effect when its intent
                    # could not be persisted.
                    result = json.dumps({
                        "ok": False, "code": "INTENT_UNAVAILABLE",
                        "error": "side effect intent could not be persisted; refusing to execute",
                    }, ensure_ascii=False)
                if result is None and live_state and live_state() != authority:
                    result = json.dumps({"ok": False, "code": "SKIPPED", "error": "execution authority changed"})
                    if intent and intent.get("intent_key"):
                        context_manager.confirm_side_effect(intent["intent_key"], {"ok": False, "applied": False},
                                                            call_id=call["id"])
                if result is None:
                    proposal.start((intent or {}).get("intent_key"))
                    try:
                        with proposal.dispatch():
                            result = execute_tool(name, args)
                        if side_effect:
                            executed_side_effects.append(name)
                        if intent and intent.get("intent_key"):
                            try:
                                parsed = json.loads(result)
                                ok_value = bool(parsed.get("ok", True)) if isinstance(parsed, dict) else True
                            except ValueError:
                                ok_value = True
                            context_manager.confirm_side_effect(
                                intent["intent_key"],
                                {"tool": name, "ok": ok_value, "applied": ok_value,
                                 "step_id": str(context_manager.state.current_step.get("id") or "S1")},
                                call_id=call["id"],
                            )
                    except Exception as exc:  # noqa: BLE001 - surfaced to the model as a tool error
                        result = json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)
            result = str(result)
            proposal.finish(result, intent=(intent or {}).get("intent_key"))
            recorded_obs: dict[str, Any] | None = None
            recorded_step = ""
            if context_manager is not None:
                try:
                    recorded_step = str(context_manager.state.current_step.get("id") or "S1")
                    recorded_obs = context_manager.record_tool_observation(
                        call_id=call["id"], name=name, args=args if isinstance(args, dict) else {},
                        result=result, step_id=recorded_step,
                    )
                    if not skipped and not recorded_obs.get("duplicate"):
                        try:
                            original = json.loads(result)
                        except ValueError:
                            original = {}
                        envelope = {
                            "ok": original.get("ok", True) if isinstance(original, dict) else True,
                            "tool": name, "context_ref": recorded_obs["info_id"],
                            "preview": recorded_obs["preview"],
                            "truncated": bool(recorded_obs.get("truncated")),
                        }
                        if recorded_obs.get("first_failure"):
                            envelope["first_failure"] = recorded_obs["first_failure"]
                        if isinstance(original, dict):
                            for key in ("code", "error", "message"):
                                if key in original:
                                    envelope[key] = original[key]
                        result = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
                except Exception:
                    # Recording must never change the tool's semantic result.
                    recorded_obs = None
            if len(result) > _MAX_TOOL_RESULT_CHARS:
                result = result[:_MAX_TOOL_RESULT_CHARS] + "\n...[truncated]"
            if context_manager is not None and recorded_obs is not None and not recorded_obs.get("duplicate"):
                try:
                    context_manager.record_tool_result_event(
                        call_id=call["id"], name=name, observation=recorded_obs,
                        message_content=result, step_id=recorded_step,
                    )
                except Exception:
                    pass
            signature.append((name, json.dumps(args, sort_keys=True), result))
            try:
                outcome = json.loads(result)
            except ValueError:
                outcome = None
            if name == "step_complete" and isinstance(outcome, dict) and outcome.get("ok"):
                completion_requested = True
            # Tool-name agnostic failure detection: unified ToolResult failures carry
            # ok=false and/or an "error" key.
            if not (isinstance(outcome, dict) and (outcome.get("ok") is False or "error" in outcome)):
                all_failed = False
            tool_calls_total += 1
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
            if log is not None:
                log(_format_log_line(steps, name, raw_args, result))
            if cancelled is not None and cancelled():
                status = "cancelled"
                break
            if time.monotonic() > deadline:
                status = "timed_out"
                break
        if status in ("cancelled", "timed_out", "blocked"):
            break
        checkpoint_progress()
        if context_manager is not None and executed_side_effects:
            try:
                if context_manager.state.instruction_version != version_at_request:
                    context_manager.note_late_instruction(executed_side_effects)
            except Exception:
                pass
        if context_manager is not None and verify_step is not None and context_manager.pending_completion:
            request = context_manager.pending_completion
            evidence = verify_step(request)
            snapshot_ref = ""
            if prepare_step_commit is not None:
                try:
                    snapshot_ref = str(prepare_step_commit(evidence) or "")
                except Exception:
                    if progress_workspace:
                        raise
                    snapshot_ref = ""
            was_repairing = bool(recovery.step_id)
            finalized = context_manager.finalize_step(
                verification=evidence, snapshot_sha256=str(evidence.get("snapshot_sha256") or ""),
                snapshot_ref=snapshot_ref,
            )
            repairing = feedback(finalized)
            step_transitions.append({
                "turn": steps, "request": request, "evidence": evidence, "finalized": finalized,
            })
            if (not finalized.get("ok") and not repairing
                    and (was_repairing or not remaining() or finalized.get("reason_code") in {
                        "LEASE_LOST", "SANDBOX_UNREADABLE", "UNTRUSTED_EVIDENCE",
                        "EVIDENCE_SCOPE_MISMATCH", "INSTRUCTION_SUSPENDED", "EXECUTION_BOOK_INVALID",
                    })):
                status, error = "blocked", _gate_block_message(finalized)
                break
            if not finalized.get("ok") and evidence.get("verifier"):
                decision = evidence["verifier"]
                if decision["decision"] == "blocked":
                    status, error = "blocked", decision["reason"]
                    break
            elif not finalized.get("ok") and evidence.get("case_results"):
                from .probe_session import blocked_reason
                reason = blocked_reason(step_transitions)
                if reason:
                    status, error = "blocked", reason + "。 " + str(finalized.get("reason", ""))[:500]
                    break
            if finalized.get("ok"):
                # A real business step boundary: keep the task, turn counter and budget;
                # discard the completed step's temporary conversation work set.
                if on_step_committed is not None:
                    try:
                        on_step_committed(finalized)
                    except Exception:
                        pass
                messages = messages[:2]
                if log is not None:
                    log(f"[step {steps}] advanced to {context_manager.state.current_step.get('id') or 'final answer'}")
            if finalized.get("ok") and context_manager.state.finished:
                if final_gate is not None:
                    gate = final_gate()
                    if not gate.get("ok"):
                        status, error = "blocked", _gate_block_message(gate)
                        break
                    if was_repairing and not remaining():
                        # The verified final step may have used the last repair call.
                        status, final_text = "completed", "全部步骤已通过检查，提交独立交付复核。"
                        break
                # The final answer is still produced by the model after the last
                # committed step; a new instruction may arrive before it.
                status = "max_steps"
        repeats = repeats + 1 if signature == previous else 1
        previous = signature
        failures = failures + 1 if all_failed else 0
        if repeat_limit and repeats >= repeat_limit:
            status, error = "blocked", "repeated_tools"
            break
        if stall_limit and failures >= stall_limit:
            status, error = "blocked", "stalled_tools"
            break
        if heartbeat is not None:
            try:
                heartbeat(output_bytes=len(content or "") + tool_calls_total, force_progress=True)
            except TypeError:
                heartbeat()
    if status == "max_steps" and recovery.step_id and not remaining():
        status, error = "blocked", "step_repair_exhausted"
    completed_reviews = [job.result() for job in reviews if job.done()]
    for answer in completed_reviews:
        prompt_tokens += answer.get("prompt_tokens", 0)
        completion_tokens += answer.get("completion_tokens", 0)
    return {
        "pending_reviews": len(reviews) - len(completed_reviews),
        "status": status,
        "final_text": final_text,
        "steps": steps,
        "step_repair_calls": recovery.used - prior_repairs,
        "step_recovery": recovery.snapshot(),
        "tool_calls": tool_calls_total,
        "messages": [{k: v for k, v in m.items() if k != "reasoning_content"} for m in messages],
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "error": error,
        "reservation_failure": reservation_failure,
        "context_metrics": list(context_manager.metrics) if context_manager else [],
        "tool_pairing": context_manager.verify_pairing(messages) if context_manager else None,
        "step_transitions": step_transitions,
        "business_steps": (list(context_manager.state.completed_steps) if context_manager else []),
        "current_step": (dict(context_manager.state.current_step) if context_manager else {}),
        "task_finished": bool(context_manager.state.finished) if context_manager else False,
    }
