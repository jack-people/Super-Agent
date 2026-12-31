"""Version-2 approved execution book: normalize, validate, project and verify.

A v2 execution book is the single approved document for a task: goals, numbered
requirements and criteria, dependency-ordered steps and executable cases.  The
program owns validation, digest, projection and evidence checks; the model may
only propose content.  Approval, permissions, pass states and evidence results
supplied by a model are rejected, never trusted.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .context_builder import redact_sensitive_text
from . import acceptance_contract as contracts

SCHEMA_VERSION = 2
MAX_DOCUMENT_BYTES = 64 * 1024
MAX_STEPS = 40
MAX_CASES = 80
MAX_REQUIREMENTS = 40
ALLOWED_METHODS = ("inspect", "test", "compile")
# Historical profiles remain readable. New plans can delegate the method entirely.
ALLOWED_PROFILES = ("python_compile", "python_unittest", "inspect", "dashboard_dom", "verifier")

_SHORT_TEXT = 600
_LONG_TEXT = 1200
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,39}$")
_PATH_RE = re.compile(r"^[A-Za-z0-9._\-/]+$")
_FORBIDDEN_KEYS = frozenset({
    "approved", "approval", "approved_by", "version", "source_hash", "allow_checks",
    "status", "passed", "pass", "permissions", "evidence_results", "confirmed",
    "round", "workflow", "result", "verified", "executed",
})
_CASE_FAILURE_CODES = {
    "failed": "CASE_FAILED",
    "error": "CASE_ERROR",
    "unsupported": "CASE_UNSUPPORTED",
    "denied": "CASE_DENIED",
    "zero_tests": "ZERO_TESTS",
    "all_skipped": "ALL_SKIPPED",
    "missing_tests": "MISSING_TESTS",
    "timeout": "CASE_TIMEOUT",
    "dependency_missing": "DEPENDENCY_MISSING",
    "not_verified": "CASE_UNVERIFIED",
    "skipped": "CASE_SKIPPED",
}


class ExecutionBookError(ValueError):
    """A proposal or stored document violates the execution-book contract."""


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def plan_digest(plan: dict[str, Any]) -> str:
    """Digest over every normalized field except the version itself."""
    body = {key: value for key, value in plan.items() if key != "version"}
    # Older workers must reject a book that requires a runner they lack.
    if any(isinstance(c, dict) and isinstance(c.get("contract"), dict)
           and "mode" in c["contract"] for c in body.get("cases", [])):
        return digest([contracts.CLAUSE_RUNNER, body])
    if any(isinstance(c, dict) and "contract" in c for c in body.get("cases", [])):
        return digest([contracts.RUNNER, body])
    return digest(body)


def _validated_contract(case, path):
    try:
        return contracts.validate(case["contract"], case["profile"], case["actions"])
    except ValueError as exc:
        raise ExecutionBookError(f"{path}.contract: {exc}") from exc


def label(plan: dict[str, Any]) -> str:
    return f"V{plan['number']}-{plan['version'][:10]}"


# -- normalization -----------------------------------------------------------

def _reject_forbidden(value: Any, path: str = "") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in _FORBIDDEN_KEYS:
                raise ExecutionBookError(f"{path or 'document'}.{key}: 模型不得提供审批、权限、通过状态或证据字段")
            _reject_forbidden(item, f"{path}.{key}" if path else str(key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_forbidden(item, f"{path}[{index}]")


def _text(value: Any, limit: int, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ExecutionBookError(f"{path}: 必须是非空字符串")
    raw = value.strip()
    if len(raw) > limit:
        raise ExecutionBookError(f"{path}: 超过 {limit} 字符上限")
    return redact_sensitive_text(raw, max_chars=limit)


def _string_list(value: Any, limit: int, max_items: int, path: str, *,
                 allow_empty: bool = True) -> list[str]:
    if value is None:
        value = []
    if not isinstance(value, list):
        raise ExecutionBookError(f"{path}: 必须是字符串数组")
    if not allow_empty and not value:
        raise ExecutionBookError(f"{path}: 不能为空")
    if len(value) > max_items:
        raise ExecutionBookError(f"{path}: 最多 {max_items} 项")
    out: list[str] = []
    for index, item in enumerate(value):
        out.append(_text(item, limit, f"{path}[{index}]"))
    return out


def _temp_id(item: dict[str, Any], fallback: str, path: str) -> str:
    value = item.get("id")
    if value is None:
        return fallback
    if not isinstance(value, str) or not _ID_RE.fullmatch(value.strip()):
        raise ExecutionBookError(f"{path}.id: 标识必须由字母、数字、点、短横或下划线组成")
    return value.strip()


def _unique(ids: list[str], kind: str) -> None:
    seen: set[str] = set()
    for value in ids:
        if value in seen:
            raise ExecutionBookError(f"{kind}: 重复编号 {value}")
        seen.add(value)


def _artifacts(value: Any, path: str) -> list[str]:
    items = _string_list(value, 200, 30, path)
    out: list[str] = []
    for index, item in enumerate(items):
        normalized = item.replace("\\", "/")
        if (normalized.startswith("/") or ".." in normalized.split("/") or not _PATH_RE.fullmatch(normalized)
                or re.match(r"^[A-Za-z]:", normalized)):
            raise ExecutionBookError(f"{path}[{index}]: 产物路径越界或包含非法字符")
        out.append(normalized)
    return out


def _topological_steps(step_entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Stable topological order: dependencies first, ties by document order."""
    index_by_id = {entry["temp"]: index for index, entry in enumerate(step_entries)}
    indegree = {entry["temp"]: 0 for entry in step_entries}
    dependents: dict[str, list[str]] = {entry["temp"]: [] for entry in step_entries}
    for entry in step_entries:
        for dep in entry["requires"]:
            if dep not in index_by_id:
                raise ExecutionBookError(f"steps.{entry['temp']}.requires: 未知引用 {dep}")
            if dep == entry["temp"]:
                raise ExecutionBookError(f"steps.{entry['temp']}.requires: 步骤不得依赖自身")
            dependents[dep].append(entry["temp"])
            indegree[entry["temp"]] += 1
    ready = sorted([sid for sid, degree in indegree.items() if degree == 0],
                   key=lambda sid: index_by_id[sid])
    order: list[dict[str, Any]] = []
    while ready:
        current = ready.pop(0)
        order.append(next(entry for entry in step_entries if entry["temp"] == current))
        for child in dependents[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
                ready.sort(key=lambda sid: index_by_id[sid])
    if len(order) != len(step_entries):
        cyclic = sorted(sid for sid, degree in indegree.items() if degree > 0)
        raise ExecutionBookError("steps.requires: 存在依赖环 " + ",".join(cyclic))
    return order


def normalize(data: Any, number: int, event_id: str) -> dict[str, Any]:
    """Validate a model proposal and return the canonical approved-content record."""
    if not isinstance(data, dict):
        raise ExecutionBookError("document: 必须是 JSON 对象")
    _reject_forbidden(data)
    if type(number) is not int or number < 1:
        raise ExecutionBookError("number: 版本号必须为正整数")
    plan: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "number": number,
        "goal": _text(data.get("goal"), _SHORT_TEXT, "goal"),
        "current": _text(data.get("current"), _SHORT_TEXT, "current"),
        "scope": _text(data.get("scope"), _SHORT_TEXT, "scope"),
        "delivery": _text(data.get("delivery"), _SHORT_TEXT, "delivery"),
        "questions": _string_list(data.get("questions"), _SHORT_TEXT, 20, "questions"),
    }

    raw_requirements = data.get("requirements")
    if not isinstance(raw_requirements, list) or not raw_requirements:
        raise ExecutionBookError("requirements: 至少需要一项需求")
    if len(raw_requirements) > MAX_REQUIREMENTS:
        raise ExecutionBookError(f"requirements: 最多 {MAX_REQUIREMENTS} 项")
    flat_criteria = data.get("criteria")
    if flat_criteria is not None and not isinstance(flat_criteria, list):
        raise ExecutionBookError("criteria: 必须是数组")

    req_entries: list[dict[str, str]] = []
    criterion_entries: list[dict[str, str]] = []
    for index, raw in enumerate(raw_requirements, 1):
        path = f"requirements[{index - 1}]"
        if not isinstance(raw, dict):
            raise ExecutionBookError(f"{path}: 必须是对象")
        req_temp = _temp_id(raw, f"R{index}", path)
        req_text = _text(raw.get("text"), _SHORT_TEXT, f"{path}.text")
        req_entries.append({"temp": req_temp, "text": req_text})
        nested = raw.get("criteria")
        if flat_criteria is not None and nested not in (None, []):
            raise ExecutionBookError(f"{path}: requirements.criteria 与 criteria 只能提供一种")
        if flat_criteria is not None:
            continue
        if not isinstance(nested, list) or not nested:
            raise ExecutionBookError(f"{path}.criteria: 每项需求至少需要一条验收标准")
        for sub_index, item in enumerate(nested, 1):
            sub_path = f"{path}.criteria[{sub_index - 1}]"
            if not isinstance(item, dict):
                raise ExecutionBookError(f"{sub_path}: 必须是对象")
            criterion_entries.append(_criterion(item, sub_path, req_temp,
                                                f"{req_temp}-C{sub_index}"))
    if flat_criteria is not None:
        if not flat_criteria:
            raise ExecutionBookError("criteria: 至少需要一条验收标准")
        for index, item in enumerate(flat_criteria, 1):
            path = f"criteria[{index - 1}]"
            if not isinstance(item, dict):
                raise ExecutionBookError(f"{path}: 必须是对象")
            requirement = item.get("requirement")
            if not isinstance(requirement, str) or not requirement.strip():
                raise ExecutionBookError(f"{path}.requirement: 必须引用需求临时编号")
            criterion_entries.append(_criterion(item, path, requirement.strip(), f"AC{index}"))

    _unique([entry["temp"] for entry in req_entries], "requirements")
    _unique([entry["temp"] for entry in criterion_entries], "criteria")
    req_temps = {entry["temp"] for entry in req_entries}
    for entry in criterion_entries:
        if entry["requirement"] not in req_temps:
            raise ExecutionBookError(
                f"criteria.{entry['temp']}.requirement: 未知引用 {entry['requirement']}")

    raw_cases = data.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ExecutionBookError("cases: 至少需要一条可执行用例")
    if len(raw_cases) > MAX_CASES:
        raise ExecutionBookError(f"cases: 最多 {MAX_CASES} 条")
    case_entries: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_cases, 1):
        path = f"cases[{index - 1}]"
        if not isinstance(raw, dict):
            raise ExecutionBookError(f"{path}: 必须是对象")
        criterion = raw.get("criterion")
        if not isinstance(criterion, str) or not criterion.strip():
            raise ExecutionBookError(f"{path}.criterion: 必须引用验收标准临时编号")
        profile = raw.get("profile", "verifier")
        if profile not in ALLOWED_PROFILES:
            raise ExecutionBookError(
                f"{path}.profile: 不支持的检查方式 {profile!r}，允许 {','.join(ALLOWED_PROFILES)}")
        case_entries.append({
            "temp": _temp_id(raw, f"T{index}", path),
            "criterion": criterion.strip(),
            "preconditions": _string_list(raw.get("preconditions"), _SHORT_TEXT, 20,
                                          f"{path}.preconditions"),
            "actions": _string_list(raw.get("actions"), _SHORT_TEXT, 20, f"{path}.actions",
                                    allow_empty=False),
            "expected": _text(raw.get("expected"), _LONG_TEXT, f"{path}.expected"),
            "evidence": _text(raw.get("evidence"), _LONG_TEXT, f"{path}.evidence"),
            "profile": profile,
        })
        if "contract" in raw:
            case_entries[-1]["contract"] = _validated_contract(raw, path)
            try:
                contracts.check_coverage(case_entries[-1])
            except ValueError as exc:
                raise ExecutionBookError(f"{path}.contract: {exc}") from exc
    _unique([entry["temp"] for entry in case_entries], "cases")
    criterion_temps = {entry["temp"] for entry in criterion_entries}
    for entry in case_entries:
        if entry["criterion"] not in criterion_temps:
            raise ExecutionBookError(f"cases.{entry['temp']}.criterion: 未知引用 {entry['criterion']}")
    covered_criteria = {entry["criterion"] for entry in case_entries}
    for entry in criterion_entries:
        if entry["temp"] not in covered_criteria:
            raise ExecutionBookError(f"criteria.{entry['temp']}: 缺少可执行用例")

    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ExecutionBookError("steps: 至少需要一个实施步骤")
    if len(raw_steps) > MAX_STEPS:
        raise ExecutionBookError(f"steps: 最多 {MAX_STEPS} 个步骤")
    step_entries: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_steps, 1):
        path = f"steps[{index - 1}]"
        if not isinstance(raw, dict):
            raise ExecutionBookError(f"{path}: 必须是对象")
        case_ids = _string_list(raw.get("case_ids"), 40, MAX_CASES, f"{path}.case_ids",
                                allow_empty=False)
        for case_id in case_ids:
            if case_id not in {entry["temp"] for entry in case_entries}:
                raise ExecutionBookError(f"{path}.case_ids: 未知引用 {case_id}")
        step_entries.append({
            "temp": _temp_id(raw, f"P{index}", path),
            "objective": _text(raw.get("objective"), _SHORT_TEXT, f"{path}.objective"),
            "requires": _string_list(raw.get("requires"), 40, MAX_STEPS, f"{path}.requires"),
            "artifacts": _artifacts(raw.get("artifacts"), f"{path}.artifacts"),
            "case_ids": case_ids,
        })
    _unique([entry["temp"] for entry in step_entries], "steps")
    ordered_steps = _topological_steps(step_entries)
    used_cases = {case_id for entry in ordered_steps for case_id in entry["case_ids"]}
    for entry in case_entries:
        if entry["temp"] not in used_cases:
            raise ExecutionBookError(f"cases.{entry['temp']}: 未归属任何步骤")

    req_map = {entry["temp"]: f"REQ{index:02}" for index, entry in enumerate(req_entries, 1)}
    criterion_map = {entry["temp"]: f"AC{index:02}"
                     for index, entry in enumerate(criterion_entries, 1)}
    case_map = {entry["temp"]: f"TC{index:02}" for index, entry in enumerate(case_entries, 1)}
    step_map = {entry["temp"]: f"S{index:02}" for index, entry in enumerate(ordered_steps, 1)}

    plan["requirements"] = [{"id": req_map[entry["temp"]], "text": entry["text"]}
                            for entry in req_entries]
    plan["criteria"] = [{
        "id": criterion_map[entry["temp"]], "requirement": req_map[entry["requirement"]],
        "method": entry["method"], "verify": entry["verify"], "expected": entry["expected"],
    } for entry in criterion_entries]
    plan["cases"] = [{
        "id": case_map[entry["temp"]], "criterion": criterion_map[entry["criterion"]],
        "preconditions": entry["preconditions"], "actions": entry["actions"],
        "verification": contracts.verification(entry),
        "expected": entry["expected"], "evidence": entry["evidence"], "profile": entry["profile"],
        **({"contract": entry["contract"]} if "contract" in entry else {}),
    } for entry in case_entries]
    plan["steps"] = [{
        "id": step_map[entry["temp"]], "objective": entry["objective"],
        "requires": [step_map[dep] for dep in entry["requires"]],
        "artifacts": entry["artifacts"],
        "case_ids": [case_map[case_id] for case_id in entry["case_ids"]],
    } for entry in ordered_steps]
    plan["source_hash"] = digest(event_id)
    plan["allow_checks"] = True
    _check_size(plan)
    plan["version"] = plan_digest(plan)
    validate_plan(plan)
    return plan


