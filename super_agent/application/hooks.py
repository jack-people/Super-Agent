"""Runtime side of local Hooks. No untrusted code, arguments or raw results here."""
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import threading

from .. import hook_library as library
from ..agent_flows import _digest
from ..domain.clock import now

_LOG = logging.getLogger(__name__)
_audit = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hook-audit")
_capacity = threading.BoundedSemaphore(256)


def _record(root, row, uid, *, tool="", result="", duration=0, outcome="记录"):
    rule = library.current(row)
    try:
        with library.database(root, True) as db:
            db.execute("INSERT OR IGNORE INTO history(uid,project,rule,version,stamp,event,tool,result,"
                       "duration,action,outcome) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (_digest([uid, row["id"], row["version"]]), rule["project"], row["id"], row["version"],
                        now(), rule["event"], tool, result, duration, rule["action"], outcome))
    except Exception:
        _LOG.warning("Hook audit unavailable")


def _enqueue(fn, *args, **kwargs):
    if _capacity.acquire(blocking=False):
        try:
            _audit.submit(fn, *args, **kwargs).add_done_callback(lambda _: _capacity.release())
        except RuntimeError:
            _capacity.release()
    else:
        _LOG.warning("Hook audit backlog full")


def flush():
    """Finish queued metadata writes before the local state directory is released."""
    _audit.submit(lambda: None).result(timeout=5)


def pin(root, task, project):
    if root and library.path(root).exists():
        with library.database(root, True) as db:
            rows = [r for r in library._rows(db).values() if r["enabled"]
                    and library.current(r)["project"] == (project or "")
                    and library.current(r)["event"] == "PreToolUse"]
            if rows:
                frozen = [dict(r, versions={r["version"]: library.current(r)}) for r in rows]
                db.execute("INSERT OR IGNORE INTO guards VALUES(?,?)", (task, json.dumps(frozen)))


class ToolHooks:
    def __init__(self, root, task):
        self.root = root
        self.project = task.get("project_id") or ""
        self.guards = []
        self.role = ""
        self.plugins = set()
        with library.database(root) as db:
            saved = db.execute("SELECT data FROM guards WHERE task=?", (task["id"],)).fetchone()
            if saved:
                self.guards = json.loads(saved["data"])

    def select(self, node):
        self.role = node.get("role_id", "")
        self.plugins = {v["id"] for v in node.get("plugins", [])}

    def before(self, uid, name):
        denied = False
        for row in self.guards:
            rule = library.current(row)
            if rule["project"] == self.project and library.matches(rule, "PreToolUse", name, "", self.role):
                deny = rule["action"] == "deny"
                denied |= deny
                _enqueue(_record, self.root, row, uid, tool=name, outcome="已拦截" if deny else "已记录")
        return denied

    def after(self, uid, name, result):
        status = "success" if result.ok else "timeout" if result.code == "TIMEOUT" else "failure"
        _enqueue(_after, self.root, self.project, self.role, self.plugins, uid, name, status, result.duration_ms, now())


def _after(root, project, role, plugins, uid, name, status, duration, stamp):
    try:
        for row in library.rules(root).values():
            spec = library.current(row)
            if (row["enabled"] and row["since"] <= stamp and spec["project"] == project
                    and library.matches(spec, "PostToolUse", name, status, role)
                    and (not spec["plugin"] or spec["plugin"] in plugins and library.plugin_active(root, spec))):
                _record(root, row, uid, tool=name, result=status, duration=duration,
                        outcome="控制台提醒" if spec["action"] == "alert" else "已记录")
    except Exception:
        _LOG.warning("PostToolUse observation unavailable")


def observe(store, event, channels, policy):
    """Join an existing delivery, never create a second external send or un-suppress a report."""
    root = getattr(store, "model_settings_dir", None)
    topic = event.get("topic")
    if (topic not in ("ticket.status_changed", "thread.clarification_needed")
            or not root or not library.path(root).exists()):
        return
    payload = json.loads(event["payload"])
    status = payload.get("status", "") if topic == "ticket.status_changed" else ""
    decision = policy.evaluate(event, payload)
    with store.tx(write=False) as db:
        if topic == "ticket.status_changed":
            binding = db.execute("SELECT project_id FROM tasks WHERE id=?", (event["aggregate_id"],)).fetchone()
        else:
            binding = db.execute("SELECT project_id FROM thread_bindings WHERE thread_id=?",
                                 (event["aggregate_id"],)).fetchone()
    if not binding:
        return
    for row in library.rules(root).values():
        spec = library.current(row)
        if (not row["enabled"] or row["since"] > event["created_at"]
                or spec["project"] != (binding["project_id"] or "") or spec["event"] != topic):
            continue
        action = spec["action"]
        if not library.matches(spec, topic, "", status):
            outcome = "条件不匹配"
        elif action in library.CHANNELS:
            outcome = "复用渠道投递" if decision.should_notify and action in channels else "渠道不可用或策略静默"
        else:
            outcome = "控制台提醒" if action == "alert" else "已记录"
        _record(root, row, event["id"], result=status if status in library.EVENTS[topic] else "", outcome=outcome)
