"""Independent execution of the optional, approved machine checks for one V2 case."""
import json
import uuid

from ..application import acceptance_contract as rules
from ..application import execution_book as book
from . import dashboard_dom as dom

# The subject can supply only stdout and its exit status. Its process cannot
# satisfy an assertion by printing unittest output or a successful verdict.
_PYTHON = """
import json, subprocess, sys
s = json.loads(sys.argv[1])
p = subprocess.run([sys.executable, '-I', '-B', s['script']], input=s['stdin'].encode(),
                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
if p.returncode or len(p.stdout) > 8192:
    sys.exit(1)
print(json.dumps(p.stdout.decode('utf-8').replace('\\r\\n', '\\n')))
"""


def _capture(client, sid, argv):
    response = client.run_command(sid, argv, "/workspace", 90)
    output = response.get("stdout", "")
    if (type(response.get("exit_code")) is not int or response["exit_code"] != 0
            or not isinstance(output, str) or len(output) > 65536):
        raise ValueError("incomplete independent observation")
    return json.loads(output)


def _trial(client, sid, entry, steps, cancelled):
    operations = [{k: v for k, v in s.items() if k not in ("cmp", "value")} for s in steps]
    if entry:
        values = _capture(client, sid, [*dom.command(entry, "contract"), json.dumps(operations)])
        if not isinstance(values, list) or len(values) != len(steps):
            raise ValueError("incomplete browser evidence")
    else:
        values = []
        for operation in operations:
            if cancelled():
                raise InterruptedError
            value = _capture(client, sid, ["python", "-I", "-B", "-c", _PYTHON, json.dumps(operation)])
            if not isinstance(value, str):
                raise ValueError("invalid stdout")
            values.append(value)
    actual, events, held = [], [], set()
    for index, (step, value) in enumerate(zip(steps, values)):
        op = step["op"]
        if op in rules.INPUTS:
            event = {"click": "click", "fill": "input", "up": "keyup"}.get(op, "keydown")
            if (not isinstance(value, list) or len(value) != 5 or value[0] != event
                    or not isinstance(value[1], list) or type(value[3]) is not bool
                    or type(value[4]) not in (int, float)):
                raise ValueError("invalid input event")
            if "target" in step:
                if step["target"][1:] not in value[1]:
                    raise ValueError("wrong event target")
            else:
                key = step["input"]
                if value[2] != key or value[3] != (op != "up" and key in held):
                    raise ValueError("wrong key or repeat state")
                if op == "down":
                    held.add(key)
                elif op == "up":
                    held.discard(key)
            events.append([index, event, step.get("target", value[2]), value[3], value[4]])
            value = json.dumps(step, sort_keys=True)
        actual.append(rules.encoded(value))
    return actual, events


def run_contract(config, client, plan, case, snapshot, bundle, entry, cancelled):
    """Never reuse an observation across repeated trials, revisions or rechecks."""
    version = plan["version"]
    proof = dict(version=version, case_id=case["id"], snapshot=snapshot, runner=rules.RUNNER, trials=[])
    contract = case["contract"]
    for trial in range(1, contract["repeat"] + 1):
        if cancelled() or book.plan_digest(plan) != version:
            return proof, "interrupted", "已取消或执行书版本变化"
        sid = None
        error = ""
        try:
            sid = client.create_sandbox(image=config.opensandbox_image,
                                        timeout_seconds=config.opensandbox_timeout_seconds,
                                        network_policy="deny_all", env={})
            client.upload_files(sid, bundle)
            if cancelled():
                raise InterruptedError
            actual, events = _trial(client, sid, entry, contract["steps"], cancelled)
            receipt = dict(index=trial, run=uuid.uuid4().hex, actual=actual, events=events)
            receipt["binding"] = rules.binding(proof, receipt)
            proof["trials"].append(receipt)
            error = rules.mismatch(contract, actual)
        except Exception as exc:
            return proof, "uncertain", f"第 {trial} 次独立检查未取得完整证据 ({type(exc).__name__})"
        finally:
            if sid is not None:
                try:
                    client.delete_sandbox(sid)
                except Exception:
                    proof["cleanup_failed"] = True
        if proof.get("cleanup_failed"):
            return proof, "environment", "独立检查沙箱清理失败"
        if cancelled() or book.plan_digest(plan) != version:
            return proof, "interrupted", "已取消或执行书版本变化"
        if error:
            return proof, "product", f"第 {trial} 次独立检查{error}"
    return proof, "", ""