def _criterion(item: dict[str, Any], path: str, requirement: str, fallback: str) -> dict[str, str]:
    method = item.get("method")
    if method not in ALLOWED_METHODS:
        raise ExecutionBookError(f"{path}.method: 仅支持 {','.join(ALLOWED_METHODS)}")
    return {
        "temp": _temp_id(item, fallback, path),
        "requirement": requirement,
        "method": method,
        "verify": _text(item.get("verify"), _SHORT_TEXT, f"{path}.verify"),
        "expected": _text(item.get("expected"), _SHORT_TEXT, f"{path}.expected"),
    }


def _check_size(plan: dict[str, Any]) -> None:
    size = len(json.dumps(plan, ensure_ascii=False).encode("utf-8"))
    if size > MAX_DOCUMENT_BYTES:
        raise ExecutionBookError(
            f"document: 执行书大小 {size} 字节超过 {MAX_DOCUMENT_BYTES} 字节上限")


def validate_plan(plan: Any) -> dict[str, Any]:
    """Re-validate a stored canonical plan and its digest before use or approval."""
    if not isinstance(plan, dict):
        raise ExecutionBookError("document: 必须是 JSON 对象")
    if plan.get("schema_version") != SCHEMA_VERSION:
        raise ExecutionBookError("schema_version: 不是 v2 任务执行书")
    for key in ("goal", "current", "scope", "delivery"):
        if not isinstance(plan.get(key), str) or not plan[key].strip():
            raise ExecutionBookError(f"{key}: 缺失")
    if not isinstance(plan.get("questions"), list):
        raise ExecutionBookError("questions: 必须是数组")
    requirements = plan.get("requirements")
    criteria = plan.get("criteria")
    steps = plan.get("steps")
    cases = plan.get("cases")
    for name, value, limit in (("requirements", requirements, MAX_REQUIREMENTS),
                               ("criteria", criteria, MAX_CASES * 4),
                               ("steps", steps, MAX_STEPS), ("cases", cases, MAX_CASES)):
        if not isinstance(value, list) or not value:
            raise ExecutionBookError(f"{name}: 缺失或为空")
        if len(value) > limit:
            raise ExecutionBookError(f"{name}: 超过条数上限")
    req_ids = [str(item.get("id")) for item in requirements if isinstance(item, dict)]
    ac_ids = [str(item.get("id")) for item in criteria if isinstance(item, dict)]
    tc_ids = [str(item.get("id")) for item in cases if isinstance(item, dict)]
    step_ids = [str(item.get("id")) for item in steps if isinstance(item, dict)]
    if len(req_ids) != len(requirements) or len(ac_ids) != len(criteria) \
            or len(tc_ids) != len(cases) or len(step_ids) != len(steps):
        raise ExecutionBookError("document: 条目必须是带编号的对象")
    _unique(req_ids, "requirements")
    _unique(ac_ids, "criteria")
    _unique(tc_ids, "cases")
    _unique(step_ids, "steps")
    req_set, ac_set, tc_set, step_set = set(req_ids), set(ac_ids), set(tc_ids), set(step_ids)
    covered_req: set[str] = set()
    for ac in criteria:
        if ac.get("requirement") not in req_set:
            raise ExecutionBookError(f"criteria.{ac.get('id')}: 未知需求引用")
        if ac.get("method") not in ALLOWED_METHODS:
            raise ExecutionBookError(f"criteria.{ac.get('id')}: 无效验收方式")
        for key in ("verify", "expected"):
            if not isinstance(ac.get(key), str) or not ac[key].strip():
                raise ExecutionBookError(f"criteria.{ac.get('id')}.{key}: 缺失")
        covered_req.add(ac["requirement"])
    for rid in req_ids:
        if rid not in covered_req:
            raise ExecutionBookError(f"requirements.{rid}: 缺少验收标准")
    covered_ac: set[str] = set()
    for case in cases:
        if case.get("criterion") not in ac_set:
            raise ExecutionBookError(f"cases.{case.get('id')}: 未知标准引用")
        if case.get("profile") not in ALLOWED_PROFILES:
            raise ExecutionBookError(f"cases.{case.get('id')}: 不支持的检查方式")
        if not isinstance(case.get("actions"), list) or not case["actions"]:
            raise ExecutionBookError(f"cases.{case.get('id')}.actions: 缺失")
        for key in ("expected", "evidence"):
            if not isinstance(case.get(key), str) or not case[key].strip():
                raise ExecutionBookError(f"cases.{case.get('id')}.{key}: 缺失")
        if "contract" in case:
            _validated_contract(case, f"cases.{case['id']}")
        if "verification" in case or "mode" in case.get("contract", {}):
            if case.get("verification") != contracts.verification(case):
                raise ExecutionBookError("用例的取证范围与确认条件不一致")
            try:
                contracts.check_coverage(case)
            except ValueError as exc:
                raise ExecutionBookError(str(exc)) from exc
        covered_ac.add(case["criterion"])
    for ac_id in ac_ids:
        if ac_id not in covered_ac:
            raise ExecutionBookError(f"criteria.{ac_id}: 缺少可执行用例")
    seen_steps: set[str] = set()
    used_cases: set[str] = set()
    for step in steps:
        sid = step.get("id")
        if not isinstance(step.get("objective"), str) or not step["objective"].strip():
            raise ExecutionBookError(f"steps.{sid}.objective: 缺失")
        requires = step.get("requires")
        if not isinstance(requires, list):
            raise ExecutionBookError(f"steps.{sid}.requires: 必须是数组")
        for dep in requires:
            if dep not in step_set:
                raise ExecutionBookError(f"steps.{sid}.requires: 未知引用 {dep}")
            if dep == sid:
                raise ExecutionBookError(f"steps.{sid}.requires: 步骤不得依赖自身")
            if dep not in seen_steps:
                raise ExecutionBookError(f"steps.{sid}.requires: 依赖 {dep} 未排在前面或存在环")
        case_ids = step.get("case_ids")
        if not isinstance(case_ids, list) or not case_ids:
            raise ExecutionBookError(f"steps.{sid}.case_ids: 每个步骤至少需要一条用例")
        for case_id in case_ids:
            if case_id not in tc_set:
                raise ExecutionBookError(f"steps.{sid}.case_ids: 未知引用 {case_id}")
            used_cases.add(case_id)
        for path in step.get("artifacts") or []:
            if not isinstance(path, str) or path.startswith("/") or ".." in path.split("/") \
                    or not _PATH_RE.fullmatch(path):
                raise ExecutionBookError(f"steps.{sid}.artifacts: 产物路径越界")
        seen_steps.add(sid)
    for tc_id in tc_ids:
        if tc_id not in used_cases:
            raise ExecutionBookError(f"cases.{tc_id}: 未归属任何步骤")
    _check_size(plan)
    if plan.get("version") != plan_digest(plan):
        raise ExecutionBookError("version: 摘要与内容不符，执行书可能已被改动")
    return plan


