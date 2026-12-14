"""Quantify many-to-many fan-out behavior (Phase 5 item 3).

Builds synthetic multi-subscriber scenarios and verifies the two invariants:
    * observation events reach every eligible active subscriber;
    * exclusive writes reach exactly one Worker, never broadcast.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

from ..application.subscription_policy import (
    EXCLUSIVE_WRITE,
    SubscriptionView,
    fanout,
    write_has_ambiguous_targets,
)


@dataclass
class FanoutExperiment:
    observation_scenarios: int
    observation_full_coverage: int
    write_scenarios: int
    write_single_target: int
    write_ambiguous_detected: int
    note: str

    def to_dict(self) -> dict:
        return asdict(self)


def run_fanout_experiment() -> FanoutExperiment:
    obs_total = obs_full = 0
    write_total = write_single = write_ambiguous = 0

    # Observation scenarios: 1..5 subscribers on one Thread, CI event.
    for n in range(1, 6):
        subs = [
            SubscriptionView(
                subscription_id=f"s{i}", thread_id="t1", assignment_id=f"a{i}",
                worker_id=f"w{i}", actor="alice", repository="org/repo",
                cursor_seq=i, status="active", event_filter="*",
            )
            for i in range(n)
        ]
        event = {
            "source": "github", "external_id": f"ci-{n}", "repository": "org/repo",
            "actor": "alice", "kind": "ci", "text": "CI passed", "addressed": False,
        }
        kind, targets = fanout(subs, event, None)
        obs_total += 1
        if kind == "observation" and len(targets) == n:
            obs_full += 1

    # Write scenarios: 1..5 eligible subscribers, update intent.
    for n in range(1, 6):
        subs = [
            SubscriptionView(
                subscription_id=f"ws{i}", thread_id="t1", assignment_id=f"wa{i}",
                worker_id=f"ww{i}", actor="alice", repository="org/repo",
                cursor_seq=i, status="active", event_filter="*",
            )
            for i in range(n)
        ]
        event = {
            "source": "feishu", "external_id": f"upd-{n}", "repository": "org/repo",
            "actor": "alice", "kind": "comment", "text": "补充：加日志", "addressed": True,
        }
        kind, targets = fanout(subs, event, "update")
        write_total += 1
        if kind == EXCLUSIVE_WRITE and len(targets) == 1:
            write_single += 1
        if write_has_ambiguous_targets(subs, event, "update") == (n > 1):
            write_ambiguous += 1

    return FanoutExperiment(
        observation_scenarios=obs_total,
        observation_full_coverage=obs_full,
        write_scenarios=write_total,
        write_single_target=write_single,
        write_ambiguous_detected=write_ambiguous,
        note=(
            "observation_full_coverage counts scenarios where all eligible active "
            "subscribers received the shared observation. write_single_target counts "
            "scenarios where an exclusive write reached exactly one Worker. "
            "Ambiguous writes are detected for caller-side degrade-to-clarify."
        ),
    )
