"""Dependency edges, version invalidation and bounded reverse propagation."""
from __future__ import annotations

from typing import Any

from ...domain.clock import now
from .models import Dependency
from .storage import ContextStore

RELATIONS = frozenset({"requires", "derived_from", "verifies", "produces", "reads", "supersedes"})
SEMANTIC_ORIGINS = frozenset({"model"})


class DependencyGraph:
    """Program records observable edges; the model declares semantic ones with reasons."""

    def __init__(self, store: ContextStore, *, max_nodes: int = 256):
        self.store = store
        self.max_nodes = max_nodes

    def add(self, dep: Dependency) -> dict[str, Any]:
        if dep.relation not in RELATIONS:
            return {"ok": False, "error": f"unknown relation: {dep.relation}"}
        if not dep.src or not dep.dst:
            return {"ok": False, "error": "src and dst are required"}
        if dep.origin in SEMANTIC_ORIGINS and not dep.reason.strip():
            return {"ok": False, "error": "model-declared dependencies require a reason"}
        # A read is an access observation, never a business dependency by itself.
        strength = "soft" if dep.relation in ("reads", "verifies") else dep.strength
        normalized = Dependency(
            task_id=dep.task_id, src=dep.src, dst=dep.dst, dst_version=dep.dst_version,
            relation=dep.relation, strength=strength, origin=dep.origin,
            reason=dep.reason, status=dep.status,
        )
        self.store.upsert_dependency(normalized)
        self.store.record_event(f"dep:{dep.task_id}:{dep.src}:{dep.dst}:{dep.relation}", dep.task_id,
                                "dependency_added", normalized.to_dict())
        return {"ok": True, "dependency": normalized.to_dict()}

    def remove(self, task_id: str, src: str, dst: str, relation: str) -> None:
        self.store.remove_dependency(task_id, src, dst, relation)

    def propagate(self, task_id: str, changed_ids: list[str]) -> list[str]:
        """Walk reverse edges with a visited set; cycles terminate, unrelated nodes stay untouched."""
        visited: set[str] = set()
        queue = list(changed_ids)
        affected: list[str] = []
        while queue and len(visited) < self.max_nodes:
            node = queue.pop(0)
            if node in visited:
                continue
            visited.add(node)
            for edge in self.store.reverse_dependencies(task_id, node):
                if edge.status != "active" or edge.src in visited:
                    continue
                affected.append(edge.src)
                queue.append(edge.src)
        return affected

    def invalidate_version(self, task_id: str, *, content_ref: str,
                           old_version: str, new_version: str) -> dict[str, Any]:
        """Mark old evidence stale and flag conclusions that depended on it for review."""
        old_objects = [
            info for info in self.store.list_info(task_id)
            if info.content_ref == content_ref and info.source_version == old_version and info.status == "valid"
        ]
        stale_ids = [info.object_id for info in old_objects]
        affected = self.propagate(task_id, stale_ids)
        self.store.set_info_statuses(stale_ids, "stale")
        review_ids: list[str] = []
        for edge in self.store.dependencies(task_id):
            if edge.src in affected and edge.relation in ("derived_from", "verifies"):
                review_ids.append(edge.src)
        self.store.set_info_statuses(review_ids, "stale")
        for object_id in affected:
            self.store.record_event(
                f"invalidate:{task_id}:{object_id}:{new_version}", task_id, "version_invalidated",
                {"object_id": object_id, "content_ref": content_ref,
                 "old_version": old_version, "new_version": new_version, "at": now()},
            )
        return {
            "ok": True,
            "stale": stale_ids,
            "affected": affected,
            "needs_review": review_ids,
            "content_ref": content_ref,
            "new_version": new_version,
        }
