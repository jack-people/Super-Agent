"""Structured records exchanged between the program and the model.

Only ``TaskState`` projections are ever shown to the model.  Full history,
raw tool output and private reasoning stay outside the conversation.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from typing import Any

from ...domain.clock import now


def compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def content_hash(content: str | bytes) -> str:
    if isinstance(content, str):
        content = content.encode("utf-8")
    return hashlib.sha256(content).hexdigest()


@dataclass
class TaskState:
    task_id: str
    revision: int = 1
    instruction_version: int = 1
    goal: str = ""
    constraints: list[str] = field(default_factory=list)
    acceptance: list[str] = field(default_factory=list)
    milestones: list[dict[str, Any]] = field(default_factory=list)
    current_step: dict[str, Any] = field(default_factory=dict)
    completed_refs: list[str] = field(default_factory=list)
    decision_refs: list[str] = field(default_factory=list)
    artifact_refs: list[str] = field(default_factory=list)
    open_issues: list[str] = field(default_factory=list)
    next_action: str = ""
    readonly: bool = False
    budget_ref: str = ""
    verification: dict[str, Any] = field(default_factory=dict)
    required_checks: list[str] = field(default_factory=list)
    mutation_count: int = 0
    suspended: bool = False
    completed_steps: list[dict[str, Any]] = field(default_factory=list)
    pending_completion: dict[str, Any] = field(default_factory=dict)
    finished: bool = False
    final_gate: dict[str, Any] = field(default_factory=dict)
    workflow: dict[str, Any] = field(default_factory=dict)
    epoch: int = 0
    assignment: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "revision": self.revision,
            "instruction_version": self.instruction_version,
            "goal": self.goal,
            "constraints": list(self.constraints),
            "acceptance": list(self.acceptance),
            "milestones": list(self.milestones),
            "current_step": dict(self.current_step),
            "completed_refs": list(self.completed_refs),
            "decision_refs": list(self.decision_refs),
            "artifact_refs": list(self.artifact_refs),
            "open_issues": list(self.open_issues),
            "next_action": self.next_action,
            "readonly": self.readonly,
            "budget_ref": self.budget_ref,
            "verification": dict(self.verification),
            "required_checks": list(self.required_checks),
            "mutation_count": int(self.mutation_count),
            "suspended": bool(self.suspended),
            "completed_steps": [dict(item) for item in self.completed_steps],
            "pending_completion": dict(self.pending_completion),
            "finished": bool(self.finished),
            "final_gate": dict(self.final_gate),
            "workflow": dict(self.workflow),
            "epoch": int(self.epoch),
            "assignment": str(self.assignment),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "TaskState":
        return cls(
            task_id=str(payload["task_id"]),
            revision=int(payload.get("revision") or 1),
            instruction_version=int(payload.get("instruction_version") or 1),
            goal=str(payload.get("goal") or ""),
            constraints=[str(x) for x in payload.get("constraints") or []],
            acceptance=[str(x) for x in payload.get("acceptance") or []],
            milestones=[dict(x) for x in payload.get("milestones") or [] if isinstance(x, dict)],
            current_step=dict(payload.get("current_step") or {}),
            completed_refs=[str(x) for x in payload.get("completed_refs") or []],
            decision_refs=[str(x) for x in payload.get("decision_refs") or []],
            artifact_refs=[str(x) for x in payload.get("artifact_refs") or []],
            open_issues=[str(x) for x in payload.get("open_issues") or []],
            next_action=str(payload.get("next_action") or ""),
            readonly=bool(payload.get("readonly")),
            budget_ref=str(payload.get("budget_ref") or ""),
            verification=dict(payload.get("verification") or {}),
            required_checks=[str(x) for x in payload.get("required_checks") or [] if str(x).strip()],
            mutation_count=int(payload.get("mutation_count") or 0),
            suspended=bool(payload.get("suspended")),
            completed_steps=[dict(x) for x in payload.get("completed_steps") or [] if isinstance(x, dict)],
            pending_completion=dict(payload.get("pending_completion") or {}),
            finished=bool(payload.get("finished")),
            final_gate=dict(payload.get("final_gate") or {}),
            workflow=dict(payload.get("workflow") or {}),
            epoch=int(payload.get("epoch") or 0),
            assignment=str(payload.get("assignment") or ""),
            updated_at=str(payload.get("updated_at") or ""),
        )

    def projection(self) -> dict[str, Any]:
        """The bounded state view handed to the model; no raw evidence is included.

        For a v2 execution book the full approved document is stored once in the
        persisted state but never inlined into every request: only the index
        (step/case/criteria statuses) is projected, and the working-set builder
        attaches the current step's full text deterministically.
        """
        workflow = {key: value for key, value in self.workflow.items() if key != "plan"} \
            if self.workflow else {}
        return {
            "task_id": self.task_id,
            "revision": self.revision,
            "instruction_version": self.instruction_version,
            "goal": self.goal,
            "constraints": list(self.constraints),
            "acceptance": list(self.acceptance),
            "milestones": list(self.milestones),
            "current_step": dict(self.current_step),
            "completed_refs": list(self.completed_refs),
            "open_issues": list(self.open_issues),
            "next_action": self.next_action,
            "readonly": self.readonly,
            "finished": self.finished,
            "suspended": self.suspended,
            "required_checks": list(self.required_checks),
            **({"workflow": workflow} if workflow else {}),
        }


@dataclass
class InfoObject:
    object_id: str
    task_id: str
    source_step: str
    info_type: str
    content_ref: str
    source_version: str
    content_sha256: str
    summary: str
    recoverable: bool = True
    est_tokens: int = 0
    last_access: str = ""
    retention: str = "temporary"
    status: str = "valid"
    content: str = ""
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "object_id": self.object_id,
            "task_id": self.task_id,
            "source_step": self.source_step,
            "info_type": self.info_type,
            "content_ref": self.content_ref,
            "source_version": self.source_version,
            "content_sha256": self.content_sha256,
            "summary": self.summary,
            "recoverable": int(self.recoverable),
            "est_tokens": self.est_tokens,
            "last_access": self.last_access,
            "retention": self.retention,
            "status": self.status,
            "content": self.content,
            "created_at": self.created_at,
        }

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "InfoObject":
        return cls(
            object_id=str(row["object_id"]),
            task_id=str(row["task_id"]),
            source_step=str(row.get("source_step") or ""),
            info_type=str(row.get("info_type") or ""),
            content_ref=str(row.get("content_ref") or ""),
            source_version=str(row.get("source_version") or ""),
            content_sha256=str(row.get("content_sha256") or ""),
            summary=str(row.get("summary") or ""),
            recoverable=bool(row.get("recoverable")),
            est_tokens=int(row.get("est_tokens") or 0),
            last_access=str(row.get("last_access") or ""),
            retention=str(row.get("retention") or "temporary"),
            status=str(row.get("status") or "valid"),
            content=str(row.get("content") or ""),
            created_at=str(row.get("created_at") or ""),
        )

    def index_entry(self) -> dict[str, Any]:
        return {
            "id": self.object_id,
            "type": self.info_type,
            "source_step": self.source_step,
            "version": self.source_version,
            "summary": self.summary,
            "status": self.status,
            "est_tokens": self.est_tokens,
        }


@dataclass(frozen=True)
class Dependency:
    task_id: str
    src: str
    dst: str
    dst_version: str
    relation: str
    strength: str = "soft"
    origin: str = "model"
    reason: str = ""
    status: str = "active"

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id, "src": self.src, "dst": self.dst,
            "dst_version": self.dst_version, "relation": self.relation,
            "strength": self.strength, "origin": self.origin,
            "reason": self.reason, "status": self.status,
        }


@dataclass(frozen=True)
class WorkItem:
    task_id: str
    step_id: str
    info_id: str
    level: str = "L0"
    loaded_turn: int = 0
    est_tokens: int = 0
    expires_step: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id, "step_id": self.step_id,
            "info_id": self.info_id, "level": self.level,
            "loaded_turn": self.loaded_turn, "est_tokens": self.est_tokens,
            "expires_step": self.expires_step,
        }


def _load_pressure(raw: Any) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


@dataclass
class Checkpoint:
    task_id: str
    revision: int
    cursor: int
    lease_owner: str
    lease_until: str
    snapshot_sha256: str
    snapshot_ref: str
    pending: list[dict[str, Any]] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)
    budget_ref: str = ""
    next_action: str = ""
    last_seq: int = 0
    assignment: str = ""
    epoch: int = 0
    tools_version: str = ""
    prompt_version: str = ""
    created_at: str = ""
    # P2-2: reconstruction boundary metadata (all additive; legacy rows default empty).
    project: str = ""
    state_revision: int = 0
    workset_ref: str = ""
    base_ref: str = ""
    tools_ref: str = ""
    history_ref: str = ""
    pressure_json: str = "{}"
    checkpoint_version: int = 4

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id, "revision": self.revision,
            "cursor": self.cursor, "lease_owner": self.lease_owner,
            "lease_until": self.lease_until,
            "snapshot_sha256": self.snapshot_sha256,
            "snapshot_ref": self.snapshot_ref,
            "pending": list(self.pending), "evidence": list(self.evidence),
            "budget_ref": self.budget_ref, "next_action": self.next_action,
            "last_seq": int(self.last_seq), "assignment": self.assignment,
            "epoch": int(self.epoch), "tools_version": self.tools_version,
            "prompt_version": self.prompt_version,
            "created_at": self.created_at,
            "project": self.project,
            "state_revision": int(self.state_revision),
            "workset_ref": self.workset_ref,
            "base_ref": self.base_ref,
            "tools_ref": self.tools_ref,
            "history_ref": self.history_ref,
            "pressure": _load_pressure(self.pressure_json),
            "checkpoint_version": int(self.checkpoint_version),
        }

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "Checkpoint":
        try:
            pending = json.loads(row.get("pending_json") or "[]")
        except (TypeError, ValueError):
            pending = []
        try:
            evidence = json.loads(row.get("evidence_json") or "[]")
        except (TypeError, ValueError):
            evidence = []
        return cls(
            task_id=str(row["task_id"]), revision=int(row.get("revision") or 0),
            cursor=int(row.get("cursor") or 0),
            lease_owner=str(row.get("lease_owner") or ""),
            lease_until=str(row.get("lease_until") or ""),
            snapshot_sha256=str(row.get("snapshot_sha256") or ""),
            snapshot_ref=str(row.get("snapshot_ref") or ""),
            pending=pending if isinstance(pending, list) else [],
            evidence=evidence if isinstance(evidence, list) else [],
            budget_ref=str(row.get("budget_ref") or ""),
            next_action=str(row.get("next_action") or ""),
            last_seq=int(row.get("last_seq") or 0),
            assignment=str(row.get("assignment") or ""),
            epoch=int(row.get("epoch") or 0),
            tools_version=str(row.get("tools_version") or ""),
            prompt_version=str(row.get("prompt_version") or ""),
            created_at=str(row.get("created_at") or ""),
            project=str(row.get("project") or ""),
            state_revision=int(row.get("state_revision") or 0),
            workset_ref=str(row.get("workset_ref") or ""),
            base_ref=str(row.get("base_ref") or ""),
            tools_ref=str(row.get("tools_ref") or ""),
            history_ref=str(row.get("history_ref") or ""),
            pressure_json=str(row.get("pressure_json") or "{}"),
            checkpoint_version=int(row.get("checkpoint_version") or 4),
        )


@dataclass
class MemoryCandidate:
    candidate_id: str
    task_id: str
    project: str
    title: str
    content: str
    source_version: str
    evidence_refs: list[str]
    status: str = "pending_review"
    created_at: str = field(default_factory=now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id, "task_id": self.task_id,
            "project": self.project, "title": self.title,
            "content": self.content, "source_version": self.source_version,
            "evidence_refs": list(self.evidence_refs),
            "status": self.status, "created_at": self.created_at,
        }
