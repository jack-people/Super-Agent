"""Two-stage event evaluation: deterministic Fast Path plus replaceable Slow Path."""
from __future__ import annotations

from ..infrastructure import capture
from dataclasses import dataclass, replace

from ..adapters.models import HttpJsonModelGateway, parse_slow_path_output
from .. import model_management as models
from ..domain.mandates import clamp_permissions, effective_permission_ceiling
from ..ports.models import ModelGateway, SlowPathInput
from .batch_collector import BatchCollector, BatchingPolicy
from .context_builder import ThreadContextBuilder
from .intent import local_intent
from .planning import PlanningFailure, plan_with_tools


@dataclass(frozen=True)
class EventDecision:
    decision: str
    reason: str
    model: str = "rule-based-fast-slow-pipeline"
    confidence: float = 1.0
    requested_permissions: tuple[str, ...] = ()
    clarification_prompt: str = ""
    structured_plan: str = ""
    final_answer: str = ""
    subject: str = ""
    fallback_code: str = ""
    model_evaluated: bool = False
    model_calls: int = 0
    tool_calls: tuple = ()
    planning_errors: tuple = ()
    inspected: tuple = ()
    requirements: dict | None = None


class FastPathEvaluator:
    """Deterministic admission boundary. Rejections here are final and never wake an LLM."""

    def evaluate(self, event: dict, config) -> EventDecision:
        if event.get("untrusted_fork"):
            return EventDecision("rejected", "untrusted cross-repository fork event is not authorized", model="fast-path-gate")
        if event["repository"] != config.repository:
            return EventDecision("rejected", "repository is outside the authorized scope", model="fast-path-gate")
        if event["actor"] not in config.allowed_actors:
            return EventDecision("rejected", "actor is not authorized", model="fast-path-gate")
        return EventDecision("defer", "deterministic checks passed; semantic intent requires evaluation", model="fast-path-gate")


class SemanticEvaluator:
    """Deterministic Slow Path rules; also acts as safe fallback when LLM is offline."""

    def evaluate(self, event: dict, config, thread_context: dict | None = None) -> EventDecision:
        intent, _ = local_intent(event)
        requested_perms = ("workspace.read", "checks.run") if intent == "inspect" else ()
        clamped_perms = clamp_permissions(requested_perms, config)

        latest_ticket = (thread_context or {}).get("latest_ticket") if isinstance(thread_context, dict) else None
        latest_status = (latest_ticket or {}).get("status")

        # Follow-up on an active queued/running ticket continues the active thread.
        if latest_status in ("pausing", "paused") and intent in ("update", "work"):
            return EventDecision("clarify", "task paused", clarification_prompt="请先恢复任务，再补充需求。")
        if latest_status in ("queued", "running"):
            if intent in ("update", "resume", "work") or event["source"] == "github" and event["kind"] == "ci":
                return EventDecision(
                    "continued",
                    "event attached to an active Thread; available to its subscribed Worker",
                    requested_permissions=clamped_perms,
                )

        # Follow-up on a review-pending or blocked thread reopens/iterates the thread when actionable.
        if latest_status in ("ready_for_review", "blocked", "failed"):
            if intent in ("update", "resume", "work") or event.get("review_changes_requested"):
                return EventDecision(
                    "reopened",
                    f"follow-up on {latest_status} Thread triggers a continuous iteration",
                    requested_permissions=clamped_perms,
                )

        if intent in ("work", "fresh", "inspect"):
            return EventDecision(
                "inspect" if intent == "inspect" else "accepted",
                "explicit request from an authorized actor",
                requested_permissions=clamped_perms,
            )
        if event["addressed"]:
            return EventDecision(
                "clarify", "the intended action or target is unclear",
                clarification_prompt="你想查询进度、检查代码，还是修改项目？如果要续接，请在原任务话题说明目标。",
            )
        if config.auto_accept and event["kind"] in config.proactive_kinds:
            mode_note = "simulation only" if config.executor_mode == "simulation" else config.executor_mode
            return EventDecision(
                "accepted",
                f"configured proactive rule matched ({mode_note})",
                requested_permissions=clamped_perms,
            )
        return EventDecision(
            "ignored",
            "no explicit request; proactive acceptance is disabled or rule did not match",
        )


