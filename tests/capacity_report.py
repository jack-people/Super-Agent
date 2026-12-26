"""Produce a comparison table from a completed capacity drill (standard library only)."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
from statistics import median


def table(records):
    if not records or records[0]["scenario"] != "environment" or records[-1]["scenario"] != "passed":
        raise ValueError("incomplete run")
    groups = defaultdict(list)
    paced = []
    for item in records[1:-1]:
        if item["scenario"] == "paced":
            paced.append(item)
        elif item.get("iteration"):
            groups[tuple(item[k] for k in ("scenario", "apis", "workers", "delay_ms", "clients"))].append(item)
    if paced and not groups:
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
    with parser.parse_args().report.open(encoding="utf-8") as stream:
        print("\n".join(table([json.loads(line) for line in stream])))
