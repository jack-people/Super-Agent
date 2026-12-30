"""Recheck a sealed delivery. No dispatcher, worktree checkout, or developer session."""
import base64
from dataclasses import replace
from datetime import datetime
import hashlib
import json
import logging
from pathlib import Path
import subprocess
import threading
import time
from uuid import uuid4

from .. import model_management as models
from ..domain.clock import now
from ..domain.errors import UserError
from ..infrastructure import journal
from ..runtime.acceptance import review_summary
from ..runtime.delivery_review import review_delivery
from ..runtime.worker_budget import task_token_limit
from ..runtime.worker_checks import basic_checks
from ..runtime.workspace_binding import resolve_task_binding
from ..runtime.workspace_snapshot import safe_relative_posix_path
from ..tools.cli.testing import snapshot
from . import requirements

LEASE_SECONDS = 600
GRANTS = ("workspace.read", "checks.run")


def _baseline(binding, git):
    """Read the pinned blobs, including unchanged files, without checking out HEAD."""
    command = [git, "-C", str(binding.repo_root)]
    listing = subprocess.check_output(command + ["ls-tree", "-rlz", binding.base_commit], timeout=30)
    paths, objects, total = [], [], 0
    for line in listing.split(b"\0"):
        if not line:
            continue
        meta, name = line.split(b"\t", 1)
        mode, kind, oid, size = meta.split()
        path = name.decode("utf-8")
        rel = safe_relative_posix_path(path)
        if mode == b"120000":  # upload collection omits symlinks
            continue
        if kind != b"blob" or not rel or rel.as_posix() != path:
            raise UserError("基线存在无法安全读取的路径。")
        total += int(size)
        if total > 20_000_000 or len(paths) >= 2000:
            raise UserError("基线超出沙箱文件限制。")
        paths.append(path)
        objects.append(oid)
    data = subprocess.check_output(command + ["cat-file", "--batch"], input=b"".join(
        oid + b"\n" for oid in objects), timeout=30)
    result = {}
    offset = 0
    for path, oid in zip(paths, objects):
        start = data.index(b"\n", offset) + 1
        actual, kind, size = data[offset:start].split()
        offset = start + int(size) + 1
        if actual != oid or kind != b"blob" or data[offset-1:offset] != b"\n":
            raise UserError("无法核实原始基线。")
        result[path] = data[start:offset-1]
    return result


def _approved(review, plan, identity):
    items = review.get("items", [])
    checks = review.get("checks", [])
    return (review.get("approved") is True and review.get("status") == "approved"
            and review.get("plan") == plan and review.get("snapshot_sha256") == identity
            and [i["id"] for i in items] == [i["id"] for i in plan["criteria"]]
            and all(i.get("evidence") and not i.get("blocked") for i in items)
            and all(i.get("status") == "passed" and i.get("snapshot_sha256") == identity
                    and i.get("version") == plan["version"] for i in items + checks)
            and all(any(c.get("profile") == "functional_" + ac["id"] for c in checks)
                    for ac in plan["criteria"] if ac["method"] == "test"))


