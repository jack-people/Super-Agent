"""Chain of Recall over a reference graph (Phase 5 item 4).

A pure, storage-agnostic implementation of the Inline & Spill recall described
in the design notes. The graph is supplied via an injected ``neighbors``
function, so this module never touches live state and is fully testable.

Each recalled node yields a summary plus the IDs of the next hop (Inline);
full content is intentionally not expanded here (Spill). Hard limits on depth,
node count and tokens, plus owner/repo/stale/loop filters, keep recall bounded
and safe.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Iterable

from .context_builder import estimate_tokens, redact_sensitive_text

EVENT = "event"
THREAD = "thread"
WORK = "work"
TICKET = "ticket"
ATTEMPT = "attempt"
ARTIFACT = "artifact"
REVIEW = "review"
KNOWN_KINDS = frozenset({EVENT, THREAD, WORK, TICKET, ATTEMPT, ARTIFACT, REVIEW})

PUBLIC_OWNER = "*"


@dataclass(frozen=True)
class ReferenceNode:
    id: str
    kind: str
    summary: str
    ref_ids: tuple[str, ...] = ()
    owner_actor: str = PUBLIC_OWNER
    repository: str = ""
    created_at: str = ""
    stale: bool = False

    def __post_init__(self):
        if self.kind not in KNOWN_KINDS:
            raise ValueError(f"unknown reference kind: {self.kind}")
        if not self.id or not self.id.strip():
            raise ValueError("node id must be non-empty")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "summary": redact_sensitive_text(self.summary, max_chars=400),
            "ref_ids": list(self.ref_ids),
            "owner_actor": self.owner_actor,
            "repository": self.repository,
            "created_at": self.created_at,
            "stale": self.stale,
        }


NeighborsFn = Callable[[ReferenceNode], Iterable[ReferenceNode]]


@dataclass
class RecallResult:
    nodes: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    truncated: bool = False
    tokens: int = 0
    depth_reached: int = 0

    def to_dict(self) -> dict:
        return {
            "nodes": self.nodes,
            "skipped": self.skipped,
            "truncated": self.truncated,
            "tokens": self.tokens,
            "depth_reached": self.depth_reached,
        }


def _node_tokens(node: ReferenceNode) -> int:
    return estimate_tokens(node.summary) + 8 * len(node.ref_ids)


def chain_recall(
    seeds: Iterable[ReferenceNode],
    neighbors: NeighborsFn,
    *,
    actor: str,
    repository: str,
    max_depth: int = 4,
    max_nodes: int = 12,
    token_budget: int = 2000,
    allow_stale: bool = False,
) -> RecallResult:
    """BFS along the reference graph with bounded hops and safety filters.

    ``neighbors(node)`` returns the next-hop nodes. Every node is summarized;
    the full content is left out (Spill). Only ``ref_ids`` are inlined so a
    caller can expand further on demand.
    """
    if max_depth < 0 or max_nodes < 0 or token_budget < 0:
        raise ValueError("limits must be non-negative")

    result = RecallResult()
    visited: set[str] = set()
    queue: deque[tuple[ReferenceNode, int]] = deque()

    for seed in seeds:
        queue.append((seed, 0))

    while queue:
        node, depth = queue.popleft()

        if node.id in visited:
            result.skipped.append({"id": node.id, "reason": "loop"})
            continue
        if depth > max_depth:
            result.skipped.append({"id": node.id, "reason": "depth"})
            result.truncated = True
            continue
        if node.owner_actor not in (PUBLIC_OWNER, actor):
            result.skipped.append({"id": node.id, "reason": "owner"})
            continue
        if node.repository and node.repository != repository:
            result.skipped.append({"id": node.id, "reason": "repo"})
            continue
        if node.stale and not allow_stale:
            result.skipped.append({"id": node.id, "reason": "stale"})
            continue
        if len(result.nodes) >= max_nodes:
            result.skipped.append({"id": node.id, "reason": "node_limit"})
            result.truncated = True
            continue

        cost = _node_tokens(node)
        if result.tokens + cost > token_budget:
            result.skipped.append({"id": node.id, "reason": "budget"})
            result.truncated = True
            continue

        visited.add(node.id)
        result.nodes.append(node.to_dict())
        result.tokens += cost
        result.depth_reached = max(result.depth_reached, depth)

        if depth < max_depth:
            try:
                for nxt in neighbors(node):
                    queue.append((nxt, depth + 1))
            except Exception:
                # A broken edge must not abort the whole recall.
                result.skipped.append({"id": node.id, "reason": "neighbors_error"})

    return result