# -- approval ----------------------------------------------------------------

def approved(state: Any) -> dict[str, Any] | None:
    if not isinstance(state, dict) or state.get("status") != "approved":
        return None
    plan = state.get("plan")
    if not isinstance(plan, dict) or plan.get("schema_version") != SCHEMA_VERSION:
        return None
    if state.get("reply") != "确认需求 " + label(plan):
        return None
    try:
        validate_plan(plan)
    except (ExecutionBookError, KeyError, TypeError):
        return None
    if plan.get("questions"):
        return None
    return plan


def workflow(plan: dict[str, Any], phase: str, approval_event: str | None = None) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "phase": phase, "version": plan["version"], "number": plan["number"],
        "approval_event": approval_event, "approved": bool(approval_event),
        "steps": {step["id"]: "pending" for step in plan["steps"]},
        "step_order": [step["id"] for step in plan["steps"]],
        "cases": {case["id"]: "pending" for case in plan["cases"]},
        "criteria": {ac["id"]: "pending" for ac in plan["criteria"]},
        "round": 0, "issues": [],
    }


def load_approved_plan(workflow_state: Any) -> dict[str, Any]:
    """Return the bound plan only when the workflow index and digest agree."""
    if not isinstance(workflow_state, dict) or workflow_state.get("schema_version") != SCHEMA_VERSION:
        raise ExecutionBookError("workflow: 不是 v2 执行书绑定")
    if not workflow_state.get("approval_event"):
        raise ExecutionBookError("workflow: 缺少审批事件")
    plan = workflow_state.get("plan")
    validate_plan(plan)
    if plan["version"] != workflow_state.get("version"):
        raise ExecutionBookError("workflow: 批准版本与执行书不一致")
    return plan


