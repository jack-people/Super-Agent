"""Task-scoped orchestration of state, memory, dependencies and the working set."""
from __future__ import annotations

from copy import deepcopy
import re
from typing import Any, Callable

from ...application.context_builder import estimate_tokens
from ...domain.clock import now
from .checkpoint import CheckpointManager, LeaseConflict
from .config import ContextSettings
from .dependencies import DependencyGraph
from .memory import ContextMemory
from .models import Dependency, TaskState
from .storage import ContextStore
from .working_set import Assembly, ContextBudgetError, WorkingSetBuilder, verify_tool_pairing

_READONLY_RE = re.compile(
    r"(只分析|不再修改|不要修改|不许修改|只读|read[- ]?only|do\s+not\s+(modify|write|change)|no\s+more\s+(writes|changes))",
    re.I,
)
_ALLOWED_DELTA_KEYS = frozenset({
    "milestones", "current_step", "open_issues", "next_action",
    "decision_refs", "artifact_refs", "new_step", "new_steps",
})
_STEP_KEYS = frozenset({"objective", "requires", "checks", "id"})
_FORBIDDEN_KEYS = frozenset({
    "task_id", "revision", "instruction_version", "authorization", "permissions",
    "budget", "verification", "lease_owner", "lease_until", "acceptance_result",
    "completed_steps", "pending_completion", "finished", "final_gate",
})


class ContextPolicyError(PermissionError):
    """The model attempted to change a program-owned field or exceed a quota."""