class ModelBackedSemanticEvaluator:
    """Invokes a pluggable ModelGateway with Thread context and clamps permissions deterministically."""

    def __init__(self, gateway: ModelGateway, fallback_evaluator: SemanticEvaluator | None = None):
        self.gateway = gateway
        self.fallback = fallback_evaluator or SemanticEvaluator()

    def evaluate(
        self,
        event: dict,
        config,
        thread_context: dict | None = None,
        project_memory: dict | None = None,
        session=None,
    ) -> EventDecision:
        ceiling = effective_permission_ceiling(config)
        slow_input = SlowPathInput(
            event=event,
            thread_context=thread_context,
            permission_ceiling=ceiling,
            auto_accept=config.auto_accept,
            proactive_kinds=config.proactive_kinds,
            project_memory=project_memory,
        )
        prompt_bundle = ThreadContextBuilder.build_router_prompt_bundle(
            slow_input,
            token_budget=int(getattr(config, "router_context_token_budget", 3200)),
        )
        raw_output = None
        try:
            if session is None:
                if getattr(self.gateway, "collects_batch", False) is True:
                    raw_output = self.gateway.evaluate_trigger(prompt_bundle, slow_input)
                else:
                    raw_output = capture.invoke("router", self.gateway.evaluate_trigger, prompt_bundle, slow_input)
            else:
                raw_output = plan_with_tools(self.gateway, prompt_bundle, slow_input, session)
            parsed = parse_slow_path_output(raw_output, default_model=getattr(self.gateway, "model_name", "model-gateway"))
        except PlanningFailure as exc:
            return EventDecision("answered", f"planning failed ({exc.code})", fallback_code=exc.code,
                                 final_answer=exc.message)
        except Exception as exc:
            if session and (session.audit or any(e["stage"] != "transport" for e in session.planning_errors)):
                return EventDecision("answered", "planning interrupted", fallback_code="unavailable",
                                     final_answer="规划过程异常中断，未派发任务。请稍后重试。")
            if raw_output is not None or session and isinstance(exc, (ValueError, KeyError, TypeError)):
                return EventDecision("clarify" if event["addressed"] else "ignored",
                                     "inconsistent model response", fallback_code="invalid_response", clarification_prompt="请确认要操作的任务及动作。")
            if not getattr(config, "evaluator_fallback_to_rules", True):
                return EventDecision(
                    "clarify" if event["addressed"] else "ignored",
                    f"semantic evaluation unavailable ({type(exc).__name__})", fallback_code="unavailable",
                    clarification_prompt="暂时无法判断这条消息的意图。请明确是查进度、检查代码，还是发起开发任务。",
                )
            fb = self.fallback.evaluate(event, config, thread_context=thread_context)
            if fb.decision in ("accepted", "continued", "reopened", "inspect") and (
                not event["addressed"] or local_intent(event)[0] not in ("work", "fresh", "inspect", "update")
                or event["text"].rstrip().endswith(("?", "？", "吗"))
            ):
                return EventDecision("clarify" if event["addressed"] else "ignored",
                                     "ambiguous fallback", fallback_code="ambiguous", clarification_prompt="请确认是否要执行项目操作。")
            return EventDecision(
                decision=fb.decision,
                reason=f"{fb.reason} (LLM fallback: {type(exc).__name__})",
                model=f"{fb.model}[fallback]", fallback_code="rules_fallback",
                confidence=fb.confidence,
                requested_permissions=fb.requested_permissions,
                clarification_prompt=fb.clarification_prompt,
                structured_plan=fb.structured_plan,
            )

        # Deterministic permission ceiling clamp: LLM can restrict permissions, never expand them.
        clamped_perms = clamp_permissions(parsed.requested_permissions, config)
        decision = parsed.decision
        if decision in ("continued", "reopened") and parsed.subject and parsed.subject not in event["text"]:
            return EventDecision("clarify", "unverified target", clarification_prompt="请指定要继续的任务。")
        if decision in ("answered", "progress") and not event["addressed"]:
            return EventDecision("ignored", "direct answers require an explicitly addressed request", model=parsed.model)
        if decision == "inspect":
            inspection_perms = ("workspace.read", "checks.run") if "checks.run" in parsed.requested_permissions else ("workspace.read",)
            clamped_perms = clamp_permissions(inspection_perms, config)

        clarification = parsed.clarification_prompt
        if decision == "clarify" and not clarification:
            clarification = "请补充复现步骤或期望行为，以便安全启动任务。"

        return EventDecision(
            decision=decision,
            reason=parsed.reason,
            model=parsed.model,
            confidence=parsed.confidence,
            requested_permissions=() if decision == "answered" else clamped_perms,
            clarification_prompt=clarification,
            structured_plan=parsed.structured_plan,
            final_answer=parsed.final_answer if decision == "answered" else "",
            subject=parsed.subject,
        )


class EvaluationPipeline:
    def __init__(self, fast_path=None, semantic_path=None, model_gateway: ModelGateway | None = None):
        self.fast_path = fast_path or FastPathEvaluator()
        self.rules_path = semantic_path or SemanticEvaluator()
        self.model_gateway = model_gateway
        # Shared across concurrent requests so that independent semantic evaluations
        # arriving together share one model call (see batch_collector.py).
        self.batch_collector: BatchCollector | None = None

    def batching_snapshot(self) -> dict:
        """Redacted batching counters for the status API and baseline reports."""
        collector = self.batch_collector
        if collector is None:
            return BatchCollector(policy=BatchingPolicy(enabled=False, wait_ms=0.0, max_batch=1, max_context_tokens=1000)).snapshot()
        return collector.snapshot()

    def _batched_gateway(self, gateway: ModelGateway, config) -> ModelGateway:
        policy = BatchingPolicy.from_config(config)
        if not policy.active:
            return gateway
        if self.batch_collector is None:
            self.batch_collector = BatchCollector()
        self.batch_collector.gateway = gateway
        self.batch_collector.policy = policy
        return self.batch_collector

    def evaluate(
        self,
        event,
        config,
        thread_context: dict | None = None,
        project_memory: dict | None = None,
        session=None,
    ) -> EventDecision:
        fast = self.fast_path.evaluate(event, config)
        if fast.decision != "defer":
            return fast
        if self.model_gateway is not None or getattr(config, "evaluator_mode", "rules") == "model_gateway":
            role = "tool_planner" if session is not None else "router"
            client = self.model_gateway or models.gateway(config, role, HttpJsonModelGateway)
            gateway = self._batched_gateway(client, config)
            if isinstance(gateway, BatchCollector) and self.model_gateway is None:
                gateway = gateway.bind(client, role)
            model_eval = ModelBackedSemanticEvaluator(gateway, fallback_evaluator=self.rules_path)
            proposal = model_eval.evaluate(
                event,
                config,
                thread_context=thread_context,
                project_memory=project_memory,
                session=session,
            )
            return replace(proposal, model_evaluated=True, model_calls=session.calls if session else 1,
                           tool_calls=tuple(session.audit) if session else (),
                           inspected=tuple(session.inspected) if session else (),
                           planning_errors=tuple(session.planning_errors) if session else ())
        return self.rules_path.evaluate(event, config, thread_context=thread_context)
