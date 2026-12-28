"""Produce requested web test logs before sealing a delivery. These are not acceptance evidence."""
import json
import re

from .delivery_review import _run
from ..tools.cli.testing import snapshot

ENTRIES = "test-entries.json"
RESULTS = "test-results.json"
INSTRUCTIONS = (
    "For the requested actual test results, create test-entries.json at the project root. "
    'It must be a JSON object mapping each test name to its Node.js entry path, e.g. {"layout":"test-layout.js"}. '
    "Use 1-8 distinct simple relative .js, .mjs or .cjs paths without flags. Document each node command. "
    "On submission the host runs these entries separately on offline copies and adds test-results.json "
    "with actual outputs and exit codes before independent review. Do not create that output yourself. "
)


def requested(config, plan, baseline):
    delivery = str(plan.get("delivery") or "")
    return (config.opensandbox_image.startswith("super-agent-web-checks:")
            and plan.get("allow_checks") and not plan.get("cases")
            and any(c.get("method") == "test" for c in plan.get("criteria", []))
            and {"workspace.read", "checks.run"} <= set(config.verifier_permissions)
            and re.search(r"测试|\btests?\b", delivery, re.I) is not None
            and re.search(r"(?:运行|测试)(?:结果|记录)|\b(?:results?|run logs?)\b", delivery, re.I) is not None
            and not any(p.lower() in (ENTRIES, RESULTS) for p in baseline))


def collect(config, client, files, *, authorized):
    raw = files[ENTRIES]
    if len(raw) > 4096:
        raise ValueError("oversized test entry list")
    entries = json.loads(raw)
    if not isinstance(entries, dict) or not 1 <= len(entries) <= 8:
        raise ValueError("expected 1-8 named test entries")
    for name, path in entries.items():
        if (not name.strip() or len(name) > 100 or not isinstance(path, str)
                or not re.fullmatch(r"(?:[\w-]+/)*[\w-]+(?:\.[\w-]+)*\.[cm]?js", path)
                or path not in files):
            raise ValueError("invalid test entry")
    if len(set(entries.values())) != len(entries):
        raise ValueError("duplicate test entry")
    bundle = {p: data for p, data in files.items() if p != RESULTS}
    records = []
    for name, path in entries.items():
        if not authorized():
            raise PermissionError("test recording not authorized")
        sid = client.create_sandbox(image=config.opensandbox_image, timeout_seconds=config.opensandbox_timeout_seconds,
                                    network_policy="deny_all", env={})
        try:
            client.upload_files(sid, bundle)
            if not authorized():
                raise PermissionError("test recording stopped")
            record = _run(client, sid, "project_test", ["node", "./" + path])
            records.append(dict(name=name, entry=path, **record))
        finally:
            client.delete_sandbox(sid)
    return json.dumps({"input_sha256": snapshot(bundle), "results": records}, ensure_ascii=False, indent=2) + "\n"
