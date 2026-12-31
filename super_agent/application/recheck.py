"""Recheck sealed files. A verified step can release the same task to its worker queue."""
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
from ..runtime.probe_session import stop_message
from ..runtime.worker_budget import task_token_limit
from ..runtime.worker_checks import basic_checks
from ..runtime.workspace_binding import resolve_task_binding
from ..runtime.workspace_snapshot import safe_relative_posix_path
from ..tools.cli.testing import snapshot
from . import execution_book as book, requirements, step_resume


def blocked_step(report, plan, identity):
    """Only the failed step sealed with this report. Never authorize final delivery."""
    transitions = report.get("context_step_transitions") or []
    last = transitions[-1] if transitions else {}
    gate = report.get("final_gate") or {}
    evidence, outcome = last.get("evidence") or {}, last.get("finalized") or {}
    step = book.step_by_id(plan, evidence.get("step_id"))
    rows = evidence.get("case_results") or []
    if (not step or plan.get("schema_version") != 2 or plan.get("frozen")
            or report.get("evaluator_review") or gate.get("ok") is not False
            or outcome.get("ok") is not False or outcome.get("step_id") != step["id"]
            or evidence.get("task_id") != report.get("task_id")
            or evidence.get("snapshot_sha256") != identity
            or sorted(r.get("case_id", "") for r in rows) != sorted(step["case_ids"])
            or any(r.get("snapshot_sha256") != identity or r.get("frozen") for r in rows)
            or any(c.get("frozen") for c in book.cases_for(plan, step["case_ids"]))
            or not any(r.get("profile") in ("dashboard_dom", "python_unittest")
                       and r.get("status") != "passed" and r.get("repair_stop") for r in rows)):
        raise UserError("仅允许复验与封存快照一致的被阻断验收步骤。")
    return step, rows