class SnapshotRecheck:
    def __init__(self, delivery, ticket, digest):
        self.delivery = delivery
        self.engine, self.store = delivery.engine, delivery.store
        self.config = self.engine.config
        self.ticket, self.digest = ticket, digest
        self.run_id = uuid4().hex
        self.next_poll = 0

    def _authorize(self, db):
        if db.execute("SELECT 1 FROM rsi_task_link WHERE task_id=?", (self.ticket,)).fetchone():
            raise UserError("RSI 复验须使用冻结包，禁止通用探针修复")
        task, result, runnable = self.delivery._ticket(db, self.ticket, self.digest, recheck=True)
        if (not runnable or self.engine.config is not self.config or self.config.executor_mode != "direct_model"
                or not self.config.executor_review_enabled or not set(GRANTS) <= set(self.config.verifier_permissions)
                or result.get("mode") != "direct_model" or result.get("block_reason") != "evaluator_review_failed"
                or task["current_assignment_id"] or not task["workspace"]):
            raise UserError("仅允许对已结束开发、因验收被阻断且有检查权限的快照复验。")
        latest = db.execute(
            "SELECT t.id FROM tasks t JOIN work_tickets l ON l.ticket_id=t.id WHERE l.work_id="
            "(SELECT work_id FROM work_tickets WHERE ticket_id=?) ORDER BY t.created_at DESC,t.id DESC LIMIT 1",
            (self.ticket,)).fetchone()
        thread = db.execute(
            "SELECT k.id,k.status,h.status AS state FROM tickets k JOIN threads h ON h.id=k.thread_id "
            "WHERE k.thread_id=? ORDER BY k.created_at DESC,k.id DESC LIMIT 1", (task["thread_id"],)).fetchone()
        if (not latest or latest["id"] != self.ticket or not thread or thread["id"] != self.ticket
                or thread["status"] != "blocked" or thread["state"] != "blocked"):
            raise UserError("对话或任务已有更新，请核对最新一轮。")
        row = db.execute("SELECT plan_json FROM evaluations WHERE trigger_id=? ORDER BY created_at DESC LIMIT 1",
                         (task["event_id"],)).fetchone()
        plan = requirements.approved(json.loads(row["plan_json"]).get("requirements")) if row else None
        if not plan or not plan.get("criteria") or not plan.get("allow_checks"):
            raise UserError("找不到可执行检查的已确认需求。")
        key = (task["thread_id"], task["project_id"], task["binding_version"], task["base_commit"], task["attempt"],
               result["snapshot_id"], result["snapshot_request_id"], result["sha256"], plan["version"])
        if hasattr(self, "key") and self.key != key:
            raise UserError("复验期间任务、授权或需求已变化。")
        self.key = key
        return task, result, plan

    def _source(self, task, result, plan):
        snapshots = self.engine.router.artifacts.snapshots
        sid = result["snapshot_id"]
        manifest = snapshots.manifest(
            sid, expected_project_id=task["project_id"], expected_binding_version=task["binding_version"],
            expected_base_commit=task["base_commit"], expected_ticket_id=self.ticket,
            expected_request_id=result["snapshot_request_id"], expected_digest=self.digest)
        if (manifest.get("scope") != "full" or manifest.get("format") != 2 or manifest["attempt"] != task["attempt"]
                or manifest["head_sha"] != task["base_commit"] or snapshots.uri(sid) != result["snapshot_uri"]):
            raise UserError("缺少与本轮执行一致的完整快照。")
        files = {p: base64.b64decode(v, validate=True) for p, v in manifest["files"].items()}
        identity = snapshot(files)
        path = Path(task["workspace"]) / "report.json"
        if (not files or str(path) != result["artifact"] or path.is_symlink() or not path.is_file()
                or path.stat().st_size > 64_000_000):
            raise UserError("原执行报告缺失或不可核验。")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != result["sha256"]:
            raise UserError("原执行报告校验失败。")
        report = json.loads(raw)
        previous = report.get("evaluator_review") or {}
        gate = report.get("final_gate") or {}
        if (report.get("task_id") != self.ticket or report.get("attempt") != task["attempt"]
                or report.get("snapshot_id") != sid or report.get("snapshot_sha256") != self.digest
                or report.get("return_code") != 0 or report.get("stop_reason") != "evaluator_review_failed"
                or not gate.get("ok") or not gate.get("committed") or gate.get("snapshot_sha256") != identity
                or report.get("acceptance_plan") != plan or previous.get("plan") != plan
                or previous.get("snapshot_sha256") != identity or previous.get("approved") is not False):
            raise UserError("执行未完成，或已批准的需求、执行报告与快照内容不一致。")
        return files, identity, report

    def _probes(self, directory, result, report):
        """Prefer previously corrected probes, but never reuse the old verdicts."""
        original = report["evaluator_review"]
        for run in reversed(result["rechecks"][:-1]):
            if not run.get("sha256") or run.get("digest") != self.digest:
                continue
            path = directory / "rechecks" / (run["id"] + ".json")
            if not path.is_file() or path.is_symlink():
                continue
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != run["sha256"]:
                raise UserError("历史复验报告校验失败。")
            prior = json.loads(raw)
            if (prior.get("task_id") == self.ticket and prior.get("run_id") == run["id"]
                    and prior.get("original_report_sha256") == result["sha256"]
                    and prior.get("plan") == original["plan"]
                    and prior.get("snapshot_sha256") == original["snapshot_sha256"]
                    and prior.get("items")):
                return prior
        return original

    def _save(self, db, result):
        db.execute("UPDATE tasks SET result=?,updated_at=? WHERE id=?",
                   (json.dumps(result, ensure_ascii=False), now(), self.ticket))

    def start(self, previous):
        with self.store.tx(write=False) as db:
            task, result, plan = self._authorize(db)
        self.thread = task["thread_id"]
        self._source(task, result, plan)
        with self.store.tx() as db:
            self.store.lock_thread(db, self.thread)
            self.store.lock_task(db, self.ticket)
            task, result, plan = self._authorize(db)
            history = result.setdefault("rechecks", [])
            last = history[-1] if history else {}
            if last.get("id", "") != previous:
                raise UserError("已有新的复验记录，请刷新后查看。")
            stamp = now()
            if last.get("status") == "running":
                age = datetime.fromisoformat(stamp) - datetime.fromisoformat(last["heartbeat"])
                if age.total_seconds() < LEASE_SECONDS:
                    raise UserError("独立复验正在进行，请勿重复提交。")
                last.update(status="interrupted", finished_at=stamp)
            history.append(dict(id=self.run_id, status="running", digest=self.digest, version=plan["version"],
                                started_at=stamp, heartbeat=stamp, total=len(plan["criteria"])))
            self._save(db, result)
            self.store.log(db, self.ticket, "独立复验开始，仅验收已封存快照 " + self.digest)
        try:
            threading.Thread(target=self.run, name="snapshot-recheck", daemon=True).start()
        except Exception:
            self._interrupt()
            raise
        return {"status": "rechecking", "run_id": self.run_id}

    def _active(self, db):
        task, result, plan = self._authorize(db)
        last = result["rechecks"][-1]
        if last["id"] != self.run_id or last["status"] != "running":
            raise InterruptedError
        return task, result, plan

    def _cancelled(self):
        clock = time.monotonic()
        if clock >= self.deadline:
            return True
        if clock >= self.next_poll:
            try:
                with self.store.tx() as db:
                    self.store.lock_task(db, self.ticket)
                    _, result, _ = self._active(db)
                    result["rechecks"][-1]["heartbeat"] = now()
                    self._save(db, result)
                self.next_poll = clock + 10
            except Exception:
                return True
        return False

    def run(self):
        try:
            with self.engine.execution_operation(), journal.for_task(self.store, self.ticket):
                status = self._run()
        except Exception as exc:
            logging.warning("Snapshot recheck %s stopped (%s)", self.run_id, type(exc).__name__)
            self._interrupt()
            return
        self.engine._publish_finish(self.ticket, status)

    def _run(self):
        with self.store.tx(write=False) as db:
            task, result, plan = self._active(db)
        executor = self.engine.router.artifacts.executor()
        directory = Path(executor.model_dir)
        self.deadline = executor._task_deadline()
        files, identity, report = self._source(task, result, plan)
        binding = resolve_task_binding(task, self.store, self.config, git_bin=executor.git, persist=False)
        baseline = _baseline(binding, executor.git)
        if files == baseline or self._cancelled():
            raise InterruptedError
        journal.note("verification.recheck", {"run_id": self.run_id, "snapshot_sha256": identity})
        basic = basic_checks(self.config, executor.client, files, baseline, GRANTS, self._cancelled)
        failed = [c for c in basic if c["status"] != "passed"]
        if failed:
            review = dict(approved=False, status="unavailable", stage="startup", plan=plan,
                          snapshot_sha256=identity, items=[], checks=basic, reason="基础检查未通过")
        else:
            config = replace(self.config, executor_task_tokens=task_token_limit(directory, self.config.executor_task_tokens))
            with models.model_session(directory, config, self.ticket, deadline=self.deadline,
                                      ledger=executor.ledger, cancelled=self._cancelled):
                review = review_delivery(
                    config, task, report, basic, "", files=files, baseline=baseline, permissions=GRANTS,
                    client=executor.client, cancelled=self._cancelled, plan=plan,
                    inspected=report["evaluator_review"].get("evidence", {}).get("changed_text", {}).keys(),
                    recheck=self._probes(directory, result, report))
        if self._cancelled():
            raise InterruptedError
        review.update(worker_checks=basic, run_id=self.run_id, task_id=self.ticket, manifest_sha256=self.digest,
                      original_report_sha256=result["sha256"], finished_at=now())
        approved = _approved(review, plan, identity)
        if approved != review["approved"]:
            raise UserError("复验结果不完整。")
        folder = directory / "rechecks"
        folder.mkdir(exist_ok=True)
        path = folder / (self.run_id + ".json")
        raw = json.dumps(review, ensure_ascii=False, indent=2).encode()
        with path.open("xb") as stream:
            stream.write(raw)
        sha = hashlib.sha256(raw).hexdigest()
        status = "ready_for_review" if approved else "blocked"
        with self.store.tx() as db:
            self.store.lock_thread(db, self.thread)
            self.store.lock_task(db, self.ticket)
            task, result, plan = self._active(db)
            self._source(task, result, plan)
            stamp = now()
            last = result["rechecks"][-1]
            last.update(status=review["status"], finished_at=stamp, sha256=sha,
                        passed=review.get("counts", {}).get("passed", 0),
                        repaired=[p["id"] for p in review.get("probe_repairs", [])])
            result["review_summary"] = review_summary(review)
            for check in failed:
                product = check["status"] == "failed" and check["profile"] in ("python_compile", "node_syntax")
                result["review_summary"]["failures"].append(dict(
                    id=check["profile"], failure_kind="product" if product else "environment",
                    actual=check["output"][:500], fix="核对语法错误。" if product else "核对启动检查和沙箱环境。"))
            db.execute("INSERT INTO artifacts(id,ticket_id,assignment_id,uri,sha256,kind,created_at) "
                       "VALUES(?,?,NULL,?,?,?,?)", (self.run_id, self.ticket, str(path), sha, "verification-report", stamp))
            if approved:
                result.update(block_reason=None, summary=f"原快照独立复验通过，共 {last['total']} 项，等待人工验收。")
                db.execute("UPDATE tasks SET status=?,error=NULL,failure_category=NULL WHERE id=?", (status, self.ticket))
                db.execute("UPDATE tickets SET status=?,updated_at=? WHERE id=?", (status, stamp, self.ticket))
                db.execute("UPDATE threads SET status='awaiting_review',last_snapshot_id=?,updated_at=? WHERE id=?",
                           (result["snapshot_id"], stamp, self.thread))
            else:
                result["summary"] = f"独立复验未通过，已通过 {last['passed']}/{last['total']} 项。未启动开发。"
                db.execute("UPDATE tasks SET error=? WHERE id=?", (review["reason"][:1200], self.ticket))
            self._save(db, result)
            self.store.log(db, self.ticket, result["summary"], "info" if approved else "error")
        journal.note("verification.recheck_done", last)
        return status

    def _interrupt(self):
        with self.store.tx() as db:
            self.store.lock_task(db, self.ticket)
            row = db.execute("SELECT result,status FROM tasks WHERE id=?", (self.ticket,)).fetchone()
            if not row or row["status"] != "blocked":
                return
            result = json.loads(row["result"] or "{}")
            last = (result.get("rechecks") or [{}])[-1]
            if last.get("id") == self.run_id and last["status"] == "running":
                last.update(status="interrupted", finished_at=now())
                self._save(db, result)
                self.store.log(db, self.ticket, "独立复验中断，未放行。请核对授权、快照、验收模型和沙箱。", "error")
