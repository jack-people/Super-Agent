"""Closed, versioned operations approved with a case. No executable expressions."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re

INPUTS = {"click", "fill", "press", "down", "up"}
_NUMERIC = {"number", "count", "elapsed_ms"}
_READS = {"text", "value", "visible"} | _NUMERIC
_TARGET = re.compile(r"#[A-Za-z_][A-Za-z0-9_-]{0,79}")
_SCRIPT = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_-]*/)*[A-Za-z0-9_][A-Za-z0-9_-]*\.py")
RUNNER = "independent-operations-v1"


def _number(x):
    return type(x) in (int, float) and abs(x) <= 10**15 and math.isfinite(x)


def _string(x):
    return isinstance(x, str) and len(x) <= 512 and "\0" not in x


def validate(contract, profile, actions):
    """Raise on unrepresented actions, unknown fields, or an invalid observation."""
    if (not isinstance(contract, dict) or set(contract) != {"repeat", "steps"}
            or type(contract["repeat"]) is not int or not 1 <= contract["repeat"] <= 10
            or not isinstance(contract["steps"], list) or not 1 <= len(contract["steps"]) <= 40
            or contract["repeat"] * len(contract["steps"]) > 120):
        raise ValueError("必须指定 repeat (1–10) 和非空 steps，操作总数不超过 120")
    web = profile == "dashboard_dom"
    if not web and profile != "python_unittest":
        raise ValueError("仅支持网页和 Python 行为检查")
    previous = 0
    last_read = -1
    reads = set()
    for index, step in enumerate(contract["steps"]):
        if not isinstance(step, dict):
            raise ValueError("操作必须为对象")
        n, op = step.get("action"), step.get("op")
        if (type(n) is not int or n not in (previous, previous + 1) or n > len(actions)
                or not isinstance(op, str) or op not in (INPUTS | _READS if web else {"stdout"})):
            raise ValueError(f"第 {index+1} 项操作类型或顺序无效")
        previous = n
        fields = {"op", "action"}
        if op in ("click", "fill") or op in _READS - {"elapsed_ms"}:
            fields.add("target")
            if not isinstance(step.get("target"), str) or not _TARGET.fullmatch(step["target"]):
                raise ValueError("target 必须为确切的 #id")
        if op in INPUTS:
            if not n:
                raise ValueError("前置观察阶段不能发送输入")
            if op != "click":
                fields.add("input")
                if not _string(step.get("input")) or (op != "fill" and not step["input"].strip()):
                    raise ValueError("输入无效")
        else:
            if op == "stdout":
                fields.update({"script", "stdin"})
                if (not isinstance(step.get("script"), str) or not _SCRIPT.fullmatch(step["script"])
                        or not _string(step.get("stdin"))):
                    raise ValueError("需要相对 Python 文件路径及固定标准输入")
            if op == "elapsed_ms" and not any(s["op"] in INPUTS for s in contract["steps"][:index]):
                raise ValueError("计时必须从真实输入开始")
            fields.update({"cmp", "value"})
            cmp, value = step.get("cmp"), step.get("value")
            if op in _NUMERIC:
                if cmp == "range":
                    valid = (isinstance(value, list) and len(value) == 2 and all(map(_number, value))
                             and value[0] <= value[1])
                else:
                    valid = cmp in ("eq", "le", "ge", "delta") and _number(value)
                key = op, step.get("target")
                if not valid or (cmp == "delta" and key not in reads):
                    raise ValueError("数值、区间或差值基线无效")
                reads.add(key)
            elif cmp != "eq" or not (type(value) is bool if op == "visible" else _string(value)):
                raise ValueError("必须给出类型正确的精确预期")
            last_read = index
        if set(step) != fields:
            raise ValueError("缺少字段或出现未允许的字段")
    if previous != len(actions) or last_read != len(contract["steps"]) - 1:
        raise ValueError("必须按序覆盖所有动作并以观察结束")
    return copy.deepcopy(contract)


def encoded(value):
    # Bound evidence size and avoid putting arbitrary UI strings into control data.
    if isinstance(value, str):
        return hashlib.sha256(value.encode("utf-8")).hexdigest()
    return value


def mismatch(contract, actual):
    """Independently compare every trial. No success flag from probe code is read."""
    if not isinstance(actual, list) or len(actual) != len(contract["steps"]):
        return "操作证据不完整"
    previous = {}
    for i, (step, observed) in enumerate(zip(contract["steps"], actual), 1):
        op = step["op"]
        value = step.get("value")
        if op in INPUTS:
            ok = observed == encoded(json.dumps(step, sort_keys=True))
        elif op in _NUMERIC:
            if not _number(observed):
                return f"第 {i} 项缺少数值证据"
            key = op, step.get("target")
            cmp = step["cmp"]
            if cmp == "range":
                ok = value[0] <= observed <= value[1]
            elif cmp == "delta":
                ok = observed - previous[key] == value
            elif cmp == "le":
                ok = observed <= value
            elif cmp == "ge":
                ok = observed >= value
            else:
                ok = observed == value
            previous[key] = observed
        else:
            ok = type(observed) is type(encoded(value)) and observed == encoded(value)
        if not ok:
            return f"第 {i} 项 {op} 与确认条件不符"
    return ""


def binding(proof, trial):
    # Bind stored observations to this exact runner and trial, not to a model's verdict.
    data = [[proof[k] for k in ("runner", "version", "case_id", "snapshot")],
            [trial.get(k) for k in ("index", "run", "actual", "events")]]
    return encoded(json.dumps(data, sort_keys=True))


def _events_match(steps, events):
    required = [(i, s) for i, s in enumerate(steps) if s["op"] in INPUTS]
    if not isinstance(events, list) or len(required) != len(events):
        return False
    held = set()
    for (index, step), event in zip(required, events):
        op = step["op"]
        kind = {"click": "click", "fill": "input", "up": "keyup"}.get(op, "keydown")
        key = step.get("target", step.get("input"))
        if (not isinstance(event, list) or len(event) != 5 or not _number(event[4])
                or event[:3] != [index, kind, key] or event[3] is not (op != "up" and key in held)):
            return False
        if op == "down":
            held.add(key)
        if op == "up":
            held.discard(key)
    return True


def valid_evidence(version, case, snapshot, proof):
    if "contract" not in case:
        return True
    if (not isinstance(proof, dict) or proof.get("runner") != RUNNER or proof.get("version") != version
            or proof.get("case_id") != case["id"] or not snapshot or proof.get("snapshot") != snapshot):
        return False
    trials = proof.get("trials")
    if not isinstance(trials, list) or len(trials) != case["contract"]["repeat"]:
        return False
    seen = set()
    for i, trial in enumerate(trials, 1):
        if (not isinstance(trial, dict) or trial.get("index") != i
                or not isinstance(trial.get("run"), str) or not re.fullmatch("[a-f0-9]{32}", trial["run"])
                or trial["run"] in seen or not _events_match(case["contract"]["steps"], trial.get("events"))
                or mismatch(case["contract"], trial.get("actual"))
                or trial.get("binding") != binding(proof, trial)):
            return False
        seen.add(trial["run"])
    return True
