"""Trusted, snapshot-bound verifier for the single approved data template."""
from pathlib import Path
from uuid import uuid4

from ..application import execution_book as book
from ..domain.errors import UserError
from ..domain.mandates import verify_mandate
from ..infrastructure import execution_lease
from ..infrastructure.consumer_leases import clock
from ..infrastructure.rsi_store import audit, encode
from ..runtime.step_verifier import verify_step_cases
from ..runtime.workspace_binding import ensure_no_reparse_components, read_repo_head
from ..tools.cli.testing import snapshot
from . import bundles
from .impact import PERMISSIONS, TARGET, scope
from .policy import authorized, require


def tree(root, commit):
    root = ensure_no_reparse_components(Path(root))
    require(read_repo_head(root) == commit, "工作树基线漂移")
    files = {}
    for path in root.rglob("*"):
        rel = path.relative_to(root).as_posix()
        if rel == ".git" or rel.startswith(".git/"):
            continue
        ensure_no_reparse_components(path)
        if path.is_dir():
            require(rel in ("examples", "examples/rsi"), "额外目录")
            continue
        require(rel in (*bundles.BASE, TARGET) and path.is_file() and path.stat().st_nlink == 1
                and path.stat().st_size < 1024, "未批准文件")
        files[rel] = path.read_bytes()
    return files


class FrozenGate:
    def __init__(self, store, config, task):
        self.store, self.config = store, config
        self.task, self.assignment = task["id"], task["assignment_id"]
        self.revision = task["rsi_revision"]
        manifest, bundle = self.current()
        require(book.approved(task.get("requirements")) == manifest["plan"]
                and not task.get("follow_up_events") and not task.get("agent_flow"), "执行书或指令已变化")
        require(tree(config.workspace_root, manifest["commit"]) == bundles.BASE, "基线副本异常")
        bundles.verify(bundle, manifest["plan"])

    def check(self, db):
        manifest, bundle, _ = authorized(db, self.config, self.revision, task=self.task, states=("queued",))
        row = db.execute("SELECT * FROM tasks WHERE id=?", (self.task,)).fetchone()
        require(row and row["status"] == "running" and not row["cancel_requested"]
                and row["current_assignment_id"] == self.assignment and row["base_commit"] == manifest["commit"]
                and row["actor"] == manifest["actor"]
                and execution_lease.owns(db, self.store, self.task, self.assignment), "执行权失效")
        mandate = db.execute("SELECT * FROM mandates WHERE ticket_id=? ORDER BY created_at DESC LIMIT 1",
                             (self.task,)).fetchone()
        result = verify_mandate(dict(mandate) if mandate else None, repository=self.config.repository,
                                executor_mode=self.config.executor_mode, current_iso=clock(db))
        require(result.valid and set(result.permissions) == set(PERMISSIONS), "授权已收窄")
        return manifest, bundle

    def current(self):
        with self.store.tx(write=False) as db:
            return self.check(db)

    def tool(self, name, args):
        self.current()
        # No commands, patches, MCP, symlinks or alternate spellings of the target.
        if name == "write_file" and args.get("path") == TARGET:
            if isinstance(args.get("content"), str) and len(args["content"].encode()) <= 256:
                return
        if name in ("step_complete", "plan_read", "task_status"):
            return
        with self.store.tx() as db:
            audit(db, self.revision, "scope_denied", "policy", task=self.task)
        raise UserError("该操作超出冻结范围")

    def __call__(self, config, client, gateway, *, files, baseline, plan, step, permissions, cancelled):
        manifest, bundle = self.current()
        require(plan == manifest["plan"] and baseline == bundles.BASE and step["case_ids"] == ["TC01"],
                "禁止替换验收内容")
        bundles.verify(bundle, plan)
        actual = scope(files, baseline)
        records = verify_step_cases(config, client, None, files=files, baseline=baseline, plan=plan, step=step,
                                    permissions=permissions, cancelled=cancelled, frozen=bundle)
        snap = snapshot(files)
        require(len(records) == 1 and records[0]["snapshot_sha256"] == snap, "用例缺失或重复")
        record = records[0]
        if record["status"] == "passed":
            require(record.get("test_count") == 1 and record.get("exit_code") == 0
                    and book.digest(record.pop("test_code", "")) == bundle["script_hash"], "用例未执行")
            bundles.window(files[TARGET])
        with self.store.tx() as db:
            self.check(db)
            body = dict(record, script_hash=bundle["script_hash"], assignment=self.assignment,
                        book=plan["version"], independent=record["status"] == "passed")
            db.execute("INSERT INTO rsi_receipts VALUES(?,?,?,?,?,?,?)",
                       (uuid4().hex, self.revision, step["id"], snap, manifest["bundle"], encode(body), clock(db)))
            audit(db, self.revision, "G2", "verifier", actual=actual, snapshot=snap)
        return records

    def review(self, result, files, baseline, permissions, client, cancelled):
        # Fixed template. No generator, model repair, test discovery or untrusted scripts.
        plan = result["plan"]
        step = {"id": "FINAL", "case_ids": ["TC01"]}
        records = self(self.config, client, None, files=files, baseline=baseline, plan=plan, step=step,
                       permissions=permissions, cancelled=cancelled)
        gate = book.verify_case_set(plan, step, result["snapshot_sha256"], {"case_results": records})
        passed = gate["passed"] == ["TC01"] and not cancelled()
        status = "passed" if passed else "failed"
        result.update(approved=passed, model="frozen-verifier", checks=records,
                      status="approved" if passed else "rejected", reason=records[0]["actual"],
                      items=[dict(id="AC01", status=status, actual=records[0]["actual"], fix="",
                                  evidence=["case:TC01:1"])],
                      counts={"passed": int(passed), "failed": int(not passed), "total": 1},
                      automation=dict(rounds=[], stop="frozen", final_full=True))
        return result
