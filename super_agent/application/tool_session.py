"""One request's capability registry. All lookups are scoped by the original event."""
from ..infrastructure import capture
import json
from dataclasses import dataclass
from time import monotonic
from typing import Callable

from ..domain.mandates import effective_permission_ceiling, verify_mandate
from . import work_items
from .context_builder import redact_sensitive_text
from .intent import local_intent


@dataclass(frozen=True)
class Tool:
    description: str
    invoke: Callable


class ToolSession:
    def __init__(self, store, config, event, thread, artifacts=None):
        self.store, self.config, self.event, self.thread = store, config, event, thread
        self.artifacts = artifacts
        self.calls = 0
        self.audit = []
        self.planning_errors = []
        self.inspected = set()
        self.runs = 0
        self.subject = ""
        self.deadline = monotonic() + 90
        self.tools = {
            "tasks": Tool("tasks(): find own work in current conversation. Optional subject must appear verbatim in the new trigger. Returns ids and states.", self.tasks),
            "status": Tool("status(id): verified task progress and evidence.", self.status),
        }
        perms = getattr(config, "router_permissions", None)
        if perms is None:
            perms = effective_permission_ceiling(config)
        elif config.mandate_permissions:
            perms = set(perms).intersection(config.mandate_permissions)
        if artifacts and "workspace.read" in perms:
            self.tools.update({
                "files": Tool("files(id): list available changed text files in a completed task snapshot.", self.files),
                "read": Tool("read(id,path,offset=0): read a chunk of a listed file.", self.read),
            })
            if config.executor_mode in ("opensandbox", "direct_model") and "checks.run" in perms and not event.get("read_only"):
                self.tools["run"] = Tool(
                    "run(id,path,args=[],stdin=''): execute a listed .py or .js entry in a disposable offline sandbox. "
                    "Python package modules supported. Only changed files present. Supply short sample input.", self.run)

    def _matches(self, db, subject=""):
        if not isinstance(subject, str) or len(subject) > 120 or (subject and subject not in self.event["text"]):
            raise ValueError
        return work_items.planning_targets(db, self.event, self.thread, subject)

    def tasks(self, subject=""):
        with self.store.tx(write=False) as db:
            rows = self._matches(db, subject)
        self.subject = subject
        return [{"id": r["id"], "goal": r["goal"][:120], "status": r["status"],
                 "previous_artifact": bool(r.get("previous_artifact"))} for r in rows[:8]]

    def _target(self, db, task_id):
        matches = self._matches(db, self.subject)
        if any(r.get("previous_artifact") for r in matches):
            matches = [r for r in matches if r["id"] == task_id]
        if len(matches) != 1 or matches[0]["id"] != task_id:
            raise ValueError
        return matches[0]

    def status(self, id):
        with self.store.tx(write=False) as db:
            return work_items.progress(db, [self._target(db, id)])

    def _snapshot(self, task_id, *, execute=False):
        with self.store.tx(write=False) as db:
            item = self._target(db, task_id)
            if item["status"] not in ("ready_for_review", "accepted", "inspection_completed") or item["cancel_requested"]:
                raise ValueError
            row = db.execute("SELECT * FROM mandates WHERE ticket_id=? ORDER BY created_at DESC LIMIT 1",
                             (task_id,)).fetchone()
            check = verify_mandate(dict(row) if row else None, repository=self.config.repository,
                                   executor_mode=self.config.executor_mode)
            if not check.valid or "workspace.read" not in check.permissions or (execute and "checks.run" not in check.permissions):
                raise ValueError
            result = json.loads(db.execute("SELECT result FROM tasks WHERE id=?", (task_id,)).fetchone()["result"])
        return self.artifacts.load(task_id, result["snapshot_id"], result["snapshot_sha256"])

    def files(self, id):
        return sorted(self._snapshot(id))[:80]

    def read(self, id, path, offset=0):
        if type(offset) is not int or offset < 0:
            raise ValueError
        text = self._snapshot(id)[path].decode("utf-8")
        return {"text": text[offset:offset + 1600], "length": len(text)}

    def run(self, id, path, args=None, stdin=""):
        if self.runs >= 2:
            raise ValueError
        files = self._snapshot(id, execute=True)
        if path not in files or not path.endswith((".py", ".js")):
            raise ValueError
        args = [] if args is None else args
        if (not isinstance(args, list) or len(args) > 12 or not isinstance(stdin, str) or len(stdin) > 512
                or any(not isinstance(x, str) or len(x) > 128 or "\0" in x for x in args)):
            raise ValueError
        self.runs += 1
        return self.artifacts.run(files, path, args, stdin)

    def observe(self, name, arguments):
        tool = self.tools.get(name)
        entry = {"tool": name if tool else "unknown", "ok": False}
        self.audit.append(entry)
        invocation = capture.Tool(entry["tool"], arguments)
        if not tool:
            invocation.finish(None, "blocked")
            return "Unavailable tool. Use the listed capabilities."
        invocation.start()
        try:
            result = tool.invoke(**arguments)
            text = redact_sensitive_text(json.dumps(result, ensure_ascii=False), max_chars=2000)
            entry["ok"] = name != "run" or result["exit_code"] == 0
            invocation.finish(result, "succeeded" if entry["ok"] else "failed")
            if entry["ok"] and name in ("files", "read", "run"):
                self.inspected.add(arguments["id"])
            return text
        except (ValueError, TypeError, KeyError, FileNotFoundError):
            invocation.finish(None, "blocked")
            return "Invalid arguments, ambiguous target, unavailable snapshot or permission denied. Check tasks or ask."
        except Exception:
            invocation.finish(None, "unknown")
            return "Tool unavailable. Do not claim success."

    def can_delegate(self):
        # A file or command output cannot authorize a new write.
        return not self.audit or local_intent(self.event)[0] in ("work", "fresh", "update", "inspect")