def replay_step(config, client, gateway, files, baseline, plan, report, cancelled, *, prior=None):
    from ..runtime.probe_session import StepProbes
    from ..runtime.step_verifier import verify_step_cases
    identity = snapshot(files)
    book.validate_plan(plan)
    if report.get("acceptance_plan") != plan:
        raise UserError("复验执行书不一致。")
    step, original = blocked_step(report, plan, identity)
    scope = StepProbes()
    scripts = scope.scripts_for(plan)
    previous = [r for t in report["context_step_transitions"][:-1]
                for r in (t.get("evidence") or {}).get("case_results", [])
                if r.get("case_id") in step["case_ids"] and r.get("snapshot_sha256") == identity]
    for row in previous:
        scope.restore(plan, row, identity)
    for row in [*original, *(prior or [])]:
        if row.get("snapshot_sha256") != identity or row.get("case_id") not in step["case_ids"]:
            raise UserError("原用例与快照不匹配。")
        key = "case:" + row["case_id"]
        if row.get("test_code") and (key not in scripts or row["status"] == "passed"):
            scripts[key] = row["test_code"]
        scope.restore(plan, row, identity)
    rows = verify_step_cases(config, client, gateway, files=files, baseline=baseline, plan=plan,
                             step=step, permissions=GRANTS, cancelled=cancelled, step_probes=scope)
    verified = book.verify_case_set(plan, step, identity, {"case_results": rows})
    complete = bool(verified["required"] and verified["passed"] == verified["required"]
                    and sorted(r.get("case_id", "") for r in rows) == sorted(verified["required"]))
    return dict(approved=False, status="step_passed" if complete else "step_failed", plan=plan,
                step_id=step["id"], snapshot_sha256=identity, checks=rows, items=[],
                counts={"passed": len(verified["passed"])}, coverage=verified,
                reason="步骤复验通过，等待校验续跑条件。" if complete else "本步骤未通过，保留原快照。")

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
    if plan.get("cases"):
        rows = [r for r in checks if r.get("case_id")]
        ids = [c["id"] for c in plan["cases"]]
        if (sorted(r["case_id"] for r in rows) != sorted(ids) or
                book.verify_case_set(plan, {"case_ids": ids}, identity, {"case_results": rows})["passed"] != ids):
            return False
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
                or result.get("mode") != "direct_model" or not result.get("block_reason")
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
        self.step_only = result["block_reason"] != "evaluator_review_failed"
        key = (task["thread_id"], task["project_id"], task["binding_version"], task["base_commit"], task["attempt"],
               result["snapshot_id"], result["snapshot_request_id"], result["sha256"], plan["version"],
               result["block_reason"])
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
        if self.step_only:
            if (report.get("task_id") != self.ticket or report.get("attempt") != task["attempt"]
                    or report.get("snapshot_id") != sid or report.get("snapshot_sha256") != self.digest
                    or report.get("return_code") != 0 or report.get("acceptance_plan") != plan
                    or report.get("stop_reason") != result["block_reason"]):
                raise UserError("步骤复验的原始记录不一致。")
            self.step, _ = blocked_step(report, plan, identity)
            return files, identity, report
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
        original = report.get("evaluator_review") or {}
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
            if self.step_only:
                if (prior.get("task_id") != self.ticket or prior.get("run_id") != run["id"]
                        or prior.get("original_report_sha256") != result["sha256"]
                        or prior.get("step_id") != self.step["id"] or prior.get("plan") != report["acceptance_plan"]
                        or prior.get("snapshot_sha256") != report["context_step_transitions"][-1]["evidence"]["snapshot_sha256"]):
                    raise UserError("历史步骤复验不匹配。")
                if prior.get("stage") == "startup":
                    continue
                return prior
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
            if self.step_only:
                history[-1].update(step_id=self.step["id"], total=len(self.step["case_ids"]))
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
        if status == "queued":
            self.engine.wake_workers()
        elif not self.step_only:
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
        if self.step_only and failed:
            review = dict(approved=False, status="step_failed", step_id=self.step["id"], plan=plan,
                          snapshot_sha256=identity, items=[], checks=[], stage="startup",
                          reason="基础检查未通过，未继续运行步骤验收。")
        elif self.step_only:
            from ..adapters.models import HttpJsonModelGateway
            config = replace(self.config, executor_task_tokens=task_token_limit(directory, self.config.executor_task_tokens))
            with models.model_session(directory, config, self.ticket, deadline=self.deadline,
                                      ledger=executor.ledger, cancelled=self._cancelled):
                review = replay_step(config, executor.client, models.gateway(config, "step_verifier", HttpJsonModelGateway),
                                     files, baseline, plan, report, self._cancelled,
                                     prior=self._probes(directory, result, report).get("checks"))
        elif failed:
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
        if self.step_only and review["status"] == "step_passed":
            if not step_resume.verified_step(review, plan, identity):
                raise UserError("步骤复验缺少有效证据。")
            step_resume.prepare(report, review, files)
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
            if self.step_only:
                if approved or review.get("step_id") != self.step["id"]:
                    raise UserError("步骤复验不得改变交付状态。")
                last["repaired"] = [r["case_id"] for r in review["checks"] if r["status"] == "passed" and (
                    r.get("correction") or len(r.get("contract_evidence", {}).get("attempts", [])) > 1)]
                # Only share bounded host diagnostics, not probe source or captured page output.
                if review["status"] == "step_failed":
                    last["findings"] = [
                        dict(case_id=r["case_id"], kind=r.get("failure_kind"),
                             reason=r["actual"][:300] if r.get("contract_failure") and r.get("actual")
                             else stop_message(r))
                        for r in review["checks"] if r.get("case_id") and r.get("status") != "passed"
                        and (r.get("contract_failure") or r.get("repair_stop"))
                    ][:5]
                db.execute("INSERT INTO artifacts(id,ticket_id,assignment_id,uri,sha256,kind,created_at) "
                           "VALUES(?,?,NULL,?,?,?,?)", (self.run_id, self.ticket, str(path), sha, "verification-report", stamp))
                if review["status"] == "step_passed":
                    issue = step_resume.enqueue(db, self.config, task, result, plan, review, stamp)
                    if issue:
                        last["continuation_error"] = issue
                    else:
                        status = "queued"
                self._save(db, result)
                detail = result["summary"] if status == "queued" else last.get("continuation_error", "保持阻断。")
                self.store.log(db, self.ticket, f"原快照复验 {last['passed']}/{last['total']}，{detail}")
                return status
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