# -- rendering ---------------------------------------------------------------

def _cell(value: str) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def render(plan: dict[str, Any]) -> str:
    lines = [f"# 任务执行书 {label(plan)}", "", f"- 版本：V{plan['number']}",
             f"- 摘要：{plan['version']}", "", "## 目标与范围", "",
             "目标　" + plan["goal"], "现状　" + plan["current"],
             "范围与限制　" + plan["scope"], "交付物　" + plan["delivery"], "",
             "## 待确认事项", ""]
    if plan.get("questions"):
        lines.extend("- " + item for item in plan["questions"])
    else:
        lines.append("无")
    lines.extend(["", "## 需求与验收标准", "", "| 需求 | 可观察行为 | 验收标准 |", "|---|---|---|"])
    for req in plan["requirements"]:
        criteria = [ac for ac in plan["criteria"] if ac["requirement"] == req["id"]]
        for index, ac in enumerate(criteria):
            requirement = req["id"] + "　" + _cell(req["text"]) if index == 0 else ""
            lines.append(f"| {requirement} | {_cell(ac['expected'])} | "
                         f"{ac['id']} [{ac['method']}] {_cell(ac['verify'])} → {_cell(ac['expected'])} |")
    lines.extend(["", "## 实施步骤", "", "| 步骤 | 前置 | 要完成的工作与交付物 | 关联用例 | 退出条件 |",
                  "|---|---|---|---|---|"])
    for step in plan["steps"]:
        requires = "、".join(step["requires"]) or "无"
        artifacts = "；交付 " + "、".join(step["artifacts"]) if step["artifacts"] else ""
        lines.append(f"| {step['id']} | {requires} | {_cell(step['objective'])}{_cell(artifacts)} | "
                     f"{'、'.join(step['case_ids'])} | {'、'.join(step['case_ids'])} 全部通过 |")
    lines.extend(["", "## 测试用例", "", "| 用例 | 关联标准 | 条件与操作 | 预期结果 | 证据 | 检查方式 |",
                  "|---|---|---|---|---|---|"])
    for case in plan["cases"]:
        operation = "；".join([
            *(["前置：" + "；".join(case["preconditions"])] if case["preconditions"] else []),
            "操作：" + " → ".join(case["actions"]),
        ])
        lines.append(f"| {case['id']} | {case['criterion']} | {_cell(operation)} | "
                     f"{_cell(case['expected'])} | {_cell(case['evidence'])} | {case['profile']} |")
    for case in plan["cases"]:
        if "verification" in case:
            mode = {"review": "原用例与独立评审", "supplement": "独立检查及原用例评审",
                    "complete": "逐项独立判定，交付时复核原文"}[case["verification"]]
            lines.extend(["", f"**{case['id']} 取证方式**　{mode}"])
        if "contract" in case:
            contract = case["contract"]
            lines.extend(["", f"### {case['id']} 独立检查（每组重复 {contract['repeat']} 次）", ""])
            for ref, obj in contract.get("subjects", {}).items():
                lines.append(f"- {ref}　{_cell(obj['role'])}，可访问名称为 {_cell(obj['name'])}")
            for index, step in enumerate(contract["steps"], 1):
                operation_name = (f"动作 {step['action']}（{_cell(case['actions'][step['action'] - 1])}）"
                                  if step["action"] else "前置观察")
                fields = json.dumps({k: v for k, v in step.items() if k != "action"}, ensure_ascii=False)
                lines.append(f"{index}. {operation_name}　{_cell(fields)}")
    lines.append("")
    if plan.get("questions"):
        lines.append("请先补充以下信息：")
        lines.extend(plan["questions"])
    else:
        lines.append("如需修改，请直接回复意见。通过请回复「确认需求 " + label(plan) + "」。")
    return "\n".join(lines)


