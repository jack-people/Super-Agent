"""Closed, versioned operations approved with a case. No executable expressions."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re

from . import scene

INPUTS = {"click", "fill", "press", "down", "up"}
_NUMERIC = {"number", "count", "elapsed_ms"}
_READS = {"text", "value", "visible"} | _NUMERIC
_TARGET = re.compile(r"#[A-Za-z_][A-Za-z0-9_-]{0,79}")
_SCRIPT = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_-]*/)*[A-Za-z0-9_][A-Za-z0-9_-]*\.py")
RUNNER = "independent-operations-v1"
CLAUSE_RUNNER = "independent-operations-v2"
_SUBJECT = re.compile(r"@[a-zA-Z_][a-zA-Z_0-9-]{0,63}")
_AUDITS = {"no_external", "no_errors", "loaded", "screenshot"}
_ACTIONS = {
    "click": r"点击|单击|轻触|点按|\b(?:click|tap)\b",
    "fill": r"填写|填入|键入|输入框中输入|\bfill\b",
    "press": r"按下|按键盘|敲击|按\s*(?:回车|空格|方向键|[上下左右]键|Enter|Space|Escape|Arrow\w+|[a-z](?![a-z]))|\bpress\b",
    "down": r"按住|长按|\bhold\b",
    "up": r"释放按键|松开|\brelease\b",
}


def verification(case):
    contract = case.get("contract")
    return contract.get("mode", "supplement") if contract else "review"


def check_coverage(case):
    """Check explicit operations at proposal time. The displayed book still needs approval."""
    contract = case.get("contract")
    if not contract or case["profile"] != "dashboard_dom":
        return
    complete = verification(case) == "complete"
    for number, action in enumerate(case["actions"], 1):
        steps = [s for s in contract["steps"] if s["action"] == number]
        ops = [s["op"] for s in steps]
        if complete and re.search(r"拖拽|拖动|双击|\b(?:drag|double[- ]click)\b", action, re.I):
            raise ValueError(f"动作 {number} 需要未支持的操作，请使用原用例与独立评审")
        for op, pattern in _ACTIONS.items():
            if re.search(pattern, action, re.I) and op not in ops:
                if op == "press" and "down" in ops:
                    continue
                raise ValueError(f"动作 {number} 缺少真实操作 {op}")
        inputs = [i for i, op in enumerate(ops) if op in INPUTS]
        if complete and inputs:
            last = steps[inputs[-1]]
            reads = [s for s in steps[inputs[-1]+1:] if s["op"] in _READS - {"elapsed_ms"}]
            if not reads or (last["op"] == "click" and all(
                    s["op"] == "visible" and s["target"] == last["target"] and s["value"] is True
                    for s in reads)):
                raise ValueError(f"动作 {number} 缺少对应结果观察")
    if complete:
        kinds = {s["op"] for s in contract["steps"]}
        text = " ".join([*case["actions"], case["expected"], case["evidence"]])
        for pattern, op in [(r"无外部|禁止外部|无站外|no external", "no_external"),
                            (r"无脚本错误|无页面异常|no script errors", "no_errors"),
                            (r"截图|screenshot", "screenshot")]:
            if re.search(pattern, text, re.I) and op not in kinds:
                raise ValueError(f"完整检查缺少 {op}，请补充取证或选择辅助检查")


def validate_recipe(contract, recipe):
    """Only acquisition choices cross this boundary, never predicates or actions."""
    if not isinstance(recipe, dict) or set(recipe) != {"bindings", "resources"}:
        raise ValueError("仅允许 bindings 和 resources")
    subjects = contract.get("subjects", {})
    bindings = recipe["bindings"]
    if (recipe["resources"] not in ("responses", "timeline")
            or not isinstance(bindings, dict) or set(bindings) != set(subjects)
            or not all(isinstance(v, str) and v.strip()
                       for v in bindings.values())):
        raise ValueError("必须覆盖原业务对象，定位提示必须是非空字符串")
    return copy.deepcopy(recipe)


def _number(x):
    return type(x) in (int, float) and abs(x) <= 10**15 and math.isfinite(x)


def _string(x):
    return isinstance(x, str) and len(x) <= 512 and "\0" not in x


def validate(contract, profile, actions):
    """Raise on unrepresented actions, unknown fields, or an invalid observation."""
    extended = isinstance(contract, dict) and "mode" in contract
    fields = {"repeat", "steps"} | ({"mode", "subjects"} if extended else set())
    if (not isinstance(contract, dict) or set(contract) != fields
            or type(contract["repeat"]) is not int or not 1 <= contract["repeat"] <= 10
            or not isinstance(contract["steps"], list) or not 1 <= len(contract["steps"]) <= 40
            or contract["repeat"] * len(contract["steps"]) > 120):
        raise ValueError("必须指定 repeat (1–10) 和非空 steps，操作总数不超过 120")
    web = profile == "dashboard_dom"
    subjects = contract.get("subjects", {})
    if extended and (contract["mode"] not in ("complete", "supplement")
                     or not isinstance(subjects, dict) or len(subjects) > 20 or (subjects and not web)):
        raise ValueError("检查范围或业务对象无效")
    for key, obj in subjects.items():
        if (not isinstance(key, str) or not _SUBJECT.fullmatch(key) or not isinstance(obj, dict)
                or set(obj) != {"role", "name"} or not _string(obj["role"])
                or not re.fullmatch("[a-z]{2,24}", obj["role"]) or not _string(obj["name"])
                or not obj["name"].strip()):
            raise ValueError("业务对象须有 @编号、可访问角色和非空的精确名称")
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
                or not isinstance(op, str)
                or op not in (INPUTS | _READS | (_AUDITS if extended else set()) if web else {"stdout"})):
            raise ValueError(f"第 {index+1} 项操作类型或顺序无效")
        previous = n
        fields = {"op", "action"}
        if op in ("click", "fill") or op in _READS - {"elapsed_ms"}:
            fields.add("target")
            if (not isinstance(step.get("target"), str)
                    or not (_TARGET.fullmatch(step["target"]) or step["target"] in subjects)):
                raise ValueError("target 必须为确切的 #id 或已声明的业务对象")
        if op in INPUTS:
            if not n:
                raise ValueError("前置观察阶段不能发送输入")
            if op != "click":
                fields.add("input")
                if not _string(step.get("input")) or (op != "fill" and not step["input"].strip()):
                    raise ValueError("输入无效")
        else:
            if op in _AUDITS:
                if op == "loaded":
                    fields.add("path")
                    if (not _string(step.get("path")) or not re.fullmatch(
                            r"/[A-Za-z0-9_/-][A-Za-z0-9_./-]*", step["path"])
                            or ".." in step["path"] or "//" in step["path"]):
                        raise ValueError("资源必须为站内绝对路径")
                if step.get("value") is not True or step.get("cmp") != "eq":
                    raise ValueError("取证检查必须为真")
                if op in ("no_external", "no_errors") and n != len(actions):
                    raise ValueError("全程检查必须覆盖最后一项操作")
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
            elif cmp != "eq" or not (type(value) is bool if op == "visible" or op in _AUDITS else _string(value)):
                raise ValueError("必须给出类型正确的精确预期")
            last_read = index
        if set(step) != fields:
            raise ValueError("缺少字段或出现未允许的字段")
    if previous != len(actions) or last_read != len(contract["steps"]) - 1:
        raise ValueError("必须按序覆盖所有动作并以观察结束")
    if set(subjects) - {s.get("target") for s in contract["steps"]}:
        raise ValueError("存在未引用的业务对象")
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
    if proof["runner"] == CLAUSE_RUNNER:
        data.append([trial.get("recipe"), trial.get("observations")])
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


def _audit_matches(steps, observations):
    if not isinstance(observations, dict) or observations.get("complete") is not True:
        return False
    if steps[0]["op"] == "stdout":
        return True
    loaded, screens = observations.get("loaded"), observations.get("screens")
    if not isinstance(loaded, list) or not isinstance(screens, dict):
        return False
    for index, step in enumerate(steps):
        op = step["op"]
        if op in ("no_external", "no_errors"):
            count = observations.get(op[3:])
            if type(count) is not int or count != 0:
                return False
        if op == "loaded" and step["path"] not in loaded:
            return False
        if op == "screenshot":
            image = screens.get(str(index))
            if (not isinstance(image, dict)
                    or not re.fullmatch("[a-f0-9]{64}", str(image.get("sha256")))
                    or not re.fullmatch(r"[a-f0-9]{32}\.jpg", str(image.get("file")))):
                return False
    return True


def phase_target(contract):
    """A screenshot records a state, it cannot implement the transition into it."""
    if contract.get("mode") != "supplement":
        return None
    captured = None
    for index, step in enumerate(contract["steps"]):
        op = step["op"]
        if (op == "click" and captured is not None and 0 < captured < step["action"]
                and contract["subjects"].get(step["target"], {}).get("role") == "button"):
            return index
        if op not in ("screenshot", "press", "no_external", "no_errors"):
            break
        if op == "screenshot" and captured is None:
            captured = step["action"]
    return None


def entry_action(plan, case):
    """Only a unique, previously approved entry action for this very page.

    No selectors, state writes or setup code are accepted from a model.
    """
    index = phase_target(case["contract"])
    if index is None or not plan:
        return None

    def pages(item):
        owner = next((s for s in plan["steps"] if item["id"] in s["case_ids"]), {})
        return [path for path in owner.get("artifacts", []) if path.lower().endswith((".htm", ".html"))]

    target = case["contract"]["subjects"][case["contract"]["steps"][index]["target"]]
    page = pages(case)
    if len(page) != 1:
        return None
    options = {}
    for other in plan["cases"]:
        if other["id"] == case["id"]:
            break
        approved = other.get("contract", {})
        if other.get("profile") != "dashboard_dom" or pages(other) != page:
            continue
        first = next((s for s in approved.get("steps", []) if s["op"] in INPUTS), {})
        subject = approved.get("subjects", {}).get(first.get("target"))
        if first.get("op") == "click" and subject and subject != target and subject["role"] == "button":
            options.setdefault(subject["name"], dict(source=other["id"], subject=subject, index=index))
    return next(iter(options.values())) if len(options) == 1 else None


def prepared(proof):
    return any("preparation" in t.get("observations", {}) for t in proof["trials"])


def preparation_index(contract, proof):
    for trial in proof["trials"]:
        preparation = trial.get("observations", {}).get("preparation") or {}
        if preparation.get("source") == "verifier":
            if "driver" in preparation:
                return phase_target(contract)
            return preparation["index"]
    return phase_target(contract)


def scene_click(contract, index):
    """A later named click also needs a separate witness in the continuous scenario."""
    if index is not None and contract["steps"][index]["op"] == "click":
        return contract.get("subjects", {}).get(contract["steps"][index]["target"])
    return None


def incomplete_scene(plan, case, snapshot, proof):
    """Recognize only the old initial-page lookup, never a failed predicate."""
    if not isinstance(proof, dict) or not isinstance(proof.get("trials"), list):
        return False
    trials = proof["trials"]
    if (not case.get("contract") or not entry_action(plan, case) or len(trials) != 1
            or proof.get("runner") != CLAUSE_RUNNER or proof.get("case_id") != case["id"]
            or proof.get("version") != plan["version"] or proof.get("snapshot") != snapshot):
        return False
    trial = trials[0]
    if not isinstance(trial, dict) or not isinstance(trial.get("observations"), dict):
        return False
    audit = trial.get("observations", {})
    index = phase_target(case["contract"])
    prefix = case["contract"]["steps"][:index]
    return (trial.get("binding") == binding(proof, trial) and "preparation" not in audit
            and audit.get("identity_gap") == dict(index=index, matches=0)
            and audit.get("errors") == audit.get("external") == 0
            and _events_match(prefix, trial.get("events"))
            and not mismatch({"steps": prefix}, trial.get("actual")))


def valid_evidence(version, case, snapshot, proof, *, plan=None):
    if "contract" not in case:
        return True
    expected = CLAUSE_RUNNER if "mode" in case["contract"] else RUNNER
    if (not isinstance(proof, dict) or proof.get("runner") != expected or proof.get("version") != version
            or proof.get("case_id") != case["id"] or not snapshot or proof.get("snapshot") != snapshot):
        return False
    trials = proof.get("trials")
    if not isinstance(trials, list) or len(trials) != case["contract"]["repeat"]:
        return False
    seen = set()
    stages = []
    for i, trial in enumerate(trials, 1):
        if (not isinstance(trial, dict) or trial.get("index") != i
                or not isinstance(trial.get("run"), str) or not re.fullmatch("[a-f0-9]{32}", trial["run"])
                or trial["run"] in seen or not _events_match(case["contract"]["steps"], trial.get("events"))
                or mismatch(case["contract"], trial.get("actual"))
                or trial.get("binding") != binding(proof, trial)):
            return False
        if expected == CLAUSE_RUNNER:
            try:
                validate_recipe(case["contract"], trial.get("recipe"))
            except ValueError:
                return False
            observations = trial.get("observations")
            if not _audit_matches(case["contract"]["steps"], observations):
                return False
            prep = observations.get("preparation")
            if isinstance(prep, dict) and prep.get("source") == "verifier":
                if not scene.verified(plan, case, prep):
                    return False
                stages.append(prep["index"])
            elif "preparation" in observations:
                action = entry_action(plan, case)
                if not action or observations["preparation"] != dict(action, event="click", missing_before=True):
                    return False
        seen.add(trial["run"])
    return not stages or len(stages) == len(trials) and len(set(stages)) == 1
