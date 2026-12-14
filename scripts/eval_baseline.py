#!/usr/bin/env python3
"""Run the Phase 5 synthetic-event baseline and print/compare reports.

Examples:
    python scripts/eval_baseline.py
    python scripts/eval_baseline.py --output baseline.json --repeat 5
    python scripts/eval_baseline.py --compare baseline.json
    python scripts/eval_baseline.py --model-path --unit-price 0.001 --output model.json

No live services, real credentials or paid model calls are used. The model
path, when selected, uses a deterministic in-process mock gateway.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Allow invocation from any working directory without prior install.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from super_agent.config import Config
from super_agent.evaluation import (
    BaselineReport,
    compare_reports,
    run_baseline,
    run_batching_experiment,
    run_batching_wiring_experiment,
    run_fanout_experiment,
    run_recall_experiment,
    run_concurrency_experiment,
)
from super_agent.evaluation.baseline import CountingGateway

REPO = "eval/replay"
ACTORS = ("eval-user", "eval-user-2", "eval-ci")


def _config(model_path: bool) -> Config:
    return Config(
        repository=REPO,
        allowed_actors=ACTORS,
        workers=1,
        step_delay=0,
        executor_mode="simulation",
        evaluator_mode="model_gateway" if model_path else "rules",
        evaluator_fallback_to_rules=True,
        memory_enabled=False,
        auto_accept=False,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the synthetic-event evaluation baseline.")
    parser.add_argument("--output", help="Write the JSON report to this path (default: stdout).")
    parser.add_argument("--compare", help="Path to a prior baseline JSON to compare against.")
    parser.add_argument("--repeat", type=int, default=1, help="Replay passes (default: 1).")
    parser.add_argument("--model-path", action="store_true", help="Exercise the Slow Path with a counting mock gateway.")
    parser.add_argument("--unit-price", type=float, default=0.0, help="Cost per token for the estimate basis.")
    parser.add_argument("--case", action="append", dest="cases", help="Limit to a case_id (repeatable).")
    parser.add_argument("--batching", action="store_true", help="Report Slow-Path batching call savings instead of a replay baseline.")
    parser.add_argument("--batching-wiring", action="store_true", help="Compare the wired Slow Path with batching off vs on (calls and latency).")
    parser.add_argument("--fanout", action="store_true", help="Report many-to-many subscription fan-out invariants.")
    parser.add_argument("--recall", action="store_true", help="Report bounded chain-of-recall behavior.")
    parser.add_argument("--concurrency", action="store_true", help="Report simulated single vs multi-Worker concurrency comparison.")
    parser.add_argument("--trace", action="store_true", help="Show a redacted sample route trace.")
    args = parser.parse_args(argv)

    if args.batching:
        experiment = run_batching_experiment(config_factory=lambda: _config(args.model_path))
        print(json.dumps(experiment.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    if args.batching_wiring:
        experiment = run_batching_wiring_experiment(config_factory=lambda: _config(True))
        print(json.dumps(experiment.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    if args.fanout:
        experiment = run_fanout_experiment()
        print(json.dumps(experiment.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    if args.recall:
        experiment = run_recall_experiment()
        print(json.dumps(experiment.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    if args.concurrency:
        experiment = run_concurrency_experiment()
        print(json.dumps(experiment.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    if getattr(args, "trace", False):
        from super_agent.application.route_trace import RouteTraceCollector

        collector = RouteTraceCollector()
        collector.record(
            event_id="secret-event-id-12345",
            intent="work",
            candidates=["work", "inspect", "question"],
            matched_rule="_WORK.match",
            decision="accepted",
            fallback_reason="model unavailable; rule fallback: sk-test-vendor-key-999",
            decision_ms=0.05,
            receipt_ms=3.2,
            model_calls=0,
        )
        print(json.dumps({"traces": collector.snapshot()}, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    cfg = _config(args.model_path)
    gateway_factory = (lambda: CountingGateway(tokens_per_call=120)) if args.model_path else None
    case_filter = (lambda c: c.case_id in set(args.cases)) if args.cases else None

    report = run_baseline(
        config_factory=lambda: cfg,
        gateway_factory=gateway_factory,
        unit_price=args.unit_price,
        case_filter=case_filter,
        repeat=args.repeat,
    )
    payload = report.to_json()
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(payload + "\n", encoding="utf-8")

    if args.compare:
        prior = BaselineReport.from_json(Path(args.compare).read_text(encoding="utf-8"))
        diff = compare_reports(prior, report)
        print("=== comparison (before -> after) ===")
        for key, values in diff.items():
            print(f"{key}: {values['before']} -> {values['after']} "
                  f"(delta {values['delta']}, {values['direction']})")
    elif args.output:
        print(f"baseline written to {args.output}", file=sys.stderr)
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
