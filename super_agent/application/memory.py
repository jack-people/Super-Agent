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
from time import monotonic, perf_counter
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
KNOWN_MEMORY_SCOPES: frozenset[str] = frozenset({
    "task", "project", "resident", "preference",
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
        self._recall_observations: list[dict[str, Any]] = []

    @property
    def state_memory_file(self) -> Path:
        return self.state_dir / "PROJECT_MEMORY.md"

    def _project_memory_file(self, project_id: str | None, owner_id: str | None = None) -> Path | None:
        """Per-project Markdown memory; never the global workspace repo file in isolated mode."""
        if not project_id:
            return None
        safe = "".join(c for c in str(project_id) if c.isalnum() or c in "-_")[:80]
        if not safe:
            return None
        if owner_id:
            owner = "".join(c for c in str(owner_id) if c.isalnum() or c in "-_" )[:80]
            if owner:
                return self.state_dir / "projects" / safe / owner / "PROJECT_MEMORY.md"
        return self.state_dir / "projects" / safe / "PROJECT_MEMORY.md"

    def read_markdown_memory(self, project_id: str | None = None, owner_id: str | None = None) -> str:
        if not getattr(self.config, "memory_enabled", True):
            return ""
        chunks: list[str] = []
        if project_id:
            # A bound project reads only its own scoped memory file; it must never
            # inherit the global workspace-root or cross-project memory (T24/T28).
            project_file = self._project_memory_file(project_id, owner_id)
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
                    # Pre-isolation generated files can still contain task or other owners' rows.
                    if (md_file == self.state_memory_file or project_id) and content.startswith(
                            f"# Project Memory ({self.config.repository})\n\n> Approved long-term project conventions,"):
                        content = self._render_project_memory(project_id, owner_id, self.config.repository)
                    if content:
                        chunks.append(content)
                except OSError:
                    pass
        if not chunks:
            return ""
        max_chars = int(getattr(self.config, "memory_markdown_max_chars", 3000))
        combined = "\n\n---\n\n".join(chunks)
        return redact_sensitive_text(combined, max_chars=max_chars)

    def sync_markdown_file(self, project_id: str | None = None, owner_id: str | None = None,
                           repository: str | None = None) -> Path:
        with self._handoff_lock:
            self._generation += 1
            self._handoffs.clear()
        content = self._render_project_memory(project_id, owner_id, repository)
        target = self._project_memory_file(project_id, owner_id) if project_id else self.state_memory_file
        if target is None:
            return self.state_memory_file
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".md.tmp")
        tmp.write_text(content + "\n", encoding="utf-8")
        tmp.replace(target)
        return target

    def _render_project_memory(self, project_id, owner_id, repository):
        entries = self.store.list_memory_entries(
            repository=repository or self.config.repository,
            status="approved",
            limit=100,
        )
        # The global file is shared. Owner-only and task records belong in scoped recall.
        entries = [e for e in entries if (e.get("scope") or "project") == "project"
                   and (e.get("project_id") or None) == (project_id or None)
                   and (e.get("owner_id") or None) == (owner_id if project_id else None)]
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
        return "\n".join(lines).strip()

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
        owner_id: str | None = None,
        scope: str = "project",
        subject_id: str | None = None,
        memory_key: str = "",
        revision: int = 1,
        source_event_seq: int = 0,
        evidence_refs: list[str] | None = None,
    ) -> dict[str, Any]:
        if kind not in KNOWN_MEMORY_KINDS:
            raise UserError(f"memory kind must be one of {sorted(KNOWN_MEMORY_KINDS)}")
        if scope not in KNOWN_MEMORY_SCOPES:
            raise UserError(f"memory scope must be one of {sorted(KNOWN_MEMORY_SCOPES)}")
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
            owner_id=owner_id or None,
            scope=scope,
            subject_id=subject_id or project_id or owner_id,
            memory_key=memory_key or title.strip(),
            revision=revision,
            source_event_seq=source_event_seq,
            evidence_refs=evidence_refs or [],
        )
        if approve and scope in ("project", "resident"):
            self.sync_markdown_file(project_id, owner_id=owner_id, repository=repo)
        return {"id": entry_id, "status": status, "repository": repo, "project_id": project_id}

    def commit_decision(
        self,
        *,
        repository: str | None = None,
        kind: str = "lesson",
        title: str,
        content: str,
        tags: str = "",
        project_id: str | None = None,
        owner_id: str | None = None,
        scope: str = "project",
        subject_id: str | None = None,
        memory_key: str = "",
        source_event_seq: int = 0,
        evidence_refs: list[str] | None = None,
        action: str = "upsert",
    ) -> dict[str, Any]:
        """Commit a validated E/D decision with source-order protection."""
        if kind not in KNOWN_MEMORY_KINDS:
            raise UserError(f"memory kind must be one of {sorted(KNOWN_MEMORY_KINDS)}")
        if not title.strip() or not content.strip():
            raise UserError("memory title and content are required")
        if action not in ("upsert", "revoke", "archive", "invalidate"):
            raise UserError("unsupported memory decision action")
        if scope not in KNOWN_MEMORY_SCOPES:
            raise UserError(f"memory scope must be one of {sorted(KNOWN_MEMORY_SCOPES)}")
        if scope in KNOWN_MEMORY_SCOPES and not owner_id:
            raise UserError("owner_id is required for scoped memory decisions")
        if scope in ("project", "task") and not (subject_id or project_id):
            raise UserError("subject_id or project_id is required for scoped memory decisions")
        repo = (repository or self.config.repository).strip()
        if not hasattr(self.store, "commit_memory_decision"):
            raise UserError("memory decision storage is unavailable")
        result = self.store.commit_memory_decision(
            repository=repo, kind=kind,
            title=redact_sensitive_text(title.strip(), max_chars=200),
            content=redact_sensitive_text(content.strip(), max_chars=4000),
            tags=tags.strip()[:500], project_id=project_id or None,
            owner_id=owner_id or None, scope=scope,
            subject_id=subject_id or project_id or owner_id,
            memory_key=memory_key or title.strip(),
            source_event_seq=source_event_seq,
            evidence_refs=evidence_refs or [], action=action,
        )
        if result.get("applied") and scope in ("project", "resident"):
            self.sync_markdown_file(project_id, owner_id=owner_id, repository=repo)
        return result

    def prepare_context_batch(self, *, task_id: str, worker_id: str,
                              limit: int = 50, lease_seconds: float = 60.0,
                              exclusive: bool = False) -> dict[str, Any]:
        """Build the bounded evidence packet for the E workflow.

        Program filtering controls authorization, lifecycle and payload size.
        Tool observations remain eligible as evidence through L0/L1 metadata.
        The model decides semantic value after this deterministic boundary.
        """
        if self.context_store is None:
            return {"ok": False, "error": "context store unavailable", "events": []}
        events = self.context_store.claim_memory_events(
            task_id, worker_id, limit=limit, lease_seconds=lease_seconds, exclusive=exclusive,
        )
        return self.context_evidence(task_id, worker_id, events)

    def context_evidence(self, task_id: str, worker_id: str, events: list[dict[str, Any]]) -> dict[str, Any]:
        """Filter an already claimed batch without changing either consumer's lease."""
        packet: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for event in events:
            info_id = str(event.get("info_id") or "")
            info = self.context_store.get_info(info_id) if info_id else None
            if info is None or info.task_id != task_id or info.status != "valid":
                skipped.append({"seq": event.get("seq"), "reason": "missing_or_invalid_source"})
                continue
            if info.info_type in {"private_reasoning", "system_notice", "memory_injected"}:
                skipped.append({"seq": event.get("seq"), "reason": "ineligible_information_type"})
                continue
            packet.append({
                "seq": int(event.get("seq") or 0),
                "event_id": event.get("event_id"),
                "info_id": info.object_id,
                "info_type": info.info_type,
                "source_step": info.source_step,
                "source_version": info.source_version,
                "status": info.status,
                "index": info.index_entry(),
                "summary": info.summary,
            })
        return {
            "ok": True,
            "task_id": task_id,
            "worker_id": worker_id,
            "last_seq": events[-1]["seq"] if events else 0,
            "lease_token": events[0]["lease_token"] if events else "",
            "events": packet,
            "skipped": skipped,
            "levels": ["L0", "L1", "L2"],
            "next": "model_decision",
        }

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

    def forget(self, entry_id: str) -> dict[str, Any]:
        """Permanently remove an entry from active recall without deleting evidence."""
        item = self.store.update_memory_status(entry_id, "forgotten")
        self.sync_markdown_file(item.get("project_id"), owner_id=item.get("owner_id"),
                                repository=item.get("repository"))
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
        task_id: str | None = None,
        limit: int | None = None,
        actor: str | None = None,
        project_id: str | None = None,
        subject_id: str | None = None,
        memory_scopes: list[str] | tuple[str, ...] | None = None,
        scene_tags: list[str] | tuple[str, ...] | None = None,
        since_updated_at: str | None = None,
        exclude_memory_ids: list[str] | tuple[str, ...] | None = None,
        route_event_id: str | None = None,
        claim_event_id: str | None = None,
        new_thread: bool = False,
    ) -> dict[str, Any] | None:
        started = perf_counter()
        if not getattr(self.config, "memory_enabled", True):
            return None
        max_items = int(limit if limit is not None else getattr(self.config, "memory_max_items", 3))
        if max_items <= 0:
            return None
        # A one-shot handoff, never a shared query cache. New threads did not
        # exist at evaluation time, so there was no thread to exclude yet.
        normalized_scene = tuple(sorted({str(tag).strip().lower() for tag in (scene_tags or ()) if str(tag).strip()}))
        scope = (repository, actor, project_id or None, query_text, max_items, subject_id, tuple(memory_scopes or ()),
                 normalized_scene, since_updated_at or "", tuple(exclude_memory_ids or ()))
        with self._handoff_lock:
            generation = self._generation
            saved = self._handoffs.pop(claim_event_id, None) if claim_event_id else None
        if saved:
            expiry, original, thread, value = saved
            if (expiry > monotonic() and original == scope and
                    (thread == exclude_thread_id or (thread is None and new_thread))):
                value = self._with_task(value, repository, actor, project_id, task_id or subject_id, max_items,
                                        memory_scopes, since_updated_at, exclude_memory_ids)
                self._record_recall(started, value, handoff=True)
                return value
        result = self._lookup(repository, query_text, exclude_thread_id, max_items, actor, project_id,
                              subject_id=subject_id, memory_scopes=memory_scopes,
                              scene_tags=normalized_scene, since_updated_at=since_updated_at,
                              exclude_memory_ids=exclude_memory_ids)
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
        result = self._with_task(result, repository, actor, project_id, task_id or subject_id, max_items,
                                 memory_scopes, since_updated_at, exclude_memory_ids)
        self._record_recall(started, result)
        return result

    def _with_task(self, result, repository, actor, project, task, limit, scopes, since, excluded):
        # Router snapshots never carry task rows. Bind them only after claiming a task.
        if not task or not actor or (scopes and "task" not in scopes):
            return result
        rows = self.store.scoped_memory_entries(repository, actor, "task", task, project,
                                                limit + len(excluded or ()))
        rows = [row for row in rows if row["id"] not in (excluded or ())
                and (not since or row["updated_at"] > since)]
        if not rows:
            return result
        result = result or {"markdown_excerpt": "", "memories": [], "related_tickets": [], "scene_tags": []}
        result["memories"] = ([self._memory_item(row) for row in rows] + result["memories"])[:limit]
        result["next_cursor"] = max(result.get("next_cursor", ""), rows[0]["updated_at"])
        result["incremental"] = bool(since or excluded)
        return result

    @staticmethod
    def _memory_item(row):
        return {"id": row["id"], "kind": row["kind"], "title": row["title"],
                "content": redact_sensitive_text(row["content"], max_chars=800), "tags": row.get("tags", "")}

    def _record_recall(self, started: float, result: dict[str, Any] | None, *, handoff: bool = False) -> None:
        observation = {
            "latency_ms": round((perf_counter() - started) * 1000, 3),
            # The generated "No approved memory entries" Markdown placeholder
            # is not a semantic hit.
            "hit": bool(result and (result.get("memories") or result.get("related_tickets"))),
            "handoff": bool(handoff),
            "scene_tags": list((result or {}).get("scene_tags") or []),
        }
        with self._handoff_lock:
            self._recall_observations.append(observation)
            if len(self._recall_observations) > 1000:
                del self._recall_observations[:-1000]

    def recall_metrics(self) -> dict[str, Any]:
        """Return bounded local recall quality/latency measurements."""
        with self._handoff_lock:
            observations = list(self._recall_observations)
        latencies = sorted(float(item["latency_ms"]) for item in observations)
        if not latencies:
            return {"count": 0, "hits": 0, "misses": 0, "hit_rate": None,
                    "latency_ms_p50": None, "latency_ms_p95": None}
        def percentile(percent: int) -> float:
            index = min(len(latencies) - 1, max(0, int((percent / 100) * len(latencies) + 0.9999) - 1))
            return latencies[index]
        hits = sum(1 for item in observations if item["hit"])
        return {
            "count": len(observations), "hits": hits, "misses": len(observations) - hits,
            "hit_rate": round(hits / len(observations), 4),
            "latency_ms_p50": percentile(50), "latency_ms_p95": percentile(95),
            "handoffs": sum(1 for item in observations if item["handoff"]),
        }

    def _lookup(self, repository, query_text, exclude_thread_id, max_items, actor, project_id,
                *, subject_id=None, memory_scopes=None, scene_tags=(),
                since_updated_at=None, exclude_memory_ids=None):
        # Task rows are attached separately after the router-to-worker handoff.
        try:
            memories = self.store.search_memory_entries(repository, query_text, status="approved", limit=max_items * 4)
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
        def visible(item):
            if item.get("scope") == "task" or (item.get("owner_id") and item["owner_id"] != actor):
                return False
            if item.get("scope") == "resident" and not item.get("project_id"):
                return bool(actor and item.get("owner_id") == actor and item.get("subject_id") == actor)
            return (item.get("project_id") or None) == (project_id or None)

        memories = [m for m in memories if visible(m)]
        if project_id:
            related_tickets = [t for t in related_tickets if t.get("project_id") == project_id]
        if subject_id:
            memories = [m for m in memories if str(m.get("subject_id") or "") == str(subject_id)]
        if memory_scopes:
            scopes = {str(scope).strip() for scope in memory_scopes}
            unknown = scopes - KNOWN_MEMORY_SCOPES
            if unknown:
                raise UserError(f"unknown memory scope(s): {sorted(unknown)}")
            memories = [m for m in memories if str(m.get("scope") or "project") in scopes]
        excluded = {str(item) for item in (exclude_memory_ids or ())}
        if excluded:
            memories = [m for m in memories if str(m.get("id") or "") not in excluded]
        if since_updated_at:
            memories = [m for m in memories if str(m.get("updated_at") or "") > str(since_updated_at)]
        # A valid memory may be unrelated to the current scene. Keep scoring
        # deterministic and bounded, while preserving legacy rows that do not
        # yet have scope metadata.
        query_tokens = self.store._query_tokens(query_text) if hasattr(self.store, "_query_tokens") else []
        def score(item):
            title = str(item.get("title") or "").lower()
            tags = str(item.get("tags") or "").lower()
            content = str(item.get("content") or "").lower()
            tag_set = {part.strip() for part in re.split(r"[,;|]", tags) if part.strip()}
            value = sum(4 if token in title else 2 if token in tag_set or token in tags else 1
                        for token in query_tokens if token in f"{title} {tags} {content}")
            value += sum(3 for tag in scene_tags if tag in tag_set or tag in tags)
            return value
        ranked = sorted(((score(item), item) for item in memories),
                        key=lambda pair: (pair[0], str(pair[1].get("updated_at") or "")),
                        reverse=True)
        memories = [item for item_score, item in ranked if item_score > 0 or (not query_tokens and not scene_tags)][:max_items]
        if actor and not memory_scopes and not subject_id:
            resident = self.store.scoped_memory_entries(repository, actor, "resident", actor, None,
                                                        max_items + len(excluded))
            resident = [m for m in resident if m["id"] not in excluded and
                        (not since_updated_at or m["updated_at"] > since_updated_at)]
            ids = {m["id"] for m in resident}
            memories = (resident + [m for m in memories if m["id"] not in ids])[:max_items]

        markdown_excerpt = ""
        if repository == self.config.repository and not memory_scopes:
            markdown_excerpt = self.read_markdown_memory(project_id, owner_id=actor)

        if not memories and not related_tickets and not markdown_excerpt:
            return None

        recalled = {
            "markdown_excerpt": markdown_excerpt,
            "memories": [self._memory_item(m) for m in memories],
            "related_tickets": related_tickets,
            "scene_tags": list(scene_tags),
            "incremental": bool(since_updated_at or exclude_memory_ids),
            "next_cursor": max((str(m.get("updated_at") or "") for m in memories), default=""),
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
