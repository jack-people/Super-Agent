"""Fixed Python check profiles on fresh, disposable sandbox copies."""
import base64
import hashlib
import json
import re
import time

from ..base import ToolBase
from ..builtin.filesystem import safe_tool_path
from ..result import ToolResult

PROFILES = {
    "python_unittest": ["python3", "-B", "-m", "unittest", "discover", "-s", "tests"],
    "python_compile": ["python3", "-m", "compileall", "-q", "."],
}


def snapshot(files):
    manifest = {p: hashlib.sha256(raw).hexdigest() for p, raw in files.items()}
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()


def decode_files(changes):
    files = {}
    for name, encoded in changes["files"].items():
        path, error = safe_tool_path(name)
        if error or name != path:
            raise ValueError("Invalid sandbox snapshot path")
        files[path] = base64.b64decode(encoded, validate=True)
    return files


class RunCheckTool(ToolBase):
    name = "run_check"
    description = ("Run a fixed check on a disposable copy. python_unittest discovers tests/; "
                   "python_compile checks Python syntax only. Reads no caller-provided command.")
    required_permissions = frozenset({"checks.run", "workspace.read"})
    timeout_seconds = 120
    requires_sandbox = True
    has_side_effects = False
    parameters = {"type": "object", "properties": {
        "profile": {"type": "string", "enum": list(PROFILES)}}, "required": ["profile"]}

    def execute(self, context, arguments):
        if set(arguments) != {"profile"}:
            raise ValueError("Only a check profile is accepted")
        started = time.monotonic()
        profile = arguments["profile"]
        # A fresh attempt for the same profile replaces its earlier record on this snapshot;
        # records for other profiles stay so multiple required checks can all be satisfied.
        records = [r for r in context.extras.get("verification_records", [])
                   if isinstance(r, dict) and r.get("profile") != profile]
        context.extras["verification_records"] = records
        context.extras.pop("verification", None)
        main_id, client = context.require_sandbox()
        files = decode_files(client.download_changes(main_id))
        if not any(name.endswith(".py") for name in files):
            return ToolResult.failure("NOT_VERIFIED", "No Python files")
        digest = snapshot(files)
        sid = client.create_sandbox(image=context.extras.get("check_image", "python:3.12-slim"),
                                    timeout_seconds=120, env={}, network_policy="deny_all")
        if sid == main_id:
            raise RuntimeError("Check requires a distinct sandbox")
        try:
            client.upload_files(sid, files)
            if context.is_cancelled() or context.remaining_seconds() < 1:
                return ToolResult.failure("NOT_VERIFIED", "Check cancelled or deadline reached")
            result = client.run_command(sid, list(PROFILES[profile]), "/workspace",
                                        min(90, context.remaining_seconds()))
        finally:
            client.delete_sandbox(sid)
        output = str(result.get("stdout") or "") + "\n" + str(result.get("stderr") or "")
        code = result.get("exit_code")
        count = None
        verified = code == 0
        if profile == "python_unittest":
            counts = re.findall(r"^Ran (\d+) tests? in ", output, flags=re.M)
            count = int(counts[-1]) if counts else 0
            skipped = re.findall(r"skipped=(\d+)", output)
            verified = verified and count > (int(skipped[-1]) if skipped else 0)
        if verified:
            status = "passed"
        elif profile == "python_unittest" and (code == 5 or (count == 0 and code in (0, None))):
            status = "zero_tests"
        elif code in (124,) or "timed out" in output.lower():
            status = "timeout"
        elif re.search(r"ModuleNotFoundError|ImportError|No module named", output):
            status = "dependency_missing"
        else:
            status = "failed"
        info = {"profile": profile, "check_id": profile, "task_id": context.task_id,
                "snapshot_sha256": digest, "exit_code": code,
                "test_count": count, "passed": verified, "status": status,
                "source": "trusted_check_runner"}
        info["duration_ms"] = round((time.monotonic() - started) * 1000)
        info["output_sha256"] = hashlib.sha256(output.encode()).hexdigest()
        info["argv"] = list(PROFILES[profile])
        if context.remaining_seconds() > 0 and not context.is_cancelled() and time.monotonic() - started < self.timeout_seconds:
            records.append(dict(info))
            context.extras["verification_records"] = records
            context.extras["verification"] = info
        data = dict(info, output=output)
        if not verified:
            return ToolResult.failure("COMMAND_FAILED" if code and code not in (5,) else "NOT_VERIFIED",
                                      "Check failed or no tests executed", data=data)
        return ToolResult.success(data)