def _step_status_text(flow: dict[str, Any], step_id: str) -> str:
    statuses = flow.get("steps") or {}
    parts = []
    for sid in flow.get("step_order") or list(statuses):
        status = statuses.get(sid, "pending")
        text = {"done": "已通过", "in_progress": "执行中", "blocked": "已阻塞"}.get(status, "待执行")
        parts.append(f"{sid} {text}")
    return "；".join(parts)


def project_step(plan: dict[str, Any], step_id: str) -> dict[str, Any]:
    step = next((item for item in plan["steps"] if item["id"] == step_id), None)
    if step is None:
        return {}
    case_ids = set(step["case_ids"])
    cases = [dict(case) for case in plan["cases"] if case["id"] in case_ids]
    criterion_ids = {case["criterion"] for case in cases}
    criteria = [dict(ac) for ac in plan["criteria"] if ac["id"] in criterion_ids]
    requirement_ids = {ac["requirement"] for ac in criteria}
    requirements = [dict(req) for req in plan["requirements"] if req["id"] in requirement_ids]
    return {"step": dict(step), "requirements": requirements, "criteria": criteria, "cases": cases}


def step_by_id(plan: dict[str, Any], step_id: str) -> dict[str, Any] | None:
    return next((step for step in plan.get("steps") or [] if step.get("id") == step_id), None)


