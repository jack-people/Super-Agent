"""Produce a comparison table from a completed capacity drill (standard library only)."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
from statistics import median


def worker_stats(row):
    """Worker process totals include idle probes and node/lease heartbeats."""
    workers = [process for key, process in row["processes"].items() if key.startswith("worker")]
    n = row["status"].get("202", 0)
    if not workers or not n or any("statements" not in m for m in workers):
        raise ValueError("requires instrumented worker samples and successful submissions")
    stats = {key: round(sum(m[key] for m in workers) / n, 2) for key in ("requests_num", "statements")}
    for stage in ("claim", "binding", "worker", "worktree", "git_wait", "git_add",
                  "executor", "model_budget", "heartbeat",
                  "inbox", "finish", "publication"):
        samples = [m[stage + "_ms"] for m in workers if stage + "_ms" in m]
        if samples:
            stats[stage] = max(s["p95"] for s in samples)
    return stats


def steady_table(item, env):
    seconds, rate = item["seconds"], item["rate"]
    total = int(seconds * rate)
    accepted = item["status"].get("202", 0)
    rejected = item["status"].get("429", 0)
    samples = item["depth"]
    if (len(samples) != seconds or set(item["status"]) - {"202", "429"} or
            accepted + rejected != total or not accepted or rejected < 0 or
            item.get("all_accepted", True) != (accepted == total)):
        raise ValueError("incomplete steady window")
    stats = worker_stats(item)
    if env["worktree"] and sum(m.get("worktree_ms", {}).get("n", 0)
                               for m in item["processes"].values()) != accepted:
        raise ValueError("incomplete worktree measurements")
    yield ("processes slots_per_process seconds rate/s sent accepted 429 ready_at_cutoff peak_queued queued_at_cutoff "
           "http_p95_ms route_p95_ms queue_p95_ms execution_p95_ms notification_p95_ms delivery_p95_ms "
           "drain_s delivered/s")
    yield " ".join(map(str, (item["workers"], item["slots"], seconds, rate, total, accepted, rejected,
                             item["completed_at_cutoff"],
                             max(s["queued"] for s in samples), samples[-1]["queued"],
                             *(item[k + "_ms"]["p95"] for k in ("latency", "route", "queue", "execution",
                                                               "notification", "delivery")),
                             item["drain_s"], round(accepted / (seconds + item["drain_s"]), 3))))
    yield " ".join(k + ("_per_task" if k in ("requests_num", "statements") else "_p95_ms") for k in stats)
    yield " ".join(map(str, stats.values()))


def table(records, *, workers=False):
    if not records or records[0]["scenario"] != "environment" or records[-1]["scenario"] != "passed":
        raise ValueError("incomplete run")
    groups = defaultdict(list)
    paced = []
    steady = [r for r in records if r["scenario"] == "steady"]
    if steady:
        if len(steady) != 1 or any(r["scenario"] == "paced" or r.get("iteration") for r in records):
            raise ValueError("expected one steady window")
        yield from steady_table(steady[0], records[0])
        for r in records:
            if r["scenario"] == "worktrees":
                yield "reclaimed protected remaining_linked remaining_branches maintenance_tail_s"
                yield " ".join(map(str, (r["counts"].get("reclaimed", 0), r["counts"].get("protected", 0),
                                         r["linked"], r["branches"], r["tail_s"])))
        return
    for item in records[1:-1]:
        if item["scenario"] == "paced":
            paced.append(item)
        elif item.get("iteration"):
            groups[tuple(item[k] for k in ("scenario", "apis", "workers", "delay_ms", "clients"))].append(item)
    if paced and not groups:
        if workers:
            raise ValueError("worker breakdown requires burst or steady results")
        if [(r["workers"], r["rate"]) for r in paced] != [(1, 1), (2, 1), (2, 2), (4, 1), (4, 2)]:
            raise ValueError("incomplete rate series")
        yield "workers rate/s sent ready_at_cutoff peak_queued queued_at_cutoff peak_reservations p95_ms queue_p95_ms drain_s"
        for r in paced:
            yield " ".join(map(str, (r["workers"], r["rate"], r["status"]["202"], r["completed_at_cutoff"],
                                     max(s["queued"] for s in r["depth"]), r["depth"][-1]["queued"],
                                     r["peak_reservations"], r["latency_ms"]["p95"], r["queue_ms"]["p95"],
                                     r["drain_s"])))
        return
    if not groups or paced or any([r["iteration"] for r in rows] != [1, 2, 3] for rows in groups.values()):
        raise ValueError("need three measured rounds per condition, excluding warm-up")
    if workers:
        stages = ("claim", "binding", "worker", "worktree", "git_wait", "git_add", "executor",
                  "model_budget", "heartbeat", "inbox", "finish", "publication")
        yield ("api workers delay_ms clients accepted sent delivery_p95_ms notification_p95_ms "
               "requests_num_per_task statements_per_task " + " ".join(s + "_p95_ms" for s in stages))
        for key, rows in groups.items():
            if key[0] != "submit":
                continue
            stats = [worker_stats(row) for row in rows]
            values = [median(m[k] for m in stats) if all(k in m for m in stats) else "-"
                      for k in ("requests_num", "statements", *stages)]
            yield " ".join(map(str, (*key[1:], sum(row["successes"] for row in rows),
                                     sum(row["clients"] for row in rows),
                                     median(r["delivery_ms"]["p95"] for r in rows),
                                     median(r["notification_ms"]["p95"] for r in rows), *values)))
        return
    yield ("scenario api worker delay_ms clients success sent 429 p50_ms p95_ms p99_ms "
           "success/s route_p95_ms queue_p95_ms execution_p95_ms drain_s delivered/s")
    for key, rows in groups.items():
        def value(field, p=None):
            if field not in rows[0]:
                return "-"
            return median(r[field][p] if p else r[field] for r in rows)

        yield " ".join(map(str, (*key, sum(r["successes"] for r in rows), sum(r["clients"] for r in rows),
                                 sum(r["status"].get("429", 0) for r in rows),
                                 *(value("latency_ms", p) for p in ("p50", "p95", "p99")),
                                 value("success_per_s"), value("route_ms", "p95"), value("queue_ms", "p95"),
                                 value("execution_ms", "p95"), value("drain_s"), value("delivered_per_s"))))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--workers", action="store_true", help="show per-task worker breakdown for burst submissions")
    args = parser.parse_args()
    with args.report.open(encoding="utf-8") as stream:
        print("\n".join(table([json.loads(line) for line in stream], workers=args.workers)))
