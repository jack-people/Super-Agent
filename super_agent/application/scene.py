"""Verifier-owned preparation before a later approved action. No oracle or executable JS."""
import json
import math
import re
from pathlib import PurePosixPath

_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,62}")
_RESERVED = {"constructor", "prototype", "eval", "Function", "window", "document", "location",
             "globalThis", "self", "top", "parent", "frames", "setTimeout", "setInterval"}


def start_index(contract, index):
    """Only fill an unimplemented scene. Never insert setup across a measured outcome."""
    steps = contract["steps"]
    if (contract.get("mode") != "supplement" or type(index) is not int or not 0 < index < len(steps)
            or steps[index]["op"] != "click" or not steps[index].get("target", "").startswith("@")):
        return None
    first = None
    for i in reversed(range(index)):
        step = steps[i]
        if step["op"] == "screenshot" and 0 < step["action"] < steps[index]["action"]:
            first = i
        elif step["op"] not in ("no_errors", "no_external", "press"):
            break
    return first


def fixture_paths(plan):
    return {path for step in plan.get("steps", ()) for path in step.get("artifacts", ())
            if isinstance(path, str) and path.endswith(".js") and "\\" not in path and ":" not in path
            and all(p and not p.startswith(".") for p in path.split("/"))
            and set(PurePosixPath(path).parts[:-1]) & {"test", "tests", "fixture", "fixtures", "__fixtures__"}}


def _data(value, depth=0):
    if depth > 10:
        return False
    if isinstance(value, list):
        return all(_data(x, depth+1) for x in value)
    if isinstance(value, dict):
        return all(k not in _RESERVED and not k.startswith("__") and _data(v, depth+1)
                   for k, v in value.items())
    return (value is None or type(value) is bool or type(value) in (int, float) and abs(value) < 10**15
            and math.isfinite(value) or isinstance(value, str) and len(value) <= 512)


def validate(plan, case, index, actions):
    """Validate against the original case again when reading archived evidence."""
    contract = case["contract"]
    first = start_index(contract, index)
    if (first is None or not isinstance(actions, list) or not 1 <= len(actions) <= 48
            or len(json.dumps(actions, allow_nan=False)) > 48000):
        raise ValueError("invalid preparation size or stage")
    target = contract["subjects"][contract["steps"][index]["target"]]
    paths = fixture_paths(plan)
    total_wait = 0
    for action in actions:
        if not isinstance(action, dict):
            raise ValueError("expected an action")
        before, op = action.get("before"), action.get("op")
        if type(before) is not int or not first < before <= index + 1:
            raise ValueError("setup must stay within its stage, in order")
        first = before - 1
        keys = set(action) - {"op", "before"}
        if op == "wait":
            if keys != {"ms"} or type(action["ms"]) is not int or not 1 <= action["ms"] <= 10000:
                raise ValueError("invalid wait")
            total_wait += action["ms"]
            if total_wait > 15000:
                raise ValueError("excessive wait")
        elif op == "fixture":
            if (keys != {"file", "object", "method", "args"} or not isinstance(action["file"], str)
                    or action["file"] not in paths or not isinstance(action["args"], list)
                    or not _data(action["args"]) or not all(isinstance(s, str) and _NAME.fullmatch(s)
                        and s not in _RESERVED for s in (action["object"], action["method"]))):
                raise ValueError("use an approved test fixture and literal arguments")
        elif op in ("click", "fill", "press", "visible"):
            fields = set() if op == "press" else {"role", "name"}
            if op in ("fill", "press"):
                fields.add("input")
            if keys != fields or any(not isinstance(action[k], str) or len(action[k]) > 512 for k in keys):
                raise ValueError("invalid interface operation")
            if op != "press" and (not action["name"].strip() or not re.fullmatch("[a-z]+", action["role"])
                    or op != "visible" and target == dict(role=action["role"], name=action["name"])):
                raise ValueError("setup cannot perform the target interaction")
        else:
            raise ValueError("unknown preparation operation")


def verified(plan, case, preparation):
    if (not plan or not isinstance(preparation, dict)
            or set(preparation) != {"index", "actions", "executed", "source"}
            or preparation["source"] != "verifier"):
        return False
    try:
        validate(plan, case, preparation["index"], preparation["actions"])
        return (type(preparation["executed"]) is int
                and preparation["executed"] == len(preparation["actions"]))
    except (KeyError, ValueError, TypeError, RecursionError, AttributeError):
        return False
