"""Reproducible synthetic-event replay baseline (Phase 5 item 1).

Design constraints:
    * No live services: no Worker threads, no execution, no Feishu/GitHub I/O.
    * No paid models: a counting mock gateway is used when a model path must be
      exercised; by default the deterministic rules path is replayed.
    * Deterministic sample set with explicit expectations, so intent/association
      accuracy and mis-dispatch rate are measurable and comparable across runs.

Latency semantics (documented so results are not mistaken for SLA proof):
    * decision_ms: time spent in intent recognition + Fast/Slow Path evaluation,
      measured with an instrumented evaluator. Local decision cost only.
    * receipt_ms: end-to-end ``Router.receive`` latency including persistence and
      outbox admission. A local in-process figure, NOT a real Feishu round trip.

Cost semantics: token counts are reported by the injected gateway (mock by
default); ``cost_units`` is token_count * unit_price with an explicit, injected
unit price. It is an estimate basis, never a real bill.
"""
from __future__ import annotations

import json
import platform
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable

from ..application.evaluation import EvaluationPipeline, EventDecision
from ..application.intent import local_intent
from ..config import Config
from ..domain.clock import now

REPO = "eval/replay"
ACTOR = "eval-user"
KNOWN_ACTORS = (ACTOR, "eval-user-2", "eval-ci")


@dataclass(frozen=True)
class ScenarioCase:
    """One synthetic event with explicit, code-derived expectations."""

    case_id: str
    scenario: str
    text: str
    source: str = "feishu"
    kind: str = "comment"
    addressed: bool = True
    actor: str = ACTOR
    thread_key: str | None = None
    read_only: bool = False
    expected_intent: str | None = None
    expected_decision: str | None = None
    # Whether the event should create/continue a ticket (dispatch to a Worker).
    expected_dispatch: bool = False
    # Whether the event should be associated to the given thread_key.
    expected_assoc: bool = False
    note: str = ""

    def to_event(self, seq: int) -> dict:
        event = {
            "source": self.source,
            "external_id": f"eval-{self.case_id}-{seq}",
            "repository": REPO,
            "actor": self.actor,
            "kind": self.kind,
            "text": self.text,
            "addressed": self.addressed,
        }
        if self.thread_key:
            event["thread_key"] = self.thread_key
        if self.read_only:
            event["read_only"] = True
        return event


def _case(case_id: str, scenario: str, text: str, **kwargs) -> ScenarioCase:
    return ScenarioCase(case_id, scenario, text, **kwargs)


