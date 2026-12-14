"""Quantify bounded chain-of-recall behavior (Phase 5 item 4)."""
from __future__ import annotations

from dataclasses import asdict, dataclass

from ..application.chain_recall import ARTIFACT, EVENT, THREAD, TICKET, ReferenceNode, chain_recall


@dataclass
class RecallExperiment:
    chain_length: int
    recalled_in_budget: int
    depth_reached: int
    tokens_used: int
    truncated: bool
    loops_skipped: int
    note: str

    def to_dict(self) -> dict:
        return asdict(self)


def run_recall_experiment(*, chain_length: int = 8, token_budget: int = 1200) -> RecallExperiment:
    kinds = [EVENT, THREAD, TICKET, ARTIFACT]

    def make_node(i):
        nxt = i + 1 < chain_length
        return ReferenceNode(
            id=f"node-{i}", kind=kinds[i % len(kinds)],
            summary=f"reference node {i} with context about the work item",
            ref_ids=(f"node-{i+1}",) if nxt else (),
            repository="org/repo", owner_actor="alice",
        )

    graph = {f"node-{i}": ([make_node(i + 1)] if i + 1 < chain_length else []) for i in range(chain_length)}
    # Introduce a cycle to exercise loop protection.
    graph[f"node-{chain_length - 1}"] = [make_node(0)]

    result = chain_recall(
        [make_node(0)], lambda n: graph.get(n.id, []),
        actor="alice", repository="org/repo", max_depth=10, max_nodes=20,
        token_budget=token_budget,
    )
    loops = sum(1 for s in result.skipped if s["reason"] == "loop")
    return RecallExperiment(
        chain_length=chain_length,
        recalled_in_budget=len(result.nodes),
        depth_reached=result.depth_reached,
        tokens_used=result.tokens,
        truncated=result.truncated,
        loops_skipped=loops,
        note=(
            "A synthetic multi-hop chain with a terminal cycle. Chain recall emits "
            "one summary + next-hop IDs per node, stops at token/node/depth limits, "
            "and skips revisiting nodes. No live store or model is involved."
        ),
    )