def cases_for(plan: dict[str, Any], case_ids: list[str] | None) -> list[dict[str, Any]]:
    wanted = set(case_ids or [])
    return [dict(case) for case in plan.get("cases") or [] if case["id"] in wanted]


def profiles_for(plan: dict[str, Any], case_ids: list[str] | None) -> list[str]:
    out: list[str] = []
    for case in cases_for(plan, case_ids):
        if case["profile"] not in out:
            out.append(case["profile"])
    return out


def initial_progress(plan: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any], list[str]]:
    """Milestones, first current step and required checks derived from approved steps."""
    milestones = [{
        "id": step["id"], "objective": step["objective"], "requires": list(step["requires"]),
        "artifacts": list(step["artifacts"]), "case_ids": list(step["case_ids"]),
        "status": "pending",
    } for step in plan["steps"]]
    first = dict(milestones[0])
    first["status"] = "in_progress"
    return milestones, first, profiles_for(plan, first["case_ids"])


def repair_case_ids(plan: dict[str, Any], failed_criteria: list[str]) -> list[str]:
    """Cases inherited by a repair step: failed criteria's cases, else the whole set."""
    wanted = set(failed_criteria or [])
    ids = [case["id"] for case in plan.get("cases") or [] if case["criterion"] in wanted]
    return ids or [case["id"] for case in plan.get("cases") or []]


def _brief_case(case):
    lines = [
        f"- {case['id']}（关联 {case['criterion']}，检查方式 {case['profile']}）",
        "  前置条件：" + ("；".join(case["preconditions"]) or "无"),
        "  操作：" + " → ".join(f"{index}) {action}" for index, action in enumerate(case["actions"], 1)),
        "  预期结果：" + case["expected"],
        "  必交证据：" + case["evidence"],
    ]
    if "contract" in case:
        contract = case["contract"]
        lines.append("  以下已确认的独立检查也必须满足，不能改写或省略。")
        if contract.get("subjects"):
            lines.append("  每个 @对象在对应操作时必须唯一可见，浏览器可访问角色和名称必须精确匹配。"
                         "相邻文字或元素 ID 不能代替可访问名称。用关联标签或合适的可访问属性实现。")
        lines.append("  " + json.dumps(contract, ensure_ascii=False, separators=(",", ":")))
    return lines


def render_repair_brief(plan: dict[str, Any], flow: dict[str, Any],
                        step: dict[str, Any]) -> str:
    """Brief for a verifier-created repair step; inherits the failed cases."""
    case_ids = [str(item) for item in step.get("case_ids") or []]
    cases = cases_for(plan, case_ids)
    if not cases:
        return ""
    lines = [
        f"任务目标：{plan['goal']}",
        f"获批版本：{label(plan)}（摘要 {plan['version']}）",
        f"当前步骤：{step.get('id')} — {step.get('objective') or '集中修复未通过项并重新提交'}",
        "步骤状态：" + _step_status_text(flow, str(step.get("id") or "")),
        "本步骤继承的必验用例（修复后必须全部由独立验证通过）：",
    ]
    for case in cases:
        lines.extend(_brief_case(case))
    return "\n".join(lines)