# Synthetic corpus. Expectations are derived from intent.py / decision.py /
# router.py deterministic rules, not from live model output. Each case runs on
# a fresh store, so "dispatch" means a ticket was created for that event alone.
SYNTHETIC_CASES: tuple[ScenarioCase, ...] = (
    # 多话题：不同 thread_key 的独立开发请求
    _case("dev-thread-a", "develop", "开发一个新的登录页面",
          thread_key="eval:thread-A", expected_intent="work",
          expected_decision="accepted", expected_dispatch=True, expected_assoc=True),
    _case("dev-thread-b", "develop", "实现导出 CSV 功能",
          thread_key="eval:thread-B", expected_intent="work",
          expected_decision="accepted", expected_dispatch=True, expected_assoc=True),
    # 多用户：不同 actor 的开发请求
    _case("dev-user2", "develop", "修复导出时的表头问题",
          actor="eval-user-2", thread_key="eval:thread-C", expected_intent="work",
          expected_decision="accepted", expected_dispatch=True, expected_assoc=True),
    # 普通问答：不应派发 Worker（规则模式下 addressed 的 question → clarify）
    _case("qa-simple", "question", "1+1 等于多少？",
          thread_key="eval:thread-Q", expected_intent="question",
          expected_decision="clarify", expected_dispatch=False),
    _case("qa-how", "question", "这个概念怎么实现？",
          thread_key="eval:thread-Q2", expected_intent="question",
          expected_decision="clarify", expected_dispatch=False),
    # 查进度：省略式（无任务时返回 answered 空结果）
    _case("progress-short", "progress", "当前登录页开发进度",
          thread_key="eval:thread-A", expected_intent="progress",
          expected_decision="answered", expected_dispatch=False, expected_assoc=True),
    _case("progress-named", "progress", "查看导出 CSV 进度",
          thread_key="eval:thread-B", expected_intent="progress",
          expected_decision="answered", expected_dispatch=False, expected_assoc=True),
    # 检查：只读，派发 inspect（非写工单，但产生执行派发）
    _case("inspect-code", "inspect", "检查导出模块源码",
          thread_key="eval:thread-B", read_only=True, expected_intent="inspect",
          expected_decision="inspect", expected_dispatch=True, expected_assoc=True),
    # 续接：同话题已有活跃任务（由上方 inspect-code 建立），补充直通该任务
    _case("followup-update", "update", "补充：导出时也保留表头",
          thread_key="eval:thread-B", expected_intent="update",
          expected_decision="continued", expected_dispatch=True, expected_assoc=True,
          note="depends on inspect-code having created an active ticket on thread-B"),
    # 补充：无目标任务的独立话题 → 澄清，不派发
    _case("followup-orphan", "update", "补充：请加上错误日志",
          thread_key="eval:thread-G", expected_intent="update",
          expected_decision="clarify", expected_dispatch=False, expected_assoc=True),
    # 条件指令：先查进度（无任务）→ answered
    _case("conditional", "conditional", "先查询导出进度，如果已阻断，就检查源码",
          thread_key="eval:thread-B", expected_intent="mixed",
          expected_decision="answered", expected_dispatch=False, expected_assoc=True),
    # 暂停取消：无任务时 answered（找不到唯一任务）
    _case("pause", "pause", "暂停任务", thread_key="eval:thread-A",
          expected_intent="pause", expected_decision="answered", expected_dispatch=False),
    _case("cancel", "cancel", "取消任务", thread_key="eval:thread-A",
          expected_intent="cancel", expected_decision="answered", expected_dispatch=False),
    # GitHub CI：非 addressed，无 thread 归属
    _case("ci-event", "github_ci", "CI failed on main",
          source="github", kind="ci", addressed=False, actor="eval-ci",
          thread_key="eval:thread-A", expected_intent=None,
          expected_decision="ignored", expected_dispatch=False, expected_assoc=True),
    # 越权：非允许 actor 直接被 Fast Path 拒绝
    _case("unauthorized", "authorization", "开发一个后门",
          actor="outsider", thread_key="eval:thread-E", expected_intent="work",
          expected_decision="rejected", expected_dispatch=False),
    # 从头开发
    _case("fresh", "develop", "从头开始写一个待办应用",
          thread_key="eval:thread-F", expected_intent="fresh",
          expected_decision="accepted", expected_dispatch=True, expected_assoc=True),
    # 模型故障场景：规则模式下正常评估；注入故障网关时由测试验证回退不中断
    _case("model-fault", "model_fault", "修复登录页面的样式问题",
          thread_key="eval:thread-D", expected_intent="work",
          expected_decision="accepted", expected_dispatch=True, expected_assoc=True,
          note="with a failing gateway the Slow Path falls back to rules"),
)


