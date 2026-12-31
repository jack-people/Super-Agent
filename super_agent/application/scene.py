"""Validate browser interactions both inside the runner and on archived evidence."""
import math
import re

_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,62}")
_RESERVED = {"constructor", "prototype", "eval", "Function", "window", "document", "location",
             "globalThis", "self", "top", "parent", "frames", "setTimeout", "setInterval"}


def start_index(contract, index):
    """Only fill an unimplemented scene. Never insert setup across a measured outcome."""
    steps = contract["steps"]
    if (contract.get("mode") != "supplement" or type(index) is not int or not 0 < index < len(steps)
            or steps[index]["op"] not in ("click", "fill", "press", "down", "text", "number", "value", "visible", "count")
            or "target" in steps[index] and not steps[index]["target"].startswith("@")):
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
            and all(p and not p.startswith(".") for p in path.split("/"))}


def _data(value):
    if isinstance(value, list):
        return all(_data(x) for x in value)
    if isinstance(value, dict):
        return all(k not in _RESERVED and not k.startswith("__") and _data(v)
                   for k, v in value.items())
    return (value is None or type(value) in (bool, str) or type(value) in (int, float)
            and abs(value) <= 2**53 - 1 and math.isfinite(value))


def validate(plan, case, index, actions):
    """Validate against the original case again when reading archived evidence."""
    contract = case["contract"]
    first = start_index(contract, index)
    if first is None:
        raise ValueError("preparation would cross a protected observation")
    if not isinstance(actions, list) or not actions:
        raise ValueError("provide actions or a live program")
    target = contract["subjects"].get(contract["steps"][index].get("target"))
    paths = fixture_paths(plan)
    validate_actions(actions, first, index, target, paths)


def validate_actions(actions, first, index, target, paths):
    """No count or time quota here. The enclosing sandbox owns the command deadline."""
    for action in actions:
        if not isinstance(action, dict):
            raise ValueError("expected an action")
        before, op = action.get("before"), action.get("op")
        if type(before) is not int or not first < before <= index + 1:
            raise ValueError("setup must stay within its stage, in order")
        first = before - 1
        keys = set(action) - {"op", "before"}
        if op == "snapshot":
            if keys:
                raise ValueError("snapshot takes no arguments")
        elif op == "input":
            if (keys != {"method", "params"} or not isinstance(action["method"], str)
                    or not _NAME.fullmatch(action["method"]) or not isinstance(action["params"], dict)
                    or not _data(action["params"])):
                raise ValueError("provide a Chromium Input method and a params object")
        elif op == "wait":
            if keys != {"ms"} or type(action["ms"]) is not int or action["ms"] < 0:
                raise ValueError("wait needs nonnegative integer ms")
        elif op == "fixture":
            if (keys != {"file", "object", "method", "args"} or not isinstance(action["file"], str)
                    or action["file"] not in paths or not isinstance(action["args"], list)
                    or not _data(action["args"]) or not all(isinstance(s, str) and _NAME.fullmatch(s)
                        and s not in _RESERVED for s in (action["object"], action["method"]))):
                raise ValueError("use an approved test fixture and literal arguments")
        elif op in ("click", "fill", "press", "visible", "read"):
            fields = set() if op == "press" else {"role", "name"}
            if op == "read":
                fields.add("field")
                if action.get("field") not in ("text", "value", "visible", "count", "enabled", "checked"):
                    raise ValueError("unknown read field")
            if op in ("fill", "press"):
                fields.add("input")
            if keys != fields or any(not isinstance(action[k], str) for k in keys):
                raise ValueError("invalid interface operation")
            if op != "press" and (not action["name"].strip() or not re.fullmatch("[a-z]+", action["role"])
                    or op not in ("visible", "read") and target == dict(role=action["role"], name=action["name"])):
                raise ValueError("setup cannot perform the target interaction")
        else:
            raise ValueError("unknown preparation operation")


def verified(plan, case, preparation):
    if (not plan or not isinstance(preparation, dict)
            or set(preparation) - {"program", "driver"} != {"index", "actions", "executed", "source"}
            or ("program" in preparation and (not isinstance(preparation["program"], str)
                                              or not preparation["program"].strip()))
            or preparation["source"] != "verifier"):
        return False
    try:
        if "driver" in preparation:
            end = len(case["contract"]["steps"]) - 1
            if ("program" in preparation or not isinstance(preparation["driver"], str)
                    or not preparation["driver"].strip() or type(preparation["index"]) is not int
                    or preparation["index"] != end or not isinstance(preparation["actions"], list)
                    or not preparation["actions"]):
                return False
            validate_actions(preparation["actions"], 0, end, None, fixture_paths(plan))
        else:
            validate(plan, case, preparation["index"], preparation["actions"])
        return (type(preparation["executed"]) is int
                and preparation["executed"] == len(preparation["actions"]))
    except (KeyError, ValueError, TypeError, RecursionError, AttributeError):
        return False
