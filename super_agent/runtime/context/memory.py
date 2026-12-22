"""Externalized task memory: redacted, deduplicated, authorized and layered."""
from __future__ import annotations

import re
from typing import Any

from ...application.context_builder import estimate_tokens, redact_sensitive_text
from ...domain.clock import now
from .config import ContextSettings
from .models import InfoObject, MemoryCandidate, WorkItem, content_hash
from .storage import ContextStore

_FAILURE_RE = re.compile(r"(?im)^\s*(?:FAIL|ERROR|FAILED|AssertionError|Traceback|error:|失败).{0,200}", re.M)
_SENSITIVE_RE = re.compile(r"(?i)(api[_-]?key|access[_-]?token|password|secret|bearer)\s*[:=]\s*\S+")


class ContextMemory:
    """Only task-scoped data is visible here; cross-task IDs are rejected."""

    def __init__(self, store: ContextStore, settings: ContextSettings, *, project: str = ""):
        self.store = store
        self.settings = settings
        self.project = project

    @staticmethod
    def _safe_version(version: str) -> str:
        return re.sub(r"[^A-Za-z0-9_.-]", "_", str(version or "v1"))[:40] or "v1"

    def save(self, task_id: str, *, info_type: str, content: str,
             source_step: str = "", content_ref: str = "", source_version: str = "",
             summary: str = "", recoverable: bool = True, retention: str = "temporary",
             project: str = "") -> dict[str, Any]:
        clean = redact_sensitive_text(str(content or ""), max_chars=0 if info_type == "tool_output" else 200000)
        digest = content_hash(clean)
        existing = self.store.find_hash(task_id, digest, source_version,
                                        info_type=info_type, content_ref=content_ref)
        # A matching body alone never implies the same instance: type, root source,
        # version and validity must all match before returning the existing id.
        if existing is not None and (
                existing.info_type != info_type or existing.content_ref != content_ref
                or existing.source_version != source_version or existing.status != "valid"):
            existing = None
        if existing is not None:
            return {"ok": True, "id": existing.object_id, "deduped": True,
                    "version": existing.source_version, "est_tokens": existing.est_tokens}
        # Identical bodies in two tasks must remain independently retrievable and
        # mutable: ctx_info is keyed by the global object_id, so the task/source
        # scope is always part of the instance identity (content hash alone is
        # only deduplication metadata).
        object_id = (f"{info_type}-{digest[:12]}-{self._safe_version(source_version)}-"
                     + content_hash(repr((task_id, content_ref, source_version)))[:16])
        summary = redact_sensitive_text(summary or clean[:240], max_chars=600)
        info = InfoObject(
            object_id=object_id, task_id=task_id, source_step=source_step,
            info_type=info_type, content_ref=content_ref, source_version=source_version,
            content_sha256=digest, summary=summary, recoverable=recoverable,
            est_tokens=estimate_tokens(clean), last_access=now(), retention=retention,
            status="valid", content=clean, created_at=now(),
        )
        self.store.upsert_info(info)
        return {"ok": True, "id": object_id, "deduped": False,
                "version": source_version, "est_tokens": info.est_tokens}

    def search(self, task_id: str, *, query: str = "", info_type: str = "",
               cursor: int = 0, limit: int = 20) -> dict[str, Any]:
        """L0 index; bounded, paginated and filtered by task and validity."""
        items = [
            info for info in self.store.list_info(task_id, info_type=info_type, status="valid")
            if not query or query.lower() in (info.summary + " " + info.content_ref + " " + info.info_type).lower()
        ]
        items.sort(key=lambda info: (info.last_access, info.est_tokens, info.object_id), reverse=True)
        total = len(items)
        page = items[cursor:cursor + max(1, min(limit, 50))]
        budget = self.settings.index_max_tokens
        shown: list[dict[str, Any]] = []
        used = 0
        for info in page:
            entry = info.index_entry()
            size = estimate_tokens(str(entry))
            if used + size > budget:
                break
            shown.append(entry)
            used += size
        return {
            "ok": True,
            "items": shown,
            "total": total,
            "cursor": cursor,
            "next_cursor": cursor + len(page) if cursor + len(page) < total else None,
            "budget_tokens": budget,
            "levels": ["L0", "L1", "L2"],
            "reason": "" if shown else "no valid task-scoped matches in the current index range",
            "retry": {"tool": "memory_search", "arguments": {"query": query, "cursor": 0, "limit": limit}},
        }

    def load(self, task_id: str, object_id: str, *, version: str = "",
             level: str = "L1", start: int | None = None, end: int | None = None) -> dict[str, Any]:
        info = self.store.get_info(object_id)
        if info is None:
            return {"ok": False, "error": "unknown information id", "code": "NOT_FOUND"}
        if info.task_id != task_id:
            # No cross-task reference resolution, even when the caller knows the ID.
            return {"ok": False, "error": "information belongs to another task", "code": "PERMISSION_DENIED"}
        if version and version != info.source_version:
            return {"ok": False, "error": "version mismatch; search again", "code": "VERSION_CONFLICT",
                    "current_version": info.source_version}
        if level not in ("L0", "L1", "L2"):
            return {"ok": False, "error": "level must be L0, L1 or L2", "code": "INVALID_ARGUMENTS"}
        self.store.touch_info(object_id, now())
        payload: dict[str, Any] = {
            "ok": True, "id": object_id, "level": level,
            "version": info.source_version, "status": info.status,
        }
        if info.status == "stale":
            payload["warning"] = "historical version; must be re-verified before use as current evidence"
        if level == "L0":
            payload.update(info.index_entry())
        elif level == "L1":
            payload["summary"] = info.summary
        else:
            lines = info.content.splitlines()
            if start is not None or end is not None:
                lo = max(1, int(start or 1))
                hi = min(len(lines), int(end or len(lines)))
                payload["content"] = "\n".join(lines[lo - 1:hi])
                payload["range"] = [lo, hi]
                payload["truncated"] = hi < len(lines) or lo > 1
            else:
                payload["content"] = info.content
        return payload

    def pin(self, task_id: str, object_id: str, *, expires_step: str,
            reason: str, step_id: str, turn: int = 0) -> dict[str, Any]:
        info = self.store.get_info(object_id)
        if info is None or info.task_id != task_id:
            return {"ok": False, "error": "unknown or foreign information id", "code": "PERMISSION_DENIED"}
        if not reason.strip():
            return {"ok": False, "error": "pin requires a reason", "code": "INVALID_ARGUMENTS"}
        expires = str(expires_step or "").strip()
        if not expires:
            return {"ok": False, "error": "expires_step must name the last step that keeps the pin",
                    "code": "INVALID_ARGUMENTS"}
        existing = [p for p in self.store.pins(task_id, status="active") if p["info_id"] != object_id]
        current = sum(int(p.get("est_tokens") or 0) for p in existing)
        if current + info.est_tokens > self.settings.max_pinned_tokens:
            return {"ok": False, "error": "pin quota exceeded", "code": "QUOTA_EXCEEDED",
                    "quota": self.settings.max_pinned_tokens}
        pin = self.store.add_pin(task_id, object_id, pin_step=step_id, expires_step=expires,
                                 reason=reason, est_tokens=info.est_tokens)
        # Same-step pins also live in the step workset so an explicit workset
        # release can end their residency; cross-step pins are loaded from ctx_pins.
        if expires == step_id:
            from .models import WorkItem

            existing_items = self.store.workset(task_id, step_id)
            if not any(item.info_id == object_id for item in existing_items):
                existing_items.append(WorkItem(
                    task_id=task_id, step_id=step_id, info_id=object_id, level="L2",
                    loaded_turn=int(turn or 0), est_tokens=info.est_tokens,
                    expires_step=expires,
                ))
                self.store.replace_workset(task_id, step_id, existing_items)
        self.store.touch_info(object_id, now())
        return {"ok": True, "id": object_id, "expires_step": expires, "pin_step": step_id,
                "reason": reason, "quota": self.settings.max_pinned_tokens,
                "est_tokens": info.est_tokens, "pin": pin}

    def active_pins(self, task_id: str, step_id: str,
                    step_ids: list[str] | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Pins valid for the current step; expires_step is inclusive, expiry wins over retention."""
        order = list(step_ids or [])
        current_index = order.index(step_id) if step_id in order else len(order)
        active: list[dict[str, Any]] = []
        expired: list[dict[str, Any]] = []
        for pin in self.store.pins(task_id, status="active"):
            expires = str(pin.get("expires_step") or "")
            if expires and expires in order and order.index(expires) < current_index:
                self.store.set_pin_status(task_id, pin["info_id"], "expired")
                expired.append(pin)
                continue
            active.append(pin)
        return active, expired

    def release(self, task_id: str, object_id: str) -> dict[str, Any]:
        info = self.store.get_info(object_id)
        if info is None or info.task_id != task_id:
            return {"ok": False, "error": "unknown or foreign information id", "code": "PERMISSION_DENIED"}
        # Residency changes only; the original evidence and retention policy stay intact.
        released_pin = self.store.release_pin(task_id, object_id)
        self.store.release_workset(task_id, object_id)
        return {"ok": True, "id": object_id, "residency": "inactive", "evidence": "retained",
                "released_pin": released_pin, "restore": {"tool": "memory_load", "arguments": {"id": object_id, "level": "L2"}}}

    def tool_output(self, task_id: str, *, name: str, output: str, step_id: str,
                    source_version: str = "", source_path: str = "") -> dict[str, Any]:
        """Store the full output externally; return a locatable short preview."""
        full = redact_sensitive_text(str(output or ""), max_chars=0)
        saved = self.save(task_id, info_type="tool_output", content=full,
                          source_step=step_id, content_ref=source_path or f"tool:{name}",
                          source_version=source_version,
                          summary=f"{name}: {len(full)} chars")
        preview = full[:self.settings.tool_preview_chars]
        match = _FAILURE_RE.search(full)
        return {
            "id": saved["id"], "preview": preview,
            "truncated": len(full) > len(preview),
            "chars": len(full), "tool": name,
            "first_failure": match.group(0).strip()[:300] if match else "",
            "load": {"tool": "memory_load", "arguments": {"id": saved["id"], "level": "L2"}},
        }

    def candidate(self, task_id: str, *, title: str, content: str,
                  source_version: str, evidence_refs: list[str], project: str | None = None) -> dict[str, Any]:
        clean = redact_sensitive_text(str(content or ""), max_chars=4000)
        if "reasoning_content" in str(content or "").lower():
            return {"ok": False, "error": "private reasoning cannot be submitted to long-term memory"}
        candidate = MemoryCandidate(
            candidate_id=f"cand-{content_hash(title + clean + task_id)[:16]}",
            task_id=task_id, project=project or self.project,
            title=redact_sensitive_text(title, max_chars=200), content=clean,
            source_version=source_version, evidence_refs=list(evidence_refs),
            status="pending_review",
        )
        self.store.save_candidate(candidate)
        return {"ok": True, "candidate_id": candidate.candidate_id, "status": candidate.status}