class JITContextManager:
    """One manager per task attempt; all public mutations are revision-guarded."""

    def __init__(self, store: ContextStore, settings: ContextSettings | None = None, *,
                 task_id: str = "", project: str = "", owner: str = "",
                 lease_seconds: float = 7200.0):
        self.store = store
        self.settings = settings or ContextSettings()
        self.task_id = task_id
        self.project = project
        self.owner = owner
        self.lease_seconds = float(lease_seconds)
        self.memory = ContextMemory(store, self.settings, project=project)
        self.graph = DependencyGraph(store)
        self.checkpoints = CheckpointManager(store, self.settings, owner=owner)
        self.builder = WorkingSetBuilder(store, self.settings)
        self.metrics: list[dict[str, Any]] = []
        self._pending_completion: dict[str, Any] | None = None
        self._base_messages: list[dict[str, Any]] | None = None

    # -- lifecycle --------------------------------------------------------
    def start_task(self, *, task_id: str, goal: str, constraints: list[str],
                   acceptance: list[str], user_prompt: str, instruction_event_id: str,
                   milestones: list[dict[str, Any]] | None = None,
                   first_step: dict[str, Any] | None = None,
                   budget_ref: str = "") -> TaskState:
        self.task_id = task_id
        planned = [dict(item) for item in (milestones or [])]
        first = dict(first_step or {})
        if first and not any(item.get("id") == first.get("id") for item in planned):
            planned.insert(0, {**first, "status": "pending"})
        state = TaskState(
            task_id=task_id, goal=goal, constraints=list(constraints),
            acceptance=list(acceptance), milestones=planned,
            current_step=first,
            next_action=str(first.get("objective") or ""),
            budget_ref=budget_ref, updated_at=now(),
        )
        self.store.create_state(self._with_lease_fields(state))
        self.store.append_instruction(task_id, instruction_event_id, user_prompt, "user")
        self.store.acquire_lease(task_id, self.owner or "worker", self._lease_until())
        self.store.record_event(instruction_event_id, task_id, "instruction",
                                {"version": 1, "readonly": bool(_READONLY_RE.search(user_prompt))})
        return self.state

    def _lease_until(self) -> str:
        from datetime import datetime, timedelta, timezone

        return (datetime.now(timezone.utc) + timedelta(seconds=self.lease_seconds)).isoformat(timespec="milliseconds")

    def _with_lease_fields(self, state: TaskState) -> TaskState:
        # Lease columns live in storage; keep the JSON state free of host fields.
        return state

    @property
    def state(self) -> TaskState:
        if not self.task_id:
            raise RuntimeError("manager has no task_id")
        state = self.store.get_state(self.task_id)
        if state is None:
            raise KeyError(f"no context state for task {self.task_id}")
        return state

    @property
    def pending_completion(self) -> dict[str, Any]:
        return dict(self.state.pending_completion)

    def append_instruction(self, *, event_id: str, text: str, author: str = "user",
                           supersedes: str = "") -> dict[str, Any] | None:
        """Durable instruction ingress used by the Router/Worker message channel."""
        return self.store.append_instruction(self.task_id, event_id, text, author, supersedes)

    def sync_instructions(self) -> list[dict[str, Any]]:
        """Apply durable instructions once; shrink directives constrain the Worker, not the goal."""
        applied: list[dict[str, Any]] = []
        for item in self.store.pending_instructions(self.task_id, 0):
            text = str(item.get("text") or "")
            readonly = bool(_READONLY_RE.search(text))
            adds_captcha = ("验证码" in text and not any(word in text for word in ("撤销", "取消", "移除")))
            removes_captcha = ("验证码" in text and any(word in text for word in ("撤销", "取消", "移除")))

            def mutate(state: TaskState) -> None:
                if readonly:
                    state.readonly = True
                    state.next_action = "只分析，不再修改；记录来源与证据"
                if adds_captcha and not any("验证码" in value for value in state.constraints):
                    state.constraints.append("验证码校验")
                if removes_captcha:
                    state.constraints = [value for value in state.constraints if "验证码" not in value]
                state.instruction_version += 1
                state.open_issues.append(f"instruction@{item['seq']} applied")

            result = self.mutate(mutate)
            if result.get("ok"):
                self.store.mark_instruction(self.task_id, int(item["seq"]))
                self.store.record_event(
                    f"instruction-applied:{self.task_id}:{item['seq']}", self.task_id,
                    "instruction_applied", {"seq": item["seq"], "readonly": readonly,
                                            "adds_captcha": adds_captcha,
                                            "removes_captcha": removes_captcha},
                )
                applied.append({"seq": item["seq"], "readonly": readonly, "event_id": item["event_id"],
                                "revision": result.get("revision")})
        return applied

    def _externalize_user_prompt(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Keep the requirement prefix; move oversized user payload behind an authorized ref."""
        if len(messages) < 2:
            return messages
        content = str(messages[1].get("content") or "")
        limit = self.settings.tool_preview_chars
        if len(content) <= limit * 3:
            return messages
        version = f"instruction@{self.state.instruction_version}"
        saved = self.memory.save(
            self.task_id, info_type="user_context", content=content,
            source_step="instruction", content_ref="user_prompt", source_version=version,
            summary=content[:240], retention="retained",
        )
        messages = [dict(message) for message in messages]
        messages[1] = {
            "role": "user",
            "content": content[:limit]
            + f"\n...[externalized {len(content) - limit} chars; ref={saved['id']}@{version}; "
            "use memory_load L2 when required]",
        }
        return messages

    def before_request(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
                       turn: int) -> Assembly:
        applied = self.sync_instructions()
        state = self.state
        if self._base_messages is None:
            self._base_messages = [dict(message) for message in messages[:2]]
            self._base_messages = self._externalize_user_prompt(self._base_messages)
        else:
            # The first two slots are always the original system/user messages;
            # rebuilt working-state blocks must not replace the user requirement.
            messages = [*self._base_messages, *messages[2:]]
        step_id = str(state.current_step.get("id") or "S1")
        assembly = self.builder.assemble(messages=messages, tools=tools, state=state,
                                         turn=turn, step_id=step_id)
        assembly.metrics["applied_instructions"] = applied
        assembly.metrics["readonly"] = state.readonly
        self.metrics.append(assembly.metrics)
        return assembly

    def mutate(self, mutator: Callable[[TaskState], None], *, expected_revision: int | None = None) -> dict[str, Any]:
        for _ in range(4):
            state = self.state
            if expected_revision is not None and state.revision != expected_revision:
                return {"ok": False, "error": "VERSION_CONFLICT", "current_revision": state.revision}
            updated = deepcopy(state)
            mutator(updated)
            updated.revision = state.revision + 1
            updated.updated_at = now()
            if self.store.update_state(updated, state.revision):
                return {"ok": True, "revision": updated.revision}
        return {"ok": False, "error": "VERSION_CONFLICT", "current_revision": self.state.revision}

    def update_state(self, delta: dict[str, Any], *, expected_revision: int | None = None) -> dict[str, Any]:
        if not isinstance(delta, dict):
            return {"ok": False, "error": "INVALID_ARGUMENTS"}
        unknown = set(delta) - _ALLOWED_DELTA_KEYS
        if unknown or set(delta) & _FORBIDDEN_KEYS:
            raise ContextPolicyError(
                f"model may not update program-owned fields: {sorted(unknown | (set(delta) & _FORBIDDEN_KEYS))}"
            )
        step = delta.get("current_step")
        if step is not None:
            if not isinstance(step, dict) or set(step) - _STEP_KEYS:
                raise ContextPolicyError("current_step only accepts objective, requires, checks, id")
            if any(key in step for key in ("verification", "status", "accepted")):
                raise ContextPolicyError("verification status is program-owned")

        def mutate(state: TaskState) -> None:
            for key, value in delta.items():
                if key in ("new_step", "new_steps"):
                    continue
                if key == "current_step":
                    state.current_step = {**state.current_step, **dict(value)}
                else:
                    setattr(state, key, deepcopy(value))
            new_steps = delta.get("new_steps") or ([delta["new_step"]] if "new_step" in delta else [])
            for step_def in new_steps:
                if isinstance(step_def, dict) and step_def.get("id"):
                    state.milestones.append({"id": step_def["id"], "status": "pending",
                                             "objective": step_def.get("objective", "")})

        result = self.mutate(mutate, expected_revision=expected_revision)
        if result.get("ok"):
            self.store.record_event(f"state:{self.task_id}:{result['revision']}", self.task_id,
                                    "state_updated", {"keys": sorted(delta)})
        return result

    def add_dependency(self, *, src: str, dst: str, dst_version: str = "",
                       relation: str = "requires", strength: str = "soft",
                       origin: str = "model", reason: str = "") -> dict[str, Any]:
        return self.graph.add(Dependency(
            task_id=self.task_id, src=src, dst=dst, dst_version=dst_version,
            relation=relation, strength=strength, origin=origin, reason=reason,
        ))

    def invalidate_version(self, *, content_ref: str, old_version: str,
                           new_version: str) -> dict[str, Any]:
        return self.graph.invalidate_version(self.task_id, content_ref=content_ref,
                                             old_version=old_version, new_version=new_version)

    def record_tool(self, *, call_id: str, name: str, args: dict[str, Any], result: str,
                    step_id: str, source_version: str = "") -> dict[str, Any]:
        """Record objective facts; large output is externalized before reaching the model."""
        if not self.store.record_event(f"tool:{call_id}", self.task_id, "tool_result",
                                       {"name": name, "step_id": step_id}):
            return {"ok": True, "call_id": call_id, "duplicate": True}
        shortened = len(result) > self.settings.tool_preview_chars
        stored = self.memory.tool_output(self.task_id, name=name, output=result,
                                         step_id=step_id, source_version=source_version)
        info_id = stored["id"]
        # Every tool output is a read observation; only a model declaration creates a business edge.
        self.graph.add(Dependency(self.task_id, step_id, info_id, source_version,
                                  "reads", "soft", "program", "tool output recorded"))
        return {"ok": True, "call_id": call_id, "info_id": info_id,
                "truncated": shortened, "preview": stored["preview"] if shortened else result,
                "first_failure": stored["first_failure"]}

    def verify_pairing(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        return verify_tool_pairing(messages)

    def split_step(self, *, reason: str, objective: str) -> dict[str, Any]:
        state = self.state
        splits = sum(1 for item in state.milestones if str(item.get("id", "")).startswith(
            str(state.current_step.get("id", "S")) + "."))
        if splits >= 2:
            return {"ok": False, "error": "MAX_SPLITS_EXCEEDED", "reason": reason}
        new_id = f"{state.current_step.get('id', 'S1')}.{splits + 1}"
        result = self.update_state({
            "new_step": {"id": new_id, "objective": objective},
            "next_action": objective,
            "open_issues": state.open_issues + [f"split:{reason}"],
        })
        return {"ok": result.get("ok"), "step_id": new_id, "revision": result.get("revision"),
                "error": result.get("error")}

    def step_complete(self, *, step_id: str, revision: int, artifact_refs: list[str],
                      pending_checks: list[str]) -> dict[str, Any]:
        """Only a request; the program validates and commits it before the next step."""
        state = self.state
        if state.current_step.get("id") != step_id:
            return {"ok": False, "error": "STEP_MISMATCH", "current": state.current_step.get("id")}
        if state.finished:
            return {"ok": False, "error": "TASK_FINISHED"}
        if state.pending_completion:
            return {"ok": False, "error": "DUPLICATE_REQUEST"}
        if state.revision != revision:
            return {"ok": False, "error": "VERSION_CONFLICT", "current_revision": state.revision}
        request = {
            "step_id": step_id, "artifact_refs": list(artifact_refs),
            "pending_checks": list(pending_checks), "revision": revision,
            "instruction_version": state.instruction_version, "requested_at": now(),
        }

        def mutate(current: TaskState) -> None:
            current.pending_completion = dict(request)

        updated = self.mutate(mutate, expected_revision=revision)
        if not updated.get("ok"):
            return {"ok": False, **updated}
        self.store.record_event(f"complete-req:{self.task_id}:{step_id}:{revision}", self.task_id,
                                "step_completion_requested", request)
        return {"ok": True, "status": "pending_verification", "request": request,
                "revision": updated["revision"]}

    def finalize_step(self, *, verification: dict[str, Any] | None,
                      snapshot_sha256: str) -> dict[str, Any]:
        """Run program-side acceptance on the latest snapshot and commit only when valid."""
        state = self.state
        request = dict(state.pending_completion)
        if not request:
            return {"ok": True, "status": "no_pending_request"}
        evidence = dict(verification or {})
        evidence.setdefault("step_id", request["step_id"])
        status = str(evidence.get("status") or "not_verified")
        if evidence.get("snapshot_sha256") and evidence["snapshot_sha256"] != snapshot_sha256:
            status, evidence = "stale", {**evidence, "reason": "evidence predates the current snapshot"}
        if state.instruction_version != int(request.get("instruction_version") or 0):
            status, evidence = "stale", {**evidence, "reason": "instruction changed after completion request"}
        if status not in ("passed", "not_applicable"):
            result = {
                "ok": False, "status": status,
                "reason": evidence.get("reason") or "checks missing, failed or budget insufficient",
                "step_id": request["step_id"], "evidence": evidence,
            }
            self.mutate(lambda current: setattr(current, "pending_completion", {}),
                        expected_revision=state.revision)
            return result
        completed = request["step_id"]

        def mutate(current: TaskState) -> None:
            current.pending_completion = {}
            current.completed_refs.append(completed)
            current.artifact_refs.extend(request["artifact_refs"])
            current.verification = evidence
            current.completed_steps.append({
                "step_id": completed, "revision": current.revision,
                "instruction_version": current.instruction_version,
                "snapshot_sha256": snapshot_sha256, "evidence": evidence,
                "artifact_refs": list(request["artifact_refs"]),
            })
            for milestone in current.milestones:
                if milestone.get("id") == completed:
                    milestone["status"] = "done"
            remaining = [m for m in current.milestones if str(m.get("id")) not in current.completed_refs
                         and m.get("status") != "done"]
            current.current_step = dict(remaining[0]) if remaining else {}
            current.finished = not remaining
            current.next_action = str(current.current_step.get("objective") or "准备交付")

        updated = self.mutate(mutate, expected_revision=state.revision)
        if not updated.get("ok"):
            return {"ok": False, "status": "version_conflict", **updated}
        state = self.state
        self.store.replace_workset(self.task_id, completed, [])
        self.checkpoints.save(state, cursor=self._cursor(), snapshot_sha256=snapshot_sha256,
                              snapshot_ref=f"snapshot:{snapshot_sha256[:12]}",
                              evidence=[{"step_id": completed, **evidence}],
                              budget_ref=state.budget_ref, lease_until=self._lease_until())
        return {"ok": True, "status": "completed", "step_id": completed,
                "revision": updated["revision"], "next_step": state.current_step.get("id"),
                "finished": state.finished}

    def final_gate(self, *, snapshot_sha256: str) -> dict[str, Any]:
        """Program-owned delivery gate; model text and file changes cannot bypass it."""
        state = self.state
        if state.pending_completion:
            return {"ok": False, "status": "blocked", "reason": "step completion is still pending verification"}
        if not state.finished:
            return {"ok": False, "status": "blocked", "reason": "not all business steps completed"}
        completed = list(state.completed_steps)
        if not completed:
            return {"ok": False, "status": "blocked", "reason": "no verified step evidence"}
        for item in completed:
            evidence = dict(item.get("evidence") or {})
            if evidence.get("status") not in ("passed", "not_applicable"):
                return {"ok": False, "status": "blocked", "reason": f"step {item.get('step_id')} not verified"}
            if int(item.get("instruction_version") or 0) != state.instruction_version:
                return {"ok": False, "status": "blocked", "reason": "evidence predates a newer instruction"}
        if completed[-1].get("snapshot_sha256") != snapshot_sha256:
            return {"ok": False, "status": "blocked", "reason": "deliverable changed after the last verified snapshot"}
        gate = {"ok": True, "status": "ready_for_review", "snapshot_sha256": snapshot_sha256,
                "completed_steps": [item.get("step_id") for item in completed],
                "revision": state.revision, "instruction_version": state.instruction_version}

        def mutate(current: TaskState) -> None:
            current.final_gate = dict(gate)

        self.mutate(mutate, expected_revision=state.revision)
        return gate

    def _cursor(self) -> int:
        rows = self.store.pending_instructions(self.task_id, 0)
        return max([int(row["seq"]) for row in rows] or [0])

    def save_checkpoint(self, *, snapshot_sha256: str, snapshot_ref: str,
                        cursor: int | None = None, pending: list[dict[str, Any]] | None = None,
                        evidence: list[dict[str, Any]] | None = None, budget_ref: str = "") -> dict[str, Any]:
        try:
            checkpoint = self.checkpoints.save(
                self.state, cursor=self._cursor() if cursor is None else cursor,
                snapshot_sha256=snapshot_sha256, snapshot_ref=snapshot_ref,
                pending=pending, evidence=evidence, budget_ref=budget_ref or self.state.budget_ref,
                lease_until=self._lease_until(),
            )
        except LeaseConflict as exc:
            return {"ok": False, "error": "LEASE_CONFLICT", "reason": str(exc)}
        return {"ok": True, "checkpoint": checkpoint.to_dict()}

    def resume(self, *, authorize: Callable[[str, Any], bool] | None = None,
               expected_snapshot_sha256: str = "") -> dict[str, Any]:
        return self.checkpoints.resume(self.task_id, authorize=authorize,
                                       expected_snapshot_sha256=expected_snapshot_sha256)

    def submit_candidate(self, *, title: str, content: str, source_version: str,
                         evidence_refs: list[str]) -> dict[str, Any]:
        return self.memory.candidate(self.task_id, title=title, content=content,
                                     source_version=source_version, evidence_refs=evidence_refs,
                                     project=self.project)

    def snapshot(self) -> dict[str, Any]:
        candidates = self.store.candidates(status="pending_review", project=self.project) if self.project else []
        return {
            "task_id": self.task_id,
            "state": self.state.projection(),
            "metrics": list(self.metrics),
            "pending_candidates": [item["candidate_id"] for item in candidates],
            "estimated_tokens": sum(int(item.get("estimated_input_tokens") or 0) for item in self.metrics),
        }
