"""Paired offline trials for the controlled batching window."""
import json
import math
from random import Random
from uuid import uuid4

from ..application.execution_book import digest
from ..evaluation.baseline import run_baseline
from ..evaluation.batching_experiment import _percentile, run_batching_wiring_experiment
from ..infrastructure.consumer_leases import clock
from ..infrastructure.rsi_store import audit, encode
from ..tools.cli.testing import snapshot
from . import bundles
from .impact import TARGET, scope
from .policy import authorized, require
from .verification import tree


def schedule(protocol, split):
    """Keep every topic in one split. Pair all seeds and alternate A/B order."""
    rng = Random(f"{protocol['seed']}/{split}")
    for topic in range(protocol["topics"][split]):
        sparse = topic % 2 == 0
        for repeat in range(protocol["repeats"]):
            arrivals = [0, rng.randrange(90, 115)] if sparse else [0, 0, 0, rng.randrange(3)]
            yield dict(split=split, topic=f"{split}-{topic}", repeat=repeat, arrivals=arrivals,
                       sparse=sparse, reverse=bool((repeat + topic // 2) % 2))


def measure(protocol, sample, candidate):
    report = run_batching_wiring_experiment(
        event_count=len(sample["arrivals"]), concurrency_limit=protocol["concurrency"],
        arrivals_ms=sample["arrivals"], baseline_ms=protocol["A"], candidate_ms=candidate,
        reverse=sample["reverse"], topic=sample["topic"])
    return dict(sample=sample, traces=report.timelines, peak=[report.naive_peak, report.batched_peak],
                max_batch=report.largest_batch)


def evaluate(protocol, split, rows):
    """No model or supplied metric can override the all-pairs check."""
    expected = list(schedule(protocol, split))
    if [row["sample"] for row in rows] != expected:
        return {"verdict": "inconclusive", "reason": "pair_coverage"}
    sparse = {}
    calls = [0, 0]
    burst_events = 0
    for sample, row in zip(expected, rows):
        count = len(sample["arrivals"])
        if row["max_batch"] > protocol["max_batch"] or any(
                not 0 < peak <= protocol["concurrency"] for peak in row["peak"]):
            return {"verdict": "inconclusive", "reason": "runner_capacity"}
        if not sample["sparse"]:
            burst_events += count
        for index, side in enumerate(("A", "B")):
            trace = row["traces"][side]
            events = trace["events"]
            if (trace["window_ms"] != protocol[side] or not trace["requests"]
                    or [e["id"] for e in events] != [f"{sample['topic']}-{i}" for i in range(count)]
                    or [e["scheduled_ms"] for e in events] != sample["arrivals"]
                    or any(not math.isfinite(e["latency_ms"]) or e["latency_ms"] <= 0 for e in events)):
                return {"verdict": "inconclusive", "reason": "invalid_measurement"}
            if any(e["decision"] != "inspect" or e["fallback"] for e in events):
                return {"verdict": "rejected", "reason": "routing"}
            if sample["sparse"]:
                sparse.setdefault(sample["topic"], ([], []))[index].extend(e["latency_ms"] for e in events)
            else:
                calls[index] += len(trace["requests"])

    def p95(groups, side):
        return _percentile([v for topic in groups for v in sparse[topic][side]], 0.95)

    if not burst_events or len(sparse) < 2:
        return {"verdict": "inconclusive", "reason": "sample_size"}
    a, b = p95(sparse, 0), p95(sparse, 1)
    rng = Random(protocol["seed"])
    samples = []
    for _ in range(protocol["bootstrap"]):
        keys = rng.choices(list(sparse), k=len(sparse))
        samples.append(1 - p95(keys, 1) / p95(keys, 0))
    lower, upper = (_percentile(samples, p) for p in (0.025, 0.975))
    gain = 1 - b / a
    verdict, reason = "passed", "gain"
    if calls[1] - calls[0] > protocol["max_extra_calls"]:
        verdict, reason = "rejected", "extra_calls"
    elif lower <= 0 <= upper:
        verdict, reason = "inconclusive", "unstable"
    elif gain < protocol["min_gain"]:
        verdict, reason = "rejected", "gain_too_small"
    return dict(verdict=verdict, reason=reason, sparse_p95_ms=[a, b], gain=gain, interval=[lower, upper],
                burst_calls=calls, burst_events=burst_events, paired_runs=len(rows), topics=len(sparse) * 2)


def _check(db, config, rid, tid, snap, state):
    manifest, bundle, _ = authorized(db, config, rid, task=tid, states=(state,), lock=True)
    task = db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    require(task and task["status"] == "ready_for_review" and not task["cancel_requested"]
            and task["base_commit"] == manifest["commit"] and task["actor"] == manifest["actor"],
            "候选任务已失效")
    receipts = db.execute("SELECT * FROM rsi_receipts WHERE revision=? AND snapshot=? AND bundle=? "
                          "AND phase IN ('S01','FINAL') "
                          "ORDER BY created_at", (rid, snap, manifest["bundle"])).fetchall()
    passed = set()
    for row in receipts:
        body = json.loads(row["body"])
        require(body["snapshot_sha256"] == snap and body["script_hash"] == bundle["script_hash"]
                and body["book"] == manifest["plan"]["version"] and body["case_id"] == "TC01",
                "验证回执与候选不符")
        if body["status"] == "passed" and body["independent"] and body["test_count"] == 1:
            passed.add((body["assignment"], row["phase"]))
    latest = db.execute("SELECT id FROM assignments WHERE ticket_id=? ORDER BY attempt_no DESC LIMIT 1",
                        (tid,)).fetchone()
    require(latest and all((latest["id"], k) in passed for k in ("S01", "FINAL")), "缺少独立验证回执")
    return manifest, bundle


def _regression():
    report = run_baseline()
    metrics = report.metrics
    return {"passed": report.sample_count == 17 and all(metrics[k] == report.sample_count for k in
            ("intent_correct", "decision_correct", "dispatch_correct", "assoc_correct")),
            "cases": report.cases, "metrics": metrics}


def run(store, config, rid, tid, work):
    """Claim a trial once, persist every pair. No retry or reuse of a sealed split."""
    with store.tx(write=False) as db:
        manifest, bundle, _ = authorized(db, config, rid, task=tid, states=("queued",))
    bundles.verify(bundle, manifest["plan"])
    files = tree(work, manifest["commit"])
    scope(files, bundles.BASE)
    candidate, snap = bundles.window(files[TARGET]), snapshot(files)
    protocol = bundle["protocol"]
    with store.tx() as db:
        _check(db, config, rid, tid, snap, "queued")
        db.execute("UPDATE rsi_revisions SET state='evaluating' WHERE id=?", (rid,))
        audit(db, rid, "lock_candidate", "verifier", snapshot=snap, bundle=manifest["bundle"])
    summary = {"revision": rid, "candidate": snap, "baseline": manifest["baseline"],
               "bundle": manifest["bundle"], "automatic_rollout": False, "verdict": "inconclusive",
               "task_id": tid, "reason": "missing_data", "splits": {}}
    try:
        regression = _regression()
        with store.tx() as db:
            _check(db, config, rid, tid, snap, "evaluating")
            db.execute("INSERT INTO rsi_receipts VALUES(?,?,?,?,?,?,?)",
                       (uuid4().hex, rid, "regression", snap, manifest["bundle"], encode(regression), clock(db)))
        summary["regression"] = regression["passed"]
        if not regression["passed"]:
            summary.update(verdict="rejected", reason="regression")
        else:
            for split in ("development", "validation", "sealed"):
                rows = []
                for sample in schedule(protocol, split):
                    with store.tx(write=False) as db:
                        authorized(db, config, rid, task=tid, states=("evaluating",))
                    row = measure(protocol, sample, candidate)
                    with store.tx() as db:
                        authorized(db, config, rid, task=tid, states=("evaluating",), lock=True)
                        db.execute("INSERT INTO rsi_trials VALUES(?,?,?,?)", (rid, digest(sample), encode(row), clock(db)))
                    rows.append(row)
                result = evaluate(protocol, split, rows)
                summary["splits"][split] = result
                summary.update(verdict=result["verdict"], reason=result["reason"])
                if result["verdict"] != "passed" and (
                        split != "development" or result["reason"] not in ("extra_calls", "gain_too_small", "unstable")):
                    break
    except Exception as exc:
        summary.update(verdict="inconclusive", reason=type(exc).__name__)
    bundles.verify(bundle, manifest["plan"])
    require(tree(work, manifest["commit"]) == files and tree(config.workspace_root, manifest["commit"]) == bundles.BASE,
            "G3 基线或候选已变更")
    with store.tx() as db:
        _check(db, config, rid, tid, snap, "evaluating")
        db.execute("INSERT INTO rsi_decisions VALUES(?,?,?,?,?)",
                   (rid, snap, summary["verdict"], encode(summary), clock(db)))
        db.execute("UPDATE rsi_revisions SET state='review' WHERE id=?", (rid,))
        audit(db, rid, "G3_preview", "experiment_evaluator", verdict=summary["verdict"],
              published=False, snapshot=snap)
    return summary
