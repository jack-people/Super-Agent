"""Fixed syntax and startup probes on an offline copy. No business assertions."""
from pathlib import PurePosixPath

from .delivery_review import _COMPILE, _run
from . import dashboard_dom as dom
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

# Only run in a disposable, network-isolated web-checks sandbox. A DOM load
# must actually finish. The generic 3-second server liveness test cannot tell
# a hung page from a successful start.
_DOM_START = r"""
const { JSDOM, VirtualConsole, ResourceLoader } = require('/opt/web-checks/node_modules/jsdom');
const { fileURLToPath } = require('node:url');
const path = require('node:path');
const fs = require('node:fs');
class LocalFiles extends ResourceLoader {
  fetch(url, options) {
    if (url.startsWith('data:')) return super.fetch(url, options);
    if (!url.startsWith('file:')) return Promise.reject(new Error('external resource'));
    const file = fileURLToPath(url);
    const relative = path.relative(process.cwd(), file);
    if (relative.startsWith('../') || path.isAbsolute(relative))
      return Promise.reject(new Error('non-project resource'));
    return fs.promises.readFile(file);
  }
}
const events = new VirtualConsole();
let failed = false;
events.on('jsdomError', error => {
  failed = true;
  console.error('DOM startup error:', error.type);
});
const timeout = setTimeout(() => process.exit(124), 15000);
JSDOM.fromFile('index.html', {
  runScripts: 'dangerously', resources: new LocalFiles(), virtualConsole: events,
  pretendToBeVisual: true
}).then(({window}) => {
  function loaded() {
    setImmediate(() => {
      clearTimeout(timeout);
      const modules = window.document.querySelector('script[type="module"]');
      window.close();
      if (modules) console.error('DOM probe does not support module scripts');
      process.exitCode = modules ? 126 : failed ? 1 : 0;
    });
  }
  if (window.document.readyState === 'complete') loaded();
  else window.addEventListener('load', loaded, {once: true});
}).catch(() => {
  clearTimeout(timeout);
  console.error('Unable to load index.html');
  process.exitCode = 1;
});
"""


def basic_checks(config, client, files, baseline, permissions, cancelled):
    records = _basic_checks(config, client, files, baseline, permissions, cancelled)
    # A disposable sandbox can fail before startup. Do not turn syntax failures,
    # revoked grants or an unsupported image into retries.
    if (not cancelled() and any(r["status"] == "error" and r.get("exit_code") not in (126, 127)
                                for r in records)
            and all(r["status"] in ("passed", "error") and not r.get("cleanup_failed") for r in records)):
        fresh = _basic_checks(config, client, files, baseline, permissions, cancelled)
        for row in fresh:
            row["sandbox_retry"] = True
        return fresh or records
    return records


def _basic_checks(config, client, files, baseline, permissions, cancelled):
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
    entry = dom.entry_for(files) if config.opensandbox_image == dom.BROWSER_IMAGE else None
    for path in js:
        if entry and path.endswith(".js"):
            # .js may be an ES module loaded directly by the HTML without package.json.
            steps.append(("node_syntax", ["node", "--experimental-detect-module", "--check", "./" + path]))
        else:
            steps.append(("node_syntax", ["node", "--check", "./" + path]))
    web = "index.html" in files and config.opensandbox_image.startswith("super-agent-web-checks:")
    if entry and (js or any(p.endswith((".html", ".htm", ".css")) for p in changed)):
        steps.append(("browser_start", dom.command(entry, "startup")))
    elif web and (js or "index.html" in changed or any(p.endswith(".css") for p in changed)):
        steps.append(("browser_start", ["node", "-e", _DOM_START]))
    elif js:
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
            if profile in ("python_start", "node_start"):
                argv = ["python", "-I", "-c", _START, *argv]
            records.append(_run(client, sid, profile, argv))
    except Exception as exc:
        records.append(dict(profile="startup", status="error", output=type(exc).__name__))
    finally:
        if sid is not None:
            try:
                client.delete_sandbox(sid)
            except Exception:
                records.append(dict(profile="startup_cleanup", status="error", cleanup_failed=True,
                                    output="基础检查沙箱清理失败，需要检查残留资源"))
    identity = snapshot(files)
    for record in records:
        record["snapshot_sha256"] = identity
    return records