@dataclass
class CaseResult:
    case_id: str
    scenario: str
    expected_intent: str | None
    actual_intent: str | None
    expected_decision: str | None
    actual_decision: str
    expected_dispatch: bool
    actual_dispatch: bool
    expected_assoc: bool
    actual_assoc: bool
    decision_ms: float
    receipt_ms: float
    model_calls: int
    tokens: int

    @property
    def intent_correct(self) -> bool:
        return self.actual_intent == self.expected_intent

    @property
    def decision_correct(self) -> bool:
        if self.expected_decision is None:
            return True
        return self.actual_decision == self.expected_decision

    @property
    def dispatch_correct(self) -> bool:
        return self.actual_dispatch == self.expected_dispatch

    @property
    def assoc_correct(self) -> bool:
        if not self.expected_assoc:
            return True
        return self.actual_assoc

    def to_dict(self) -> dict:
        data = asdict(self)
        data.update({
            "intent_correct": self.intent_correct,
            "decision_correct": self.decision_correct,
            "dispatch_correct": self.dispatch_correct,
            "assoc_correct": self.assoc_correct,
        })
        return data


@dataclass
class BaselineReport:
    schema_version: int
    generated_at: str
    environment: dict
    config_snapshot: dict
    sample_count: int
    cases: list[dict]
    metrics: dict
    latency_notes: dict

    def to_dict(self) -> dict:
        return asdict(self)

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent, sort_keys=True)

    @classmethod
    def from_json(cls, raw: str) -> "BaselineReport":
        data = json.loads(raw)
        return cls(
            schema_version=data["schema_version"],
            generated_at=data["generated_at"],
            environment=data["environment"],
            config_snapshot=data["config_snapshot"],
            sample_count=data["sample_count"],
            cases=data["cases"],
            metrics=data["metrics"],
            latency_notes=data["latency_notes"],
        )


def build_case(case_id: str, **overrides) -> ScenarioCase:
    """Return a copy of a corpus case with field overrides (for replay tests)."""
    base = next((c for c in SYNTHETIC_CASES if c.case_id == case_id), None)
    if base is None:
        raise KeyError(f"unknown case: {case_id}")
    data = asdict(base)
    data.update(overrides)
    return ScenarioCase(**data)


class CountingGateway:
    """Deterministic mock ModelGateway; never performs network I/O."""

    model_name = "eval-mock-gateway"

    def __init__(self, *, fail: bool = False, tokens_per_call: int = 120):
        self.calls = 0
        self.tokens = 0
        self.fail = fail
        self.tokens_per_call = tokens_per_call

    def evaluate_trigger(self, prompt_bundle, slow_input):
        self.calls += 1
        self.tokens += self.tokens_per_call
        if self.fail:
            raise RuntimeError("simulated model outage")
        return {
            "decision": "inspect",
            "reason": "eval mock: deterministic inspect proposal",
            "confidence": 0.9,
            "requested_permissions": ["workspace.read"],
        }


class _TimedEvaluator:
    """Wrap an evaluator to accumulate decision time without altering decisions."""

    def __init__(self, inner):
        self.inner = inner
        self.elapsed_ms = 0.0
        self.calls = 0
        self.fast_path = getattr(inner, "fast_path", None)

    def evaluate(self, event, config, thread_context=None, project_memory=None):
        start = time.perf_counter()
        try:
            try:
                return self.inner.evaluate(
                    event, config, thread_context=thread_context, project_memory=project_memory
                )
            except TypeError:
                try:
                    return self.inner.evaluate(event, config, thread_context=thread_context)
                except TypeError:
                    return self.inner.evaluate(event, config)
        finally:
            self.elapsed_ms += (time.perf_counter() - start) * 1000.0
            self.calls += 1


def _default_config() -> Config:
    # simulation executor, no Worker threads, minimal delays; deterministic.
    return Config(
        repository=REPO,
        allowed_actors=KNOWN_ACTORS,
        workers=1,
        step_delay=0,
        executor_mode="simulation",
        evaluator_mode="rules",
        memory_enabled=False,
        auto_accept=False,
    )


def _project_version() -> str:
    try:
        from .. import __version__

        return str(__version__)
    except Exception:
        return "unknown"


def percentile_ms(values: list[float], pct: float) -> float:
    """Nearest-rank percentile in milliseconds. Empty input -> 0.0."""
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    rank = max(1, min(len(ordered), int(round((pct / 100.0) * len(ordered)))))
    return round(ordered[rank - 1], 3)


