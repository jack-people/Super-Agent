"""Authenticated dashboard review of immutable, ticket-scoped deliverables."""
import base64
from contextlib import contextmanager
import difflib
import hashlib
import logging
import os
import json
from pathlib import Path
import re
import subprocess
import time
from uuid import uuid4

from ..domain.clock import now
from ..domain.errors import UserError
from ..infrastructure.traffic import count_event
from ..domain.mandates import effective_permission_ceiling, verify_mandate
from ..runtime.review_sandbox import ReviewSandbox, entries, test_dirs
from ..runtime.output_store import archive_bytes, temporary_conflict
from ..runtime import delivery_storage as assets
from .projects import verify_project_binding
from ..runtime.workspace_binding import WorkspaceBindingError, resolve_task_binding
from ..runtime.workspace_snapshot import safe_relative_posix_path
from .context_builder import redact_sensitive_text


class _ExportBusy(UserError):
    """A temporary file conflict, distinct from a rejected delivery."""


class DeliveryReview:
    def __init__(self, engine, outputs=None):
        self.engine = engine
        self.store = engine.store
        self.sandbox = ReviewSandbox()
        self.outputs = outputs

    def publish_ready(self, ticket):
        """Publish after commit. A local export error must not retry a completed coding task."""
        try:
            with self.store.tx(write=False) as db:
                # An isolated experiment has no business delivery directory. Its only
                # output is a snapshot and protected experiment evidence.
                if db.execute("SELECT 1 FROM rsi_task_link WHERE task_id=?", (ticket,)).fetchone():
                    return
                row = db.execute("SELECT result FROM tasks WHERE id=? AND status='ready_for_review' "
                                 "AND current_assignment_id IS NULL", (ticket,)).fetchone()
                result = json.loads(row["result"] or "{}") if row else {}
                from ..infrastructure.execution_lease import current
                session = current()
                if session and result and not db.execute(
                        "SELECT 1 FROM artifacts r JOIN assignments a ON a.id=r.assignment_id "
                        "WHERE r.ticket_id=? AND a.ticket_id=r.ticket_id AND a.id=? AND a.worker_id=? "
                        "AND a.status='succeeded' AND r.kind='workspace-snapshot' AND r.uri=? AND r.sha256=?",
                        (ticket, session.assignment, session.worker, result.get("snapshot_uri"),
                         result.get("snapshot_sha256"))).fetchone():
                    return
            if isinstance(result, dict) and result.get("delivery_archive"):
                # Archive and its deterministic ZIP digest committed with the
                # ticket. Never create writable aliases into shared objects.
                return
            if isinstance(result, dict) and result.get("snapshot_id"):
                for delay in (0.15, 0.5, None):
                    try:
                        # Re-read the grant, pinned digest and assignment on each
                        # attempt. OutputStore verifies an already published winner.
                        self.handle(ticket, {"action": "export", "digest": result.get("snapshot_sha256")})
                        return
                    except _ExportBusy:
                        if delay is None:
                            raise
                        count_event(self.store, "export_retries")
                        time.sleep(delay)
        except Exception as exc:
            count_event(self.store, "export_failures")
            reason = exc.__context__ if isinstance(exc.__context__, OSError) else exc
            logging.warning("Could not export ticket %s to out (%s, code=%s). Retry from the review panel.",
                            ticket, type(reason).__name__, getattr(reason, "winerror", None)
                            or getattr(reason, "errno", None))

    def _publish(self, task, digest, files, *, restore=""):
        with self.store.tx(write=False) as db:
            work = db.execute(
                "SELECT w.id,w.goal FROM work_items w JOIN work_tickets l ON l.work_id=w.id "
                "WHERE l.ticket_id=? AND w.repository=? AND w.owner=?",
                (task["id"], task["repository"], task["actor"]),
            ).fetchone()
            if not work or self.outputs is None:
                raise UserError("无法确定交付目录。")
            number = db.execute(
                "SELECT COUNT(*) AS n FROM work_tickets l JOIN tasks t ON t.id=l.ticket_id "
                "WHERE l.work_id=? AND (t.created_at<? OR (t.created_at=? AND t.id<=?))",
                (work["id"], task["created_at"], task["created_at"], task["id"]),
            ).fetchone()["n"]
        @contextmanager
        def commit_export():
            with self.store.tx() as db:
                self.store.lock_task(db, task["id"])
                current, _, _ = self._ticket(db, task["id"], digest, restore=bool(restore))
                if (current["result"] != task["result"] or current["attempt"] != task["attempt"]
                        or current["current_assignment_id"]):
                    raise UserError("交付归属已变化，请刷新后重试。")
                yield

        options = {}
        if restore:
            options["restore"] = restore
        policy = self.engine.config.delivery_storage.get(task.get("project_id"))
        if restore or policy:
            options["floor_mb"] = self.engine.config.monitor_disk_min_mb
        if policy and "export_quota_bytes" in policy:
            options.update(export_project=task["project_id"], export_quota=policy["export_quota_bytes"])
        return self.outputs.publish(work["goal"], work["id"], number, task["id"], digest, files,
                                    guard=commit_export, **options)

    def _ticket(self, db, ticket, digest, *, restore=False, recheck=False):
        row = db.execute(
            "SELECT t.*,k.thread_id FROM tasks t JOIN tickets k ON t.id=k.id WHERE t.id=?", (ticket,)
        ).fetchone()
        if not row:
            raise KeyError(ticket)
        if db.execute("SELECT 1 FROM rsi_task_link WHERE task_id=?", (ticket,)).fetchone():
            raise UserError("隔离实验仅可通过 RSI 审核，不可导出、复验或发布到业务项目")
        config = self.engine.config
        allowed = ("blocked",) if recheck else ("ready_for_review", "accepted")
        if (row["repository"] != config.repository or row["status"] not in allowed
                or row["cancel_requested"]):
            raise UserError("只能查看当前仓库待验收或已验收的交付物。")
        mandate = db.execute("SELECT * FROM mandates WHERE ticket_id=? ORDER BY created_at DESC LIMIT 1",
                             (ticket,)).fetchone()
        check = verify_mandate(dict(mandate) if mandate else None, repository=config.repository,
                               executor_mode=config.executor_mode)
        permissions = set(check.permissions).intersection(effective_permission_ceiling(config))
        if not check.valid or "workspace.read" not in permissions:
            raise UserError("当前模式或任务授权不允许读取工作区，请检查执行模式与授权有效期。")
        result = json.loads(row["result"] or "{}")
        if not digest or result.get("snapshot_sha256") != digest:
            raise UserError("快照已变化或不存在，请刷新后重试。")
        compact = assets.VERSION.fullmatch(str(result.get("snapshot_id", "")))
        if restore and not (compact or re.fullmatch(r"snap-v2-[0-9a-f]{64}", str(result.get("snapshot_id", "")))):
            raise UserError("历史恢复需要可核验的完整版本。")
        verified = bool(result.get("rechecks") and result["rechecks"][-1].get("status") == "approved")
        if ((compact or restore or recheck or verified) and
                (not row["project_id"] or not verify_project_binding(db, dict(row))[0])
                or compact and compact[1] != row["project_id"]):
            raise UserError("当前项目授权或绑定已变化。")
        if recheck or verified or ((compact or restore or config.cross_node_enabled)
                                  and str(result.get("snapshot_id", "")).startswith("snap-v2-")):
            owner = db.execute(
                "SELECT a.id FROM assignments a JOIN artifacts s ON s.assignment_id=a.id AND s.ticket_id=a.ticket_id "
                "JOIN artifacts r ON r.assignment_id=a.id AND r.ticket_id=a.ticket_id "
                "WHERE a.ticket_id=? AND a.status=? AND s.kind='workspace-snapshot' AND s.uri=? "
                "AND s.sha256=? AND r.kind='execution-report' AND r.uri=? AND r.sha256=?",
                (ticket, "blocked" if recheck or verified else "succeeded", result.get("snapshot_uri"),
                 digest, result.get("artifact"), result.get("sha256"))).fetchone()
            if (restore or recheck) and owner and not compact and not config.cross_node_enabled:
                # Old local v2 results carried the request only in the manifest.
                result.setdefault("snapshot_request_id", f"{ticket}:{owner['id']}")
            if not owner or result.get("snapshot_request_id") != f"{ticket}:{owner['id']}":
                raise UserError("交付物与任务执行记录不一致。")
        executable = "checks.run" in permissions and config.executor_mode in ("opensandbox", "direct_model")
        return dict(row), result, executable

    def _read(self, ticket, result):
        artifacts = self.engine.router.artifacts
        try:
            manifest = artifacts.manifest(ticket, result["snapshot_id"], result["snapshot_sha256"])
            if self.engine.config.cross_node_enabled and manifest.get("format") == 2:
                store = artifacts.snapshots
                if (manifest["scope"] != "full" or manifest["request_id"] != result.get("snapshot_request_id")
                        or result.get("snapshot_uri") != store.uri(result["snapshot_id"])):
                    raise ValueError
            if result.get("rechecks") and not result.get("delivery_archive"):
                return manifest, artifacts.entries(manifest, test_records=True)
            return manifest, artifacts.entries(manifest)
        except (KeyError, ValueError, OSError, TypeError, AttributeError):
            raise UserError("无法读取交付快照或完整性校验失败。") from None

    def _previous(self, task):
        with self.store.tx(write=False) as db:
            evaluation = db.execute("SELECT plan_json FROM evaluations WHERE trigger_id=? ORDER BY created_at DESC LIMIT 1",
                                    (task["event_id"],)).fetchone()
            plan = json.loads(evaluation["plan_json"] or "{}") if evaluation else {}
            source = plan.get("resume_source") if isinstance(plan, dict) else None
            if not source:
                return None
            auth = plan.get("resume_authorization") if isinstance(plan, dict) else None
            row = db.execute(
                "SELECT t.result, t.project_id, t.binding_version FROM tasks t "
                "JOIN work_tickets a ON a.ticket_id=t.id "
                "JOIN work_tickets b ON b.work_id=a.work_id WHERE b.ticket_id=? AND t.id=? "
                "AND t.repository=? AND t.actor=?", (task["id"], source, task["repository"], task["actor"])
            ).fetchone()
        if not row:
            raise UserError("无法验证上一轮来源。")
        if task.get("project_id"):
            if (str(row["project_id"] or "") != str(task.get("project_id") or "")
                    or int(row["binding_version"] or 0) != int(task.get("binding_version") or 0)):
                raise UserError("无法验证上一轮来源。")
        source_result = json.loads(row["result"] or "{}")
        if isinstance(auth, dict):
            auth_snapshot = str(auth.get("snapshot_id") or "")
            if auth_snapshot and str(source_result.get("snapshot_id") or "") != auth_snapshot:
                raise UserError("无法验证上一轮来源。")
            auth_digest = str(auth.get("snapshot_sha256") or "")
            if auth_digest and str(source_result.get("snapshot_sha256") or "") != auth_digest:
                raise UserError("无法验证上一轮来源。")
        return self._read(source, source_result)[1]

    def _base_file(self, manifest, path, task=None):
        executor = self.engine.router.artifacts.executor()
        git = getattr(executor, "git", "git")
        head = manifest.get("head_sha", "")
        if not re.fullmatch("[a-f0-9]{40,64}", head):
            raise UserError("当前节点没有可核对的 Git 基线。")
        repo_root = getattr(executor, "repo", None)
        if task and task.get("project_id"):
            # A bound ticket must be diffed against its own project repository and
            # fixed baseline, never the process-global executor repo (T18/T22).
            try:
                binding = resolve_task_binding(
                    dict(task), self.store, self.engine.config, git_bin=git, persist=False
                )
            except WorkspaceBindingError as exc:
                raise UserError("无法核对当前项目的 Git 基线。") from exc
            if head != binding.base_commit:
                raise UserError("交付快照基线不属于当前项目轮次。")
            repo_root = binding.repo_root
        if not repo_root:
            raise UserError("当前节点没有可核对的 Git 基线。")
        # Never read arbitrary files from a worker's live filesystem.
        command = [git, "-C", str(Path(repo_root).expanduser().resolve()), "cat-file"]
        obj = head + ":" + path
        size = subprocess.run(command + ["-s", obj], capture_output=True, timeout=5)
        if size.returncode:
            check = subprocess.run(command + ["-e", head + "^{commit}"], capture_output=True, timeout=5)
            if check.returncode:
                raise UserError("当前节点缺少该基线提交。")
            return None
        if int(size.stdout) > 256000:
            raise UserError("基线文件过大。")
        blob = subprocess.run(command + ["blob", obj], capture_output=True, timeout=5, check=True)
        safe = self.engine.router.artifacts.entries({"files": {path: base64.b64encode(blob.stdout)}})
        if path not in safe:
            raise UserError("基线文件不适合在线展示。")
        return safe[path]

    def _accept(self, task, digest):
        ticket, thread = task["id"], task["thread_id"]
        with self.store.tx() as db:
            self.store.lock_thread(db, thread)
            self.store.lock_task(db, ticket)
            current, _, _ = self._ticket(db, ticket, digest)
            if current["status"] == "accepted":
                return {"status": "accepted"}
            latest = db.execute("SELECT ticket_id FROM work_tickets l JOIN tasks t ON t.id=l.ticket_id "
                                "WHERE work_id=(SELECT work_id FROM work_tickets WHERE ticket_id=?) "
                                "ORDER BY t.created_at DESC,t.id DESC LIMIT 1", (ticket,)).fetchone()
            if not latest or latest["ticket_id"] != ticket:
                raise UserError("该目标已有更新的轮次，请验收最新交付。")
            stamp = now()
            db.execute("UPDATE tasks SET status='accepted',updated_at=? WHERE id=?", (stamp, ticket))
            db.execute("UPDATE tickets SET status='accepted',updated_at=? WHERE id=?", (stamp, ticket))
            db.execute("UPDATE threads SET status='accepted',updated_at=? WHERE id=? AND status='awaiting_review' "
                       "AND ?=(SELECT id FROM tickets WHERE thread_id=? ORDER BY created_at DESC,id DESC LIMIT 1)",
                       (stamp, thread, ticket, thread))
            self.store.log(db, ticket, "Dashboard review accepted snapshot " + digest)
        return {"status": "accepted"}

    def handle(self, ticket, data):
        if data.get("action") == "recheck":
            from .recheck import SnapshotRecheck
            return SnapshotRecheck(self, ticket, data["digest"]).start(data["previous"])
        if data.get("action") != "restore":
            return self._handle(ticket, data)
        # A lost acknowledgement after a successful rename must not create
        # another user copy. Re-authenticate on each retry of this request.
        attempt = uuid4().hex
        for delay in (0.15, 0.5, None):
            try:
                return self._handle(ticket, data, restore=attempt)
            except _ExportBusy as exc:
                if delay is None:
                    count_event(self.store, "restore_failures")
                    raise
                reason = exc.__context__
                logging.info("Retrying delivery restore (%s, code=%s)", type(reason).__name__,
                             getattr(reason, "winerror", None) or getattr(reason, "errno", None))
                count_event(self.store, "restore_retries")
                time.sleep(delay)

    def _handle(self, ticket, data, *, restore=""):
        action, digest = data.get("action"), data.get("digest")
        owner = (ticket, digest)
        if action == "stop":
            self.sandbox.stop(data.get("session"), owner)
            return {"ok": True}
        with self.store.tx(write=False) as db:
            task, result, runnable = self._ticket(db, ticket, digest, restore=bool(restore))
        if action in ("run", "tests", "request", "console") and not runnable:
            raise UserError("运行和测试需要 OpenSandbox 模式及 checks.run 授权。")
        if action == "request":
            return self.sandbox.request(data.get("session"), owner, data)
        manifest, files = self._read(ticket, result)
        archive = result.get("delivery_archive")
        if archive or restore:
            binding = manifest.get("owner", {})
            if (binding.get("project_id") != task["project_id"] or binding.get("binding_version") != task["binding_version"]
                    or binding.get("base_commit") != task["base_commit"] or manifest.get("head_sha") != task["base_commit"]
                    or manifest.get("request_id") != result.get("snapshot_request_id")
                    or manifest.get("attempt") != task["attempt"] or manifest.get("scope") != "full"
                    or result["snapshot_uri"] != self.engine.router.artifacts.snapshots.uri(result["snapshot_id"])):
                raise UserError("历史版本不属于当前交付。")
            if archive and action in ("zip", "folder", "export", "restore"):
                package = archive_bytes(files)
                if (archive["sha256"] != hashlib.sha256(package).hexdigest() or archive["bytes"] != len(package)
                        or archive["files"] != len(files)):
                    raise UserError("交付文件清单已变化，拒绝导出。")
        path = data.get("path")
        if action == "accept":
            return self._accept(task, digest)
        if action == "zip":
            return package if archive else archive_bytes(files)
        if action in ("export", "folder", "restore"):
            try:
                folder = self._publish(task, digest, files, restore=restore)
            except assets.StorageLimit:
                count_event(self.store, "delivery_storage_blocked")
                raise
            except OSError as exc:
                error = _ExportBusy if temporary_conflict(exc) else UserError
                if restore:
                    logging.warning("Delivery restore I/O error (%s, code=%s)", type(exc).__name__,
                                    getattr(exc, "winerror", None) or exc.errno)
                raise error("无法导出到 out，请检查磁盘空间、路径长度和目录权限。") from None
            opened = False
            if action == "folder" and os.name == "nt":
                try:
                    os.startfile(str(folder))
                    opened = True
                except OSError:
                    pass
            published = {"path": str(folder), "opened": opened, "files": len(files)}
            if restore:
                published["excluded_files"] = len(manifest["files"]) - len(files)
            return published
        if action == "run":
            if isinstance(path, str) and path.endswith(".html") and path in files:
                files = self.engine.router.artifacts.entries(manifest, web=True)
            return self.sandbox.start(self.engine.router.artifacts.executor(), files, path, owner)
        if action == "console":
            stdin = data.get("stdin", "")
            if (path not in entries(files) or not path.endswith((".py", ".js"))
                    or not isinstance(stdin, str) or len(stdin) > 512):
                raise UserError("请选择 Python 或 JavaScript 入口，输入不超过 512 个字符。")
            if not self.sandbox.slots.acquire(blocking=False):
                raise UserError("请先关闭其他预览。")
            try:
                run = self.engine.router.artifacts.run(files, path, [], stdin)
                return {"exit_code": int(run["exit_code"]),
                        "output": redact_sensitive_text(run["stdout"] + "\n" + run["stderr"])}
            finally:
                self.sandbox.slots.release()
        if action == "tests":
            code, output = self.sandbox.tests(self.engine.router.artifacts.executor(), files)
            record = dict(checked_at=now(), exit_code=code, output=redact_sensitive_text(output, max_chars=16000))
            with self.store.tx() as db:
                self._ticket(db, ticket, digest)
                db.execute("INSERT INTO delivery_checks(ticket_id,digest,checked_at,exit_code,output) VALUES(?,?,?,?,?) "
                           "ON CONFLICT(ticket_id) DO UPDATE SET digest=excluded.digest,checked_at=excluded.checked_at,"
                           "exit_code=excluded.exit_code,output=excluded.output",
                           (ticket, digest, record["checked_at"], code, record["output"]))
            return record
        if action == "file" and path in files:
            return {"text": files[path].decode()}
        if action not in ("list", "diff"):
            raise UserError("不支持的操作或文件不在交付清单中。")
        previous = None
        baseline = "Git 基线"
        try:
            previous = self._previous(task)
            if previous is not None:
                baseline = "上一轮快照"
        except UserError:
            baseline = "上轮快照不可用，改用 Git 基线"
        deleted = {p for p in manifest.get("deleted", []) if safe_relative_posix_path(p)
                   and ":" not in p and not any(x.startswith(".") for x in p.split("/"))}
        names = sorted(set(files) | deleted | (set(previous or {}) - set(manifest["files"])))
        if action == "list":
            with self.store.tx(write=False) as db:
                row = db.execute("SELECT checked_at,exit_code,output FROM delivery_checks WHERE ticket_id=? AND digest=?",
                                 (ticket, digest)).fetchone()
            def describe(name):
                if name not in files:
                    return "已删除" if name in deleted else "已移出快照"
                if previous is None:
                    return "待核对"
                return "继承" if previous.get(name) == files[name] else "已修改" if name in previous else "本轮加入"
            return {"files": [{"name": n, "kind": describe(n), "size": len(files[n]) if n in files else None}
                              for n in names], "excluded": len(manifest["files"]) - len(files), "baseline": baseline,
                    "entries": entries(files), "test_dirs": test_dirs(files), "runnable": runnable,
                    "check": dict(row) if row else None}
        if path not in names:
            raise UserError("文件不在交付清单中。")
        old = previous.get(path) if previous is not None and path in previous else self._base_file(manifest, path, task)
        new = files.get(path)
        if new is None and path not in deleted:
            new = self._base_file(manifest, path, task)
        before = (old or b"").decode().splitlines(keepends=True)
        after = (new or b"").decode().splitlines(keepends=True)
        if len(before) + len(after) > 12000:
            raise UserError("差异过大，请下载后在本地对比。")
        diff = difflib.unified_diff(before, after, "a/" + path if old is not None else "/dev/null",
                                    "b/" + path if new is not None else "/dev/null")
        return {"text": "\n".join(line.rstrip("\n") for line in diff) or "文件内容没有变化。"}