def render_step_brief(plan: dict[str, Any], flow: dict[str, Any], step_id: str) -> str:
    """Deterministic current-step requirements injected into every model request."""
    projected = project_step(plan, step_id)
    if not projected:
        return ""
    step = projected["step"]
    lines = [
        f"任务目标：{plan['goal']}",
        f"范围与限制：{plan['scope']}",
        f"交付物：{plan['delivery']}",
        f"获批版本：{label(plan)}（摘要 {plan['version']}）",
        "步骤状态：" + _step_status_text(flow, step_id),
        f"当前步骤：{step['id']} — {step['objective']}",
        "前置依赖：" + ("、".join(
            f"{dep}（{(flow.get('steps') or {}).get(dep, 'pending')}）" for dep in step["requires"]) or "无"),
        "步骤产物：" + ("、".join(step["artifacts"]) or "无"),
    ]
    lines.append("关联需求：")
    for req in projected["requirements"]:
        lines.append(f"- {req['id']} {req['text']}")
    lines.append("验收标准：")
    for ac in projected["criteria"]:
        lines.append(f"- {ac['id']}（{ac['requirement']}）[{ac['method']}] {ac['verify']} → {ac['expected']}")
    lines.append("本步骤必验用例（以下全部由独立验证通过前不得进入下一步）：")
    for case in projected["cases"]:
        lines.extend(_brief_case(case))
    lines.append("退出条件：本步骤关联用例 " + "、".join(step["case_ids"])
                 + " 均有当前快照上的独立通过证据并记录检查点后，才可提交进入下一步。")
    if plan.get("questions"):
        lines.append("待确认事项：" + "；".join(plan["questions"]))
    return "\n".join(lines)


# -- evidence verification ---------------------------------------------------

def _result_index(evidence: dict[str, Any]) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for key in ("case_results", "checks"):
        for item in evidence.get(key) or []:
            if isinstance(item, dict) and isinstance(item.get("case_id"), str) and item["case_id"]:
                key_id = item["case_id"]
                if key_id in rows:
                    rows[key_id] = dict(item, status="not_verified", actual="重复用例证据")
                else:
                    rows[key_id] = item
    return rows


def verify_case_set(plan: dict[str, Any], step: dict[str, Any], snapshot_sha256: str,
                    evidence: dict[str, Any] | None) -> dict[str, Any]:
    """Evaluate every case required by one step against current-snapshot evidence."""
    wanted = [str(case_id) for case_id in step.get("case_ids") or []]
    by_id = {case["id"]: case for case in plan.get("cases") or []}
    rows = _result_index(dict(evidence or {}))
    missing: list[str] = []
    failed: dict[str, str] = {}
    stale: list[str] = []
    passed: list[str] = []
    records: list[dict[str, Any]] = []
    for case_id in wanted:
        case = by_id.get(case_id)
        if case is None:
            missing.append(case_id)
            continue
        row = rows.get(case_id)
        if row is None:
            missing.append(case_id)
            continue
        row_snapshot = str(row.get("snapshot_sha256") or "")
        status = str(row.get("status") or "not_verified")
        if status == "passed" and not verified_contract(plan, case, row, snapshot_sha256):
            status = "not_verified"
        normalized = {
            "case_id": case_id, "criterion": case["criterion"], "profile": case["profile"],
            "status": status, "snapshot_sha256": row_snapshot,
            "actual": str(row.get("actual") or ""),
            "evidence_ref": str(row.get("evidence_ref") or row.get("profile") or ""),
            "executor": str(row.get("executor") or ""), "at": str(row.get("at") or ""),
        }
        if "verifier_receipt" in row:
            for key in ("verifier_receipt", "version", "session", "evidence", "evidence_digests", "decision",
                        "failure_kind", "fix", "repair_stop"):
                if key in row:
                    normalized[key] = row[key]
        elif case["profile"] in ("dashboard_dom", "python_unittest"):
            for key in ("entry", "test_count", "exit_code", "browser", "observation_sha256", "correction",
                        "diagnostics", "repair_stop", "failure_kind", "sandbox_retry", "method_review",
                        "contract_evidence", "contract_failure"):
                if key in row:
                    normalized[key] = row[key]
        records.append(normalized)
        if not row_snapshot or row_snapshot != snapshot_sha256:
            stale.append(case_id)
        elif status == "passed":
            passed.append(case_id)
        else:
            failed[case_id] = _CASE_FAILURE_CODES.get(status, "CASE_FAILED")
    return {"required": wanted, "missing": missing, "failed": failed, "stale": stale,
            "passed": passed, "records": records}


def verifier_receipt(row):
    """Detect corruption in the compact evidence stored across step checkpoints."""
    return digest({k: row.get(k) for k in ("case_id", "criterion", "profile", "executor", "version",
                   "snapshot_sha256", "session", "decision", "status", "actual", "evidence", "evidence_digests")})


def verified_contract(plan, case, row, snapshot):
    if "verifier_receipt" in row or case.get("profile") == "verifier":
        refs, hashes = row.get("evidence"), row.get("evidence_digests")
        return (row.get("executor") == "independent_verifier" and row.get("session")
                and row.get("version") == plan.get("version") == plan_digest(plan)
                and row.get("snapshot_sha256") == snapshot and row.get("case_id") == case["id"]
                and row.get("criterion") == case["criterion"] and row.get("profile") == case["profile"]
                and row.get("decision") in ("pass", "blocked", "revise") and bool(row.get("actual"))
                and isinstance(refs, list) and bool(refs) and all(isinstance(r, str) for r in refs)
                and isinstance(hashes, dict) and set(hashes) == set(refs)
                and all(isinstance(h, str) and re.fullmatch("[a-f0-9]{64}", h) for h in hashes.values())
                and row.get("verifier_receipt") == verifier_receipt(row))
    if "contract" not in case:
        return True
    return (plan.get("version") == plan_digest(plan)
            and row.get("executor") == "independent_verifier"
            and row.get("profile") == case["profile"]
            and not row.get("contract_failure")
            and contracts.valid_evidence(plan["version"], case, snapshot, row.get("contract_evidence"), plan=plan)
            and (not contracts.prepared(row["contract_evidence"]) or (
                type(row.get("test_count")) is int and row["test_count"] > 0 and isinstance(row.get("browser"), dict)
                and (not contracts.scene_click(case["contract"], contracts.preparation_index(
                    case["contract"], row["contract_evidence"])) or (
                        type(row["browser"].get("scene_clicks")) is int
                        and row["browser"]["scene_clicks"] >= case["contract"]["repeat"])))))


