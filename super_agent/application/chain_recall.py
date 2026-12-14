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
import json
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


def _clip(value, limit: int = 160) -> str:
    return redact_sensitive_text(str(value or ""), max_chars=limit)


def _basename(uri: str) -> str:
    # Artifact URIs may embed local state-directory paths; expose only the file name.
    return str(uri or "").replace("\\", "/").rsplit("/", 1)[-1][:120]


class StorageReferenceGraph:
    """Reference graph backed by the live store.

    Every lookup is repository-scoped and row-limited. Tasks whose actor is in
    ``shared_actors`` (the system's existing trust boundary, ``allowed_actors``)
    are shared within the repository; other tasks are visible to their actor only.
    """

    _EVENTS_PER_THREAD = 8
    _TICKETS_PER_THREAD = 6
    _ROWS_PER_TICKET = 6

    def __init__(self, store, *, repository: str, shared_actors=()):
        self.store = store
        self.repository = repository
        self.shared_actors = frozenset(shared_actors or ())

    # -- helpers -----------------------------------------------------------
    @staticmethod
    def _rows(rows):
        """Normalize driver rows (sqlite3.Row / dict cursors) into plain dicts."""
        return [dict(row) for row in rows]

    @staticmethod
    def _one(row):
        return dict(row) if row is not None else None

    # -- node builders -----------------------------------------------------
    def _owner(self, actor: str | None) -> str:
        return PUBLIC_OWNER if actor in self.shared_actors else str(actor or PUBLIC_OWNER)

    def _ticket_node(self, row) -> ReferenceNode | None:
        summary = ""
        try:
            parsed = json.loads(row.get("result") or "{}")
            if isinstance(parsed, dict):
                summary = str(parsed.get("summary") or "")
        except (ValueError, TypeError):
            summary = ""
        parts = [f"工单「{_clip(row['title'], 80)}」 状态={row['status']}"]
        if summary:
            parts.append(f"摘要：{_clip(summary, 160)}")
        if row.get("error"):
            parts.append(f"最近错误：{_clip(row['error'], 120)}")
        return ReferenceNode(
            id=f"ticket:{row['id']}", kind=TICKET, summary="；".join(parts),
            owner_actor=self._owner(row.get("actor")), repository=row["repository"],
            created_at=str(row.get("updated_at") or ""),
        )

    # -- seeds -------------------------------------------------------------
    def ticket_seeds(self, ticket_ids) -> list[ReferenceNode]:
        seeds = []
        for ticket_id in dict.fromkeys(tid for tid in ticket_ids if tid):
            with self.store.tx(write=False) as db:
                row = self._one(db.execute(
                    "SELECT t.id,t.repository,t.actor,t.title,t.status,t.result,t.error,t.updated_at "
                    "FROM tasks t JOIN tickets tk ON tk.id=t.id WHERE t.id=?",
                    (ticket_id,),
                ).fetchone())
            if row and row["repository"] == self.repository:
                node = self._ticket_node(row)
                if node is not None:
                    seeds.append(node)
        return seeds

    # -- neighbors ---------------------------------------------------------
    def neighbors(self, node: ReferenceNode) -> list[ReferenceNode]:
        kind, _, raw = node.id.partition(":")
        if not raw:
            return []
        handler = {
            TICKET: self._ticket_neighbors,
            THREAD: self._thread_neighbors,
            EVENT: self._event_neighbors,
            ATTEMPT: self._assignment_neighbors,
            ARTIFACT: self._artifact_neighbors,
            REVIEW: self._review_neighbors,
        }.get(kind)
        return handler(raw) if handler else []

    def _ticket_neighbors(self, ticket_id: str) -> list[ReferenceNode]:
        out: list[ReferenceNode] = []
        with self.store.tx(write=False) as db:
            ticket = self._one(db.execute(
                "SELECT t.repository,t.actor,t.updated_at,tk.thread_id FROM tasks t JOIN tickets tk ON tk.id=t.id WHERE t.id=?",
                (ticket_id,),
            ).fetchone())
            if not ticket or ticket["repository"] != self.repository:
                return out
            owner, repo, updated = self._owner(ticket.get("actor")), ticket["repository"], str(ticket.get("updated_at") or "")
            thread_id = ticket.get("thread_id")
            if thread_id:
                thread = self._one(db.execute("SELECT id,external_key,title,status FROM threads WHERE id=?", (thread_id,)).fetchone())
                if thread:
                    out.append(ReferenceNode(
                        id=f"thread:{thread_id}", kind=THREAD,
                        summary=f"话题「{_clip(thread['title'], 80)}」 状态={thread['status']}",
                        owner_actor=owner, repository=repo, created_at=updated,
                    ))
            for row in self._rows(db.execute(
                "SELECT id,status,attempt_no,error,progress_evidence,created_at FROM assignments "
                "WHERE ticket_id=? ORDER BY created_at DESC LIMIT ?",
                (ticket_id, self._ROWS_PER_TICKET),
            ).fetchall()):
                parts = [f"执行 #{int(row['attempt_no'] or 0)} 状态={row['status']}"]
                if row.get("error"):
                    parts.append(f"错误：{_clip(row['error'], 120)}")
                out.append(ReferenceNode(
                    id=f"attempt:{row['id']}", kind=ATTEMPT, summary="；".join(parts),
                    owner_actor=owner, repository=repo, created_at=str(row.get("created_at") or ""),
                ))
            for row in self._rows(db.execute(
                "SELECT a.id,a.assignment_id,a.uri,a.kind,a.created_at,asg.status AS assignment_status "
                "FROM artifacts a LEFT JOIN assignments asg ON asg.id=a.assignment_id "
                "WHERE a.ticket_id=? ORDER BY a.created_at DESC LIMIT ?",
                (ticket_id, self._ROWS_PER_TICKET),
            ).fetchall()):
                out.append(ReferenceNode(
                    id=f"artifact:{row['id']}", kind=ARTIFACT,
                    summary=f"产物 {_clip(row['kind'], 40)} `{_basename(row['uri'])}`"
                            + ("" if row["assignment_status"] == "succeeded" else "（所属执行未成功）"),
                    owner_actor=owner, repository=repo, created_at=str(row.get("created_at") or ""),
                    stale=row["assignment_status"] != "succeeded",
                ))
            if thread_id:
                for row in self._rows(db.execute(
                    "SELECT id,kind,title,created_at FROM memory_entries "
                    "WHERE repository=? AND status='approved' AND (source_ticket_id=? OR source_thread_id=?) LIMIT ?",
                    (self.repository, ticket_id, thread_id, self._ROWS_PER_TICKET),
                ).fetchall()):
                    out.append(ReferenceNode(
                        id=f"review:{row['id']}", kind=REVIEW,
                        summary=f"已批准记忆 [{_clip(row['kind'], 40)}] {_clip(row['title'], 100)}",
                        owner_actor=owner, repository=repo, created_at=str(row.get("created_at") or ""),
                    ))
        return out

    def _thread_neighbors(self, thread_id: str) -> list[ReferenceNode]:
        out: list[ReferenceNode] = []
        with self.store.tx(write=False) as db:
            rows = self._rows(db.execute(
                "SELECT t.id,t.repository,t.actor,t.title,t.status,t.result,t.error,t.updated_at "
                "FROM tasks t JOIN tickets tk ON tk.id=t.id WHERE tk.thread_id=? AND t.repository=? "
                "ORDER BY t.updated_at DESC LIMIT ?",
                (thread_id, self.repository, self._TICKETS_PER_THREAD),
            ).fetchall())
            for row in rows:
                node = self._ticket_node(row)
                if node is not None:
                    out.append(node)
            for row in self._rows(db.execute(
                "SELECT e.id,e.source,e.external_id,e.decision,e.reason,e.task_id,e.repository,e.created_at "
                "FROM thread_events te JOIN events e ON e.id=te.event_id "
                "WHERE te.thread_id=? AND e.repository=? ORDER BY te.seq DESC LIMIT ?",
                (thread_id, self.repository, self._EVENTS_PER_THREAD),
            ).fetchall()):
                out.append(ReferenceNode(
                    id=f"event:{row['id']}", kind=EVENT,
                    summary=f"事件 {_clip(row['source'], 24)}/{_clip(row['external_id'], 60)} → {_clip(row['decision'], 24)}：{_clip(row['reason'], 140)}",
                    repository=self.repository, created_at=str(row.get("created_at") or ""),
                ))
        return out

    def _event_neighbors(self, event_id: str) -> list[ReferenceNode]:
        with self.store.tx(write=False) as db:
            row = self._one(db.execute(
                "SELECT t.id,e.task_id,e.repository,t.actor,t.title,t.status,t.result,t.error,t.updated_at "
                "FROM events e LEFT JOIN tasks t ON t.id=e.task_id WHERE e.id=?",
                (event_id,),
            ).fetchone())
        if not row or not row.get("task_id") or row.get("repository") != self.repository:
            return []
        node = self._ticket_node(row)
        return [node] if node is not None else []

    def _assignment_neighbors(self, assignment_id: str) -> list[ReferenceNode]:
        with self.store.tx(write=False) as db:
            row = self._one(db.execute(
                "SELECT t.id,t.repository,t.actor,t.title,t.status,t.result,t.error,t.updated_at "
                "FROM assignments a JOIN tasks t ON t.id=a.ticket_id WHERE a.id=?",
                (assignment_id,),
            ).fetchone())
        if not row or row["repository"] != self.repository:
            return []
        node = self._ticket_node(row)
        return [node] if node is not None else []

    def _artifact_neighbors(self, artifact_id: str) -> list[ReferenceNode]:
        with self.store.tx(write=False) as db:
            row = self._one(db.execute(
                "SELECT t.id,t.repository,t.actor,t.title,t.status,t.result,t.error,t.updated_at "
                "FROM artifacts a JOIN tasks t ON t.id=a.ticket_id WHERE a.id=?",
                (artifact_id,),
            ).fetchone())
        if not row or row["repository"] != self.repository:
            return []
        node = self._ticket_node(row)
        return [node] if node is not None else []

    def _review_neighbors(self, memory_id: str) -> list[ReferenceNode]:
        with self.store.tx(write=False) as db:
            row = self._one(db.execute(
                "SELECT t.id,m.source_ticket_id,t.repository,t.actor,t.title,t.status,t.result,t.error,t.updated_at "
                "FROM memory_entries m LEFT JOIN tasks t ON t.id=m.source_ticket_id "
                "WHERE m.id=? AND m.repository=? AND m.status='approved'",
                (memory_id, self.repository),
            ).fetchone())
        if not row or not row.get("source_ticket_id") or row.get("repository") != self.repository:
            return []
        node = self._ticket_node(row)
        return [node] if node is not None else []