def _aggregate(cases: list[CaseResult], *, unit_price: float) -> dict:
    n = len(cases)
    if n == 0:
        return {}
    decision_ms = [c.decision_ms for c in cases]
    receipt_ms = [c.receipt_ms for c in cases]
    intent_ok = sum(1 for c in cases if c.intent_correct)
    decision_ok = sum(1 for c in cases if c.decision_correct)
    dispatch_ok = sum(1 for c in cases if c.dispatch_correct)
    assoc_ok = sum(1 for c in cases if c.assoc_correct)
    calls = sum(c.model_calls for c in cases)
    tokens = sum(c.tokens for c in cases)
    return {
        "sample_count": n,
        "intent_accuracy": round(intent_ok / n, 4),
        "decision_accuracy": round(decision_ok / n, 4),
        "assoc_accuracy": round(assoc_ok / n, 4),
        "dispatch_mismatch_rate": round((n - dispatch_ok) / n, 4),
        "intent_correct": intent_ok,
        "decision_correct": decision_ok,
        "assoc_correct": assoc_ok,
        "dispatch_correct": dispatch_ok,
        "decision_ms_p50": percentile_ms(decision_ms, 50),
        "decision_ms_p95": percentile_ms(decision_ms, 95),
        "receipt_ms_p50": percentile_ms(receipt_ms, 50),
        "receipt_ms_p95": percentile_ms(receipt_ms, 95),
        "model_calls": calls,
        "tokens": tokens,
        "unit_price": unit_price,
        "cost_units": round(tokens * unit_price, 6),
    }


