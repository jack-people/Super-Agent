"""Lightweight cross-Thread global project memory (`PROJECT_MEMORY.md` + DB/FTS5 recall).

Design:
- Human-curated conventions & architectural decisions live in `PROJECT_MEMORY.md`
  (workspace repo read-only + `<state_dir>/PROJECT_MEMORY.md` synced from approved entries).
- Past ticket summaries can be proposed automatically as `pending_review` and only enter
  long-term active memory after human approval (`POST /api/memory/{id}/approve`).
"""
from __future__ import annotations

from pathlib import Path
from copy import deepcopy
from threading import Lock
from time import monotonic
import re
from typing import Any

from ..domain.errors import UserError
from ..ports.repositories import Repository
from .context_builder import redact_sensitive_text

KNOWN_MEMORY_KINDS: frozenset[str] = frozenset({
    "convention",
    "decision",
    "lesson",
    "ticket_summary",
})


class MemoryService:
    def __init__(self, store: Repository, config, state_dir: Path, context_store: Any | None = None):
        self.store = store
        self.config = config
        self.state_dir = Path(state_dir)
        self.context_store = context_store
        self._handoffs = {}
        self._handoff_lock = Lock()
        self._generation = 0

    @property
    def state_memory_file(self) -> Path:
        return self.state_dir / "PROJECT_MEMORY.md"

    def _project_memory_file(self, project_id: str | None) -> Path | None:
        """Per-project Markdown memory; never the global workspace repo file in isolated mode."""
        if not project_id:
            return None
        safe = "".join(c for c in str(project_id) if c.isalnum() or c in "-_")[:80]
        if not safe:
            return None
        return self.state_dir / "projects" / safe / "PROJECT_MEMORY.md"

    def read_markdown_memory(self, project_id: str | None = None) -> str:
        if not getattr(self.config, "memory_enabled", True):
            return ""
        chunks: list[str] = []
        if project_id:
            # A bound project reads only its own scoped memory file; it must never
            # inherit the global workspace-root or cross-project memory (T24/T28).
            project_file = self._project_memory_file(project_id)
            candidate_files = [project_file] if project_file is not None else []
        else:
            # Unbound/legacy requests keep their prior repository-scoped behaviour.
            # Stage A already disables this path for unbound manual requirements.
            ws_root = (getattr(self.config, "workspace_root", "") or "").strip()
            candidate_files = []
            if ws_root:
                candidate_files.append(Path(ws_root).expanduser() / "PROJECT_MEMORY.md")
            candidate_files.append(self.state_memory_file)
        for md_file in candidate_files:
            if md_file is not None and md_file.is_file():
                try:
                    content = md_file.read_text(encoding="utf-8", errors="replace").strip()
                    if content:
                        chunks.append(content)
                except OSError:
                    pass
        if not chunks:
            return ""
        max_chars = int(getattr(self.config, "memory_markdown_max_chars", 3000))
        combined = "\n\n---\n\n".join(chunks)
        return redact_sensitive_text(combined, max_chars=max_chars)

    def sync_markdown_file(self, project_id: str | None = None) -> Path:
        with self._handoff_lock:
            self._generation += 1
            self._handoffs.clear()
        entries = self.store.list_memory_entries(
            repository=self.config.repository,
            status="approved",
            limit=100,
        )
        if project_id:
            # Unowned legacy rows are never folded into a project-scoped memory file.
            entries = [e for e in entries if e.get("project_id") == project_id]
        lines = [
            f"# Project Memory ({self.config.repository})",
            "",
            "> Approved long-term project conventions, architectural decisions, and verified lessons.",
            "",
        ]
        if not entries:
            lines.append("_No approved memory entries yet._")
        else:
            for item in entries:
                tag_suffix = f" `[{item['tags']}]`" if item.get("tags") else ""
                lines.append(f"## [{item['kind']}] {item['title']}{tag_suffix}")
                lines.append(item["content"].strip())
                lines.append("")
        target = self._project_memory_file(project_id) if project_id else self.state_memory_file
        if target is None:
            return self.state_memory_file
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".md.tmp")
        tmp.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
        tmp.replace(target)
        return target

    def propose(
        self,
        *,
        repository: str | None = None,
        kind: str = "lesson",
        title: str,
        content: str,
        tags: str = "",
        source_ticket_id: str | None = None,
        source_thread_id: str | None = None,
        approve: bool = False,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        if kind not in KNOWN_MEMORY_KINDS:
            raise UserError(f"memory kind must be one of {sorted(KNOWN_MEMORY_KINDS)}")
        if not isinstance(title, str) or not title.strip() or len(title) > 200:
            raise UserError("memory title must be a 1-200 character string")
        if not isinstance(content, str) or not content.strip() or len(content) > 4000:
            raise UserError("memory content must be a 1-4000 character string")
        if not isinstance(tags, str) or len(tags) > 500:
            raise UserError("memory tags must be a string of at most 500 characters")

        repo = (repository or self.config.repository).strip()
        status = "approved" if approve else "pending_review"
        clean_title = redact_sensitive_text(title.strip(), max_chars=200)
        clean_content = redact_sensitive_text(content.strip(), max_chars=4000)
        entry_id = self.store.create_memory_entry(
            repository=repo,
            kind=kind,
            title=clean_title,
            content=clean_content,
            tags=tags.strip(),
            source_ticket_id=source_ticket_id,
            source_thread_id=source_thread_id,
            status=status,
            project_id=project_id or None,
        )
        if approve:
            self.sync_markdown_file(project_id)
        return {"id": entry_id, "status": status, "repository": repo, "project_id": project_id}

    def _candidate_source_problem(self, candidate: dict[str, Any]) -> str:
        """Verify a context candidate still points at its recorded source snapshot."""
        version = str(candidate.get("source_version") or "").strip()
        refs = [str(item) for item in (candidate.get("evidence_refs") or [])]
        looks_like_snapshot = bool(re.fullmatch(r"[0-9a-f]{8,64}", version)) or any(
            ref.startswith("snapshot:") for ref in refs)
        if not looks_like_snapshot:
            return ""
        if self.context_store is None:
            return "candidate source cannot be verified: context store unavailable"
        task_id = str(candidate.get("task_id") or "")
        if not task_id or self.context_store.get_state(task_id) is None:
            return "candidate source task state is missing"
        checkpoint = self.context_store.get_checkpoint(task_id)
        snapshot = str(getattr(checkpoint, "snapshot_sha256", "") or "") if checkpoint is not None else ""
        if not snapshot:
            return "candidate source snapshot is missing"
        if not snapshot.startswith(version):
            return "candidate source version is stale: source snapshot changed after candidate was created"
        return ""

    def approve(self, entry_id: str) -> dict[str, Any]:
        promoted = None
        deduped = False
        candidate_project = None
        if self.context_store is not None:
            candidates = [item for item in self.context_store.candidates()
                          if item.get("candidate_id") == entry_id]
            if candidates:
                candidate = candidates[0]
                if candidate.get("status") not in ("pending_review", "approved"):
                    raise UserError(f"candidate cannot be approved from status {candidate['status']}")
                source_problem = self._candidate_source_problem(candidate)
                if source_problem:
                    raise UserError(source_problem)
                repository = str(candidate.get("project") or self.config.repository)
                candidate_project = str(candidate.get("project_id") or "") or None
                if not candidate_project and candidate.get("task_id"):
                    # Context candidates store the repository in `project`; the bound
                    # project comes from the source task so approved memory stays recallable.
                    try:
                        detail = self.store.task(str(candidate["task_id"]))
                        task_row = detail.get("task", detail) if isinstance(detail, dict) else {}
                        candidate_project = str(task_row.get("project_id") or "") or None
                    except Exception:  # noqa: BLE001 - missing task leaves the entry unscoped
                        candidate_project = None
                title = redact_sensitive_text(str(candidate.get("title") or "Worker result"), max_chars=200)
                content = redact_sensitive_text(str(candidate.get("content") or ""), max_chars=4000)
                if candidate.get("status") == "approved":
                    # Idempotent approval: reuse the already promoted project memory entry.
                    existing = [
                        item for item in self.store.list_memory_entries(
                            repository=repository, status="approved", limit=200)
                        if item.get("title") == title and item.get("content") == content
                        and item.get("kind") == "lesson"
                    ]
                    if existing:
                        self.sync_markdown_file()
                        return {**existing[0], "promoted_from_context_candidate": True,
                                "deduped": True}
                self.context_store.update_candidate_status(entry_id, "approved")
                promoted = self.store.create_memory_entry(
                    repository=repository,
                    kind="lesson",
                    title=title,
                    content=content,
                    tags="jit-context",
                    source_ticket_id=None,
                    source_thread_id=None,
                    status="approved",
                    project_id=candidate_project,
                )
                entry_id = promoted
        item = self.store.update_memory_status(entry_id, "approved")
        entry_project = candidate_project or (str(item.get("project_id") or "") or None)
        self.sync_markdown_file(entry_project)
        return {**item, "promoted_from_context_candidate": bool(promoted), "deduped": deduped}

    def reject(self, entry_id: str) -> dict[str, Any]:
        """Reject a pending context candidate so it can never be approved later."""
        if self.context_store is not None:
            candidates = [item for item in self.context_store.candidates()
                          if item.get("candidate_id") == entry_id]
            if candidates:
                candidate = candidates[0]
                if candidate.get("status") not in ("pending_review", "rejected"):
                    raise UserError(f"candidate cannot be rejected from status {candidate['status']}")
                self.context_store.update_candidate_status(entry_id, "rejected")
                return {"candidate_id": entry_id, "status": "rejected"}
        item = self.store.update_memory_status(entry_id, "rejected")
        self.sync_markdown_file()
        return item

    def revoke(self, entry_id: str) -> dict[str, Any]:
        """Revoke an approved entry/candidate; approved knowledge stops being recalled."""
        if self.context_store is not None:
            candidates = [item for item in self.context_store.candidates()
                          if item.get("candidate_id") == entry_id]
            if candidates:
                candidate = candidates[0]
                self.context_store.update_candidate_status(entry_id, "revoked")
                repository = str(candidate.get("project") or self.config.repository)
                title = redact_sensitive_text(str(candidate.get("title") or "Worker result"), max_chars=200)
                content = redact_sensitive_text(str(candidate.get("content") or ""), max_chars=4000)
                revoked = []
                for item in self.store.list_memory_entries(
                        repository=repository, status="approved", limit=200):
                    if item.get("title") == title and item.get("content") == content \
                            and item.get("kind") == "lesson":
                        self.store.update_memory_status(item["id"], "archived")
                        revoked.append(item["id"])
                self.sync_markdown_file()
                return {"candidate_id": entry_id, "status": "revoked",
                        "revoked_memory_entries": revoked}
        item = self.store.update_memory_status(entry_id, "archived")
        self.sync_markdown_file()
        return item

    def archive(self, entry_id: str) -> dict[str, Any]:
        item = self.store.update_memory_status(entry_id, "archived")
        self.sync_markdown_file()
        return item

    def list(self, *, repository: str | None = None, status: str | None = None, query: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if query:
            repo = repository or self.config.repository
            return self.store.search_memory_entries(repo, query, status=status or "approved", limit=limit)
        return self.store.list_memory_entries(repository=repository, status=status, limit=limit)

    def recall(
        self,
        repository: str,
        query_text: str,
        *,
        exclude_thread_id: str | None = None,
        limit: int | None = None,
        actor: str | None = None,
        project_id: str | None = None,
        route_event_id: str | None = None,
        claim_event_id: str | None = None,
        new_thread: bool = False,
    ) -> dict[str, Any] | None:
        if not getattr(self.config, "memory_enabled", True):
            return None
        max_items = int(limit if limit is not None else getattr(self.config, "memory_max_items", 3))
        if max_items <= 0:
            return None
        # A one-shot handoff, never a shared query cache. New threads did not
        # exist at evaluation time, so there was no thread to exclude yet.
        scope = (repository, actor, project_id or None, query_text, max_items)
        with self._handoff_lock:
            generation = self._generation
            saved = self._handoffs.pop(claim_event_id, None) if claim_event_id else None
        if saved:
            expiry, original, thread, value = saved
            if (expiry > monotonic() and original == scope and
                    (thread == exclude_thread_id or (thread is None and new_thread))):
                return value
        result = self._lookup(repository, query_text, exclude_thread_id, max_items, actor, project_id)
        if route_event_id:
            snapshot = deepcopy(result)
            with self._handoff_lock:
                if generation == self._generation:
                    now = monotonic()
                    self._handoffs.pop(route_event_id, None)
                    while self._handoffs:
                        oldest = next(iter(self._handoffs))
                        if len(self._handoffs) < 128 and self._handoffs[oldest][0] > now:
                            break
                        del self._handoffs[oldest]
                    self._handoffs[route_event_id] = (now + 30, scope, exclude_thread_id, snapshot)
        return result

    def _lookup(self, repository, query_text, exclude_thread_id, max_items, actor, project_id):
        # A bound recall is filtered to that project (unowned legacy rows excluded).
        # Unbound recall keeps repository-scoped DB memory but never reads the global
        # workspace Markdown file (handled in read_markdown_memory).
        try:
            memories = self.store.search_memory_entries(repository, query_text, status="approved", limit=max_items)
        except Exception:
            memories = []
        try:
            related_tickets = self.store.search_related_tickets(
                repository,
                query_text,
                exclude_thread_id=exclude_thread_id,
                limit=max_items,
                project_id=project_id,
            )
        except TypeError:
            related_tickets = self.store.search_related_tickets(
                repository,
                query_text,
                exclude_thread_id=exclude_thread_id,
                limit=max_items,
            )
        if project_id:
            memories = [m for m in memories if m.get("project_id") == project_id]
            related_tickets = [t for t in related_tickets if t.get("project_id") == project_id]

        markdown_excerpt = ""
        if repository == self.config.repository:
            markdown_excerpt = self.read_markdown_memory(project_id)

        if not memories and not related_tickets and not markdown_excerpt:
            return None

        recalled = {
            "markdown_excerpt": markdown_excerpt,
            "memories": [
                {
                    "id": m["id"],
                    "kind": m["kind"],
                    "title": m["title"],
                    "content": redact_sensitive_text(m["content"], max_chars=800),
                    "tags": m.get("tags", ""),
                }
                for m in memories
            ],
            "related_tickets": related_tickets,
        }
        chain = self._recall_chain(
            repository,
            [row.get("ticket_id") or row.get("id") for row in related_tickets]
            + [m.get("source_ticket_id") for m in memories],
            actor=actor,
        )
        if chain:
            recalled["chain"] = chain
        return recalled

    def _recall_chain(self, repository: str, ticket_ids, *, actor: str | None) -> list[dict]:
        """Follow stored references outward from the single-hop hits (Inline & Spill)."""
        if not getattr(self.config, "chain_recall_enabled", True):
            return []
        try:
            from .chain_recall import StorageReferenceGraph, chain_recall

            graph = StorageReferenceGraph(self.store, repository=repository,
                                          shared_actors=getattr(self.config, "allowed_actors", ()))
            seeds = graph.ticket_seeds(ticket_ids)
            if not seeds:
                return []
            result = chain_recall(
                seeds,
                graph.neighbors,
                actor=str(actor or ""),
                repository=repository,
                max_depth=int(getattr(self.config, "chain_recall_max_depth", 3)),
                max_nodes=int(getattr(self.config, "chain_recall_max_nodes", 10)),
                token_budget=int(getattr(self.config, "chain_recall_token_budget", 600)),
            )
            return result.nodes
        except Exception:
            # Recall is advisory; a storage error must never block routing.
            return []