def verifier_records_valid(log, rows, version, snapshot):
    """Match compact citations to the original host records, including after a restart."""
    if (not isinstance(log, dict) or not log.get("session") or log.get("version") != version
            or log.get("snapshot_sha256") != snapshot or log.get("decision") != "pass"
            or not isinstance(log.get("records"), dict)):
        return False
    records = log["records"]
    for row in rows:
        refs = row.get("evidence")
        if (row.get("session") != log["session"] or row.get("version") != version
                or row.get("snapshot_sha256") != snapshot or row.get("status") != "passed"
                or not isinstance(refs, list) or not refs or not all(isinstance(k, str) for k in refs)
                or not isinstance(row.get("evidence_digests"), dict)):
            return False
        for key in refs:
            record = records.get(key)
            if (not isinstance(record, dict) or record.get("id") != key or not record.get("session")
                    or record.get("version") != version or record.get("snapshot_sha256") != snapshot
                    or record.get("digest") != row["evidence_digests"].get(key)
                    or record.get("digest") != digest({k: v for k, v in record.items() if k != "digest"})):
                return False
    return True


def verify_plan_coverage(plan: dict[str, Any],
                         completed_steps: list[dict[str, Any]]) -> dict[str, Any]:
    """Final coverage: every approved case needs a passed record on its latest step snapshot."""
    latest: dict[str, dict[str, Any]] = {}
    for item in completed_steps or []:
        evidence = item.get("evidence") if isinstance(item, dict) else None
        if not isinstance(evidence, dict):
            continue
        snapshot = str(item.get("snapshot_sha256") or evidence.get("snapshot_sha256") or "")
        for case_id, row in _result_index(evidence).items():
            latest[case_id] = {"row": row, "snapshot_sha256": snapshot,
                               "step_id": str(item.get("step_id") or "")}
    missing: list[str] = []
    failed: dict[str, str] = {}
    stale: list[str] = []
    passed: list[str] = []
    for case in plan.get("cases") or []:
        case_id = case["id"]
        entry = latest.get(case_id)
        if entry is None:
            missing.append(case_id)
            continue
        row, snapshot = entry["row"], entry["snapshot_sha256"]
        row_snapshot = str(row.get("snapshot_sha256") or "")
        status = str(row.get("status") or "not_verified")
        if status == "passed" and not verified_contract(plan, case, row, snapshot):
            status = "not_verified"
        if not snapshot or row_snapshot != snapshot:
            stale.append(case_id)
        elif status == "passed":
            passed.append(case_id)
        else:
            failed[case_id] = _CASE_FAILURE_CODES.get(status, "CASE_FAILED")
    return {"missing": missing, "failed": failed, "stale": stale, "passed": passed}


# -- read-only section access ------------------------------------------------

def plan_read_section(plan: dict[str, Any], section: str, ids: list[str] | None = None,
                      cursor: int = 0, limit: int = 5, max_chars: int = 4000) -> dict[str, Any]:
    """Bounded, ID-addressable read of the approved document for the owning task."""
    section = str(section or "")
    if section == "overview":
        return {"section": "overview", "version": plan["version"], "next_cursor": None, "items": [{
            "label": label(plan), "goal": plan["goal"], "current": plan["current"],
            "scope": plan["scope"], "delivery": plan["delivery"],
            "questions": list(plan.get("questions") or []),
            "steps": [{"id": step["id"], "objective": step["objective"],
                       "requires": list(step["requires"]), "case_ids": list(step["case_ids"])}
                      for step in plan["steps"]],
            "counts": {"requirements": len(plan["requirements"]), "criteria": len(plan["criteria"]),
                       "cases": len(plan["cases"]), "steps": len(plan["steps"])},
        }]}
    sources = {"requirements": plan["requirements"], "criteria": plan["criteria"],
               "steps": plan["steps"], "cases": plan["cases"]}
    if section not in sources:
        raise ExecutionBookError(f"section: 未知分段 {section!r}")
    entries = list(sources[section])
    if ids:
        wanted = [str(item) for item in ids]
        known = {str(entry["id"]) for entry in entries}
        unknown = [item for item in wanted if item not in known]
        if unknown:
            raise ExecutionBookError(f"ids: 未知编号 {','.join(unknown)}")
        entries = [entry for entry in entries if entry["id"] in set(wanted)]
    if type(cursor) is not int or cursor < 0:
        raise ExecutionBookError("cursor: 必须是非负整数")
    if type(limit) is not int or limit < 1 or limit > 20:
        raise ExecutionBookError("limit: 必须是 1 到 20 的整数")
    page_size = limit
    items: list[dict[str, Any]] = []
    used = 0
    index = cursor
    while index < len(entries) and len(items) < page_size:
        entry = entries[index]
        size = len(json.dumps(entry, ensure_ascii=False))
        if items and used + size > max_chars:
            break
        items.append(dict(entry))
        used += size
        index += 1
    return {"section": section, "version": plan["version"], "items": items,
            "next_cursor": index if index < len(entries) else None,
            "total": len(entries)}