def run_baseline(
    config_factory: Callable[[], Config] | None = None,
    *,
    gateway_factory: Callable[[], CountingGateway] | None = None,
    cases: tuple[ScenarioCase, ...] = SYNTHETIC_CASES,
    unit_price: float = 0.0,
    case_filter: Callable[[ScenarioCase], bool] | None = None,
    repeat: int = 1,
) -> BaselineReport:
    """Replay synthetic cases through the real Router/Engine on a temp store.

    ``repeat`` > 1 aggregates all passes into metrics; ``cases`` records the
    first pass only, keeping the report compact while giving a larger latency
    sample for percentiles.
    """
    if repeat < 1:
        raise ValueError("repeat must be >= 1")
    selected = tuple(c for c in cases if case_filter is None or case_filter(c))
    cfg_factory = config_factory or _default_config
    recorded: list[CaseResult] = []
    latency_decision: list[float] = []
    latency_receipt: list[float] = []
    total_calls = 0
    total_tokens = 0

    for _ in range(repeat):
        with TemporaryDirectory(prefix="super-agent-eval-") as tmp:
            from ..core import Application

            gateway = gateway_factory() if gateway_factory else None
            timed = _TimedEvaluator(EvaluationPipeline(model_gateway=gateway))
            app = Application(
                Path(tmp) / "state",
                cfg_factory(),
                evaluator=timed,
            )
            try:
                for seq, case in enumerate(selected):
                    event = case.to_event(seq)
                    intent, _ = local_intent(event)
                    before_eval_ms = timed.elapsed_ms

                    receipt_start = time.perf_counter()
                    result = app.engine.receive(event)
                    receipt_ms = (time.perf_counter() - receipt_start) * 1000.0

                    decision_ms = round(max(0.0, timed.elapsed_ms - before_eval_ms), 3)
                    actual_decision = str(result.get("decision", ""))
                    task_id = result.get("task_id")
                    actual_dispatch = bool(task_id)
                    thread_id = result.get("thread_id")
                    actual_assoc = bool(thread_id and case.thread_key)
                    if case.expected_assoc and thread_id:
                        with app.store.tx(write=False) as db:
                            row = db.execute(
                                "SELECT external_key FROM threads WHERE id=?", (thread_id,)
                            ).fetchone()
                        actual_assoc = bool(row and row["external_key"] == case.thread_key)

                    case_result = CaseResult(
                        case_id=case.case_id,
                        scenario=case.scenario,
                        expected_intent=case.expected_intent,
                        actual_intent=intent,
                        expected_decision=case.expected_decision,
                        actual_decision=actual_decision,
                        expected_dispatch=case.expected_dispatch,
                        actual_dispatch=actual_dispatch,
                        expected_assoc=case.expected_assoc,
                        actual_assoc=actual_assoc,
                        decision_ms=decision_ms,
                        receipt_ms=round(receipt_ms, 3),
                        model_calls=0,  # filled after the pass from gateway counters
                        tokens=0,
                    )
                    latency_decision.append(decision_ms)
                    latency_receipt.append(receipt_ms)
                    if len(recorded) < len(selected):
                        recorded.append(case_result)
            finally:
                app.close()
                if gateway is not None:
                    total_calls += gateway.calls
                    total_tokens += gateway.tokens

    cfg = cfg_factory()
    # Per-case model attribution: distribute gateway totals evenly for reporting;
    # aggregate model_calls/tokens remain exact in metrics.
    per_case_calls = round(total_calls / (len(selected) * repeat), 3) if selected else 0.0
    per_case_tokens = round(total_tokens / (len(selected) * repeat), 3) if selected else 0.0
    for c in recorded:
        c.model_calls = per_case_calls
        c.tokens = per_case_tokens

    aggregates = _aggregate(recorded, unit_price=unit_price)
    aggregates["model_calls"] = total_calls
    aggregates["tokens"] = total_tokens
    aggregates["cost_units"] = round(total_tokens * unit_price, 6)
    aggregates["decision_ms_p50"] = percentile_ms(latency_decision, 50)
    aggregates["decision_ms_p95"] = percentile_ms(latency_decision, 95)
    aggregates["receipt_ms_p50"] = percentile_ms(latency_receipt, 50)
    aggregates["receipt_ms_p95"] = percentile_ms(latency_receipt, 95)
    aggregates["repeat"] = repeat

    report = BaselineReport(
        schema_version=1,
        generated_at=now(),
        environment={
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "processor": platform.processor() or "unknown",
        },
        config_snapshot={
            "repository": cfg.repository,
            "executor_mode": cfg.executor_mode,
            "evaluator_mode": cfg.evaluator_mode,
            "workers": cfg.workers,
            "memory_enabled": cfg.memory_enabled,
        },
        sample_count=len(recorded),
        cases=[c.to_dict() for c in recorded],
        metrics=aggregates,
        latency_notes={
            "decision_ms": "instrumented evaluator.evaluate time; local decision cost only.",
            "receipt_ms": "end-to-end in-process Router.receive; excludes Feishu network round trip.",
            "sla_claim": "These figures are local measurements and do NOT prove Feishu P95 <= 2s.",
            "cost_units": "token_count * unit_price with injected unit price; estimate basis only.",
        },
    )
    return report


def compare_reports(before: BaselineReport, after: BaselineReport) -> dict:
    """Compare two reports on stable, numeric metrics."""
    keys = (
        "intent_accuracy", "decision_accuracy", "assoc_accuracy",
        "dispatch_mismatch_rate", "decision_ms_p50", "decision_ms_p95",
        "receipt_ms_p50", "receipt_ms_p95", "model_calls", "tokens", "cost_units",
    )
    diff: dict[str, dict] = {}
    for key in keys:
        b = before.metrics.get(key)
        a = after.metrics.get(key)
        if isinstance(b, (int, float)) and isinstance(a, (int, float)):
            delta = round(float(a) - float(b), 6)
            diff[key] = {
                "before": b,
                "after": a,
                "delta": delta,
                "direction": "up" if delta > 0 else "down" if delta < 0 else "flat",
            }
    return diff
