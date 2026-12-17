"""Fixed syntax and startup probes on an offline copy. No business assertions."""
from pathlib import PurePosixPath

from .delivery_review import _COMPILE, _run
from ..tools.cli.testing import snapshot

_START = """import subprocess, sys
p = subprocess.Popen(sys.argv[1:])
try:
    sys.exit(p.wait(timeout=3))
except subprocess.TimeoutExpired:
    print('process alive after 3 seconds')
finally:
    if p.poll() is None:
        p.kill()
        p.wait()
"""


def basic_checks(config, client, files, baseline, permissions, cancelled):
    changed = sorted(p for p in files if files[p] != baseline.get(p))
    py = [p for p in changed if p.endswith(".py")]
    js = [p for p in changed if p.endswith((".js", ".mjs", ".cjs"))]
    steps = []
    if py:
        steps.append(("python_compile", ["python", "-I", "-B", "-c", _COMPILE, *py]))
        entries = [p for p in ("main.py", "app.py", "__main__.py") if p in files]
        modules = [p for p in py if not PurePosixPath(p).name.startswith("test")
                   and "tests" not in PurePosixPath(p).parts and not p.endswith("__init__.py")]
        if modules:
            if entries:
                steps.append(("python_start", ["python", "-B", "./" + entries[0]]))
            else:
                for path in modules:
                    name = ".".join(PurePosixPath(path).with_suffix("").parts)
                    steps.append(("python_import", ["python", "-B", "-c",
                                  "import importlib,sys; importlib.import_module(sys.argv[1])", name]))
    for path in js:
        steps.append(("node_syntax", ["node", "--check", "./" + path]))
    if js:
        entry = next((p for p in ("server.js", "index.js", "main.js") if p in files), None)
        if entry and "index.html" not in files:
            steps.append(("node_start", ["node", "./" + entry]))
        else:
            steps.append(("browser_start", None))
    records = []
    if not steps:
        return records
    sid = None
    try:
        if not set(permissions).intersection({"checks.run", "commands.run"}):
            return [dict(profile="startup", status="denied", output="未授权基础检查")]
        sid = client.create_sandbox(image=config.opensandbox_image, timeout_seconds=config.opensandbox_timeout_seconds,
                                    network_policy="deny_all", env={})
        client.upload_files(sid, files)
        for profile, argv in steps:
            if cancelled():
                raise InterruptedError
            if not argv:
                records.append(dict(profile=profile, status="unsupported", output="缺少可用的启动检查"))
                continue
            if profile.endswith("_start"):
                argv = ["python", "-I", "-c", _START, *argv]
            records.append(_run(client, sid, profile, argv))
    except Exception as exc:
        records.append(dict(profile="startup", status="error", output=type(exc).__name__))
    finally:
        if sid is not None:
            client.delete_sandbox(sid)
    identity = snapshot(files)
    for record in records:
        record["snapshot_sha256"] = identity
    return records
