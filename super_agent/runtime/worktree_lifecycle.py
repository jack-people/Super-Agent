"""Retire registered report-only or fully archived checkouts on their owning node."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import threading
import time

from ..domain.clock import now
from ..domain.errors import UserError
from ..infrastructure import execution_lease
from ..infrastructure.process_lock import StateLock
from .executors import _worktree_git_lock, WorktreeLockTimeout
from .delivery_storage import VERSION, available
from .shared_storage import read_report
from .workspace_snapshot import WorkspaceSnapshotStore
from .workspace_binding import ensure_no_reparse_components, WorkspaceBindingError


class Preserve(Exception):
    """An eligibility check failed. Retain the checkout for inspection."""


def check(ok, reason):
    if not ok:
        raise Preserve(reason)


def fingerprint(tree, *, expected=None):
    """Bound the extra IO, include ignored files and never follow links."""
    digest = hashlib.sha256()
    remaining, entries = 16 * 1024 * 1024, 2048
    files = {} if expected is None else dict(expected)
    parents = {parent for name in files for parent in Path(name).parents}
    folders = [tree]
    while folders:
        folder = folders.pop()
        items = []
        for item in folder.iterdir():
            if folder == tree and item.name == ".git":
                continue
            entries -= 1
            check(entries >= 0, "large_tree")
            items.append(item)
        for path in sorted(items):
            info = path.lstat()
            check(not getattr(info, "st_file_attributes", 0) & 0x400, "reparse")
            digest.update(os.fsencode(path.relative_to(tree)) + b"\0" + str(info.st_mode).encode() + b"\0")
            if stat.S_ISDIR(info.st_mode):
                if expected is not None:
                    check(path.relative_to(tree) in parents, "extra_directory")
                folders.append(path)
            else:
                check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "link_or_special")
                remaining -= info.st_size
                check(remaining >= 0, "large_tree")
                with path.open("rb") as stream:
                    content = stream.read(info.st_size + 1)
                check(len(content) == info.st_size, "changed")
                hashed = hashlib.sha256(content)
                if expected is not None:
                    check(files.pop(path.relative_to(tree).as_posix(), None) == hashed.hexdigest(), "unarchived_file")
                digest.update(hashed.digest())
    check(not files, "missing_file")
    return digest.hexdigest()


def marker(path):
    ensure_no_reparse_components(path)
    check(path.is_file() and path.stat().st_size < 8192, "invalid_metadata")
    return path.read_text(encoding="utf-8").strip()


def registration(repo, tree, branch, *, detached=""):
    """Verify both directions, the common dir, the exact ref and the lock bit."""
    ensure_no_reparse_components(tree)
    parent = ensure_no_reparse_components(repo / ".git" / "worktrees")
    data = marker(tree / ".git")
    check(data.startswith("gitdir: "), "not_linked")
    admin = Path(data[8:])
    check(admin.parent == parent and re.fullmatch(r"repo\d*", admin.name), "foreign_admin")
    check(Path(marker(admin / "gitdir")) == tree / ".git", "foreign_tree")
    check(marker(admin / "commondir") == "../..", "foreign_common_dir")
    head = marker(admin / "HEAD")
    expected = "ref: refs/heads/" + branch if branch else detached
    check(expected and head == expected, "branch_moved")
    check(not os.path.lexists(admin / "locked"), "locked")
    return admin.name


def git(root, *args, data=None):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    proc = subprocess.run(["git", "--no-optional-locks", "-C", str(root), "-c", "core.fsmonitor=false", *args],
                          input=data, capture_output=True, timeout=20, env=env, shell=False)
    check(proc.returncode == 0, "git_rejected")
    return proc.stdout


def release_branches(repo, branches):
    """One Git ref transaction per batch. Every delete has its own expected object."""
    requested = {}
    for branch, base in branches.items():
        check(re.fullmatch(r"sa/[A-Za-z0-9_-]+", branch)
              and re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", base), "invalid_ref")
        requested["refs/heads/" + branch] = base
    owners = git(repo, "for-each-ref", "--format=%(refname)%09%(objectname)%09%(worktreepath)%(symref)",
                 *requested)
    blocked = set()
    commands = []
    for line in owners.splitlines():
        ref, oid, owner = line.split(b"\t", 2)
        ref = ref.decode("ascii")
        check(ref in requested, "unexpected_ref")
        if owner or oid != requested[ref].encode():
            blocked.add(ref.removeprefix("refs/heads/"))
        else:
            commands.append(f"delete {ref} {requested[ref]}\n")
    if commands:
        git(repo, "update-ref", "--no-deref", "--stdin", data="".join(commands).encode("ascii"))
    return blocked


class WorktreeMaintenance:
    """A bounded sweep on the worker host. No directory discovery or global pruning."""

    def __init__(self, store, config, directory, metrics):
        self.store, self.config, self.metrics = store, config, metrics
        self.directory = directory.absolute()
        base = config.managed_workspace_root or self.directory.parent / "managed_workspaces"
        self.managed = Path(base).expanduser().absolute()
        self.node = hashlib.sha256(os.fsencode(f"{socket.gethostname()}\0{self.directory}")).hexdigest()
        self.snapshots = WorkspaceSnapshotStore(
            Path(config.artifact_store_dir or self.directory.parent / "snapshots"),
            storage_id=config.shared_storage_id if config.cross_node_enabled else "")
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="worktree-maintenance", daemon=False)
        self.lock = threading.Lock()
        self.counts = Counter()

    def start(self):
        self.thread.start()

    def close(self):
        self.stop.set()
        self.thread.join()

    def snapshot(self):
        with self.lock:
            return dict(self.counts)

    def count(self, key):
        with self.lock:
            self.counts[key] += 1

    def paths(self, project, assignment):
        check(all(re.fullmatch(r"[a-f0-9]{32}", v) for v in (project, assignment)), "bad_id")
        repo = self.managed / "projects" / project / "base"
        tree = self.directory / assignment[:2] / assignment / "repo"
        check(not tree.is_relative_to(repo) and not repo.is_relative_to(tree), "nested")
        return repo, tree

    def register(self, task, binding, tree, branch):
        # The worker supplies an immutable binding and a UUID allocation. Only
        # internal managed baselines are eligible, never arbitrary registered repos.
        if binding.kind != "managed" or not self.config.worker_worktree_gc:
            return False
        assignment = task["assignment_id"]
        try:
            repo, expected = self.paths(binding.project_id, assignment)
            if tree.absolute() != expected or Path(binding.repo_root) != repo:
                return False
            admin = registration(repo, expected, branch)
            digest = fingerprint(expected)
        except (Preserve, WorkspaceBindingError, OSError, ValueError):
            self.count("untracked")
            return False
        with self.store.tx() as db:
            execution_lease.require(db)
            db.execute(
                "INSERT INTO worker_worktrees(assignment_id,task_id,project_id,binding_version,base_commit,"
                "branch,admin_id,fingerprint,node,state,updated_at) VALUES(?,?,?,?,?,?,?,?,?,'registered',?)",
                (assignment, task["id"], binding.project_id, binding.binding_version, binding.base_commit,
                 branch, admin, digest, self.node, now()))
        self.count("registered")
        return True

    def _run(self):
        # Workers sharing a state directory can claim independently, but only
        # one process may inspect/retire that directory's checkouts at a time.
        owner = None
        while not self.stop.is_set():
            try:
                if owner is None:
                    try:
                        owner = StateLock(self.directory.parent, "worktree-maintenance.lock")
                    except UserError:
                        self.stop.wait(3)
                        continue
                if self.sweep(defer_refs=True):
                    continue
            except Exception as exc:
                self.count("errors")
                logging.getLogger(__name__).warning("Worktree sweep deferred (%s)", type(exc).__name__)
            self.stop.wait(3)
        if owner:
            owner.close()

    def sweep(self, *, defer_refs=False):
        stamp = datetime.now(timezone.utc)
        cutoff = (stamp - timedelta(
            seconds=self.config.worker_worktree_grace_seconds)).isoformat(timespec="milliseconds")
        # Archived removals rehash the whole checkout under the Git lock.
        # Give active projects a bounded head start when disk space permits.
        delay = 0
        if self.config.delivery_storage:
            try:
                if available(self.directory) >= 2 * self.config.monitor_disk_min_mb * 2**20:
                    delay = 90
            except (UserError, OSError):
                pass  # Never defer on an unknown disk reading.
        # A single empty poll can be the gap between two jobs. Avoid starting
        # a long, lock-held archive check during that gap. The original age
        # deadline still wins under continuous load, even after a restart.
        quiet_seconds = min(15, 3 * self.config.worker_worktree_grace_seconds)
        recent = (stamp - timedelta(seconds=quiet_seconds)).isoformat(timespec="milliseconds")
        with self.store.tx(write=False) as db:
            rows = db.execute(
                "SELECT w.* FROM worker_worktrees w JOIN assignments a ON a.id=w.assignment_id "
                "WHERE w.node=? AND w.state IN ('registered','removing') AND a.ended_at<=? "
                "ORDER BY w.updated_at,w.assignment_id LIMIT 8", (self.node, cutoff)).fetchall()
            # Retain recent versions across all nodes, even when another worker
            # owns them. Keep the report-only queue independent.
            rows = list(rows)
            for project, policy in self.config.delivery_storage.items():
                if "retain_seconds" not in policy:
                    continue
                age = max(self.config.worker_worktree_grace_seconds, policy["retain_seconds"])
                due = (stamp - timedelta(seconds=age)).isoformat(timespec="milliseconds")
                overdue = (stamp - timedelta(seconds=age + delay)).isoformat(timespec="milliseconds")
                rows.extend(db.execute(
                    "SELECT w.* FROM worker_worktrees w JOIN assignments a ON a.id=w.assignment_id "
                    "WHERE w.node=? AND w.project_id=? AND w.state='retained' AND a.ended_at<=? "
                    "AND (a.ended_at<=? OR NOT EXISTS (SELECT 1 FROM tasks WHERE project_id=? "
                    "AND (status IN ('queued','running','pausing') OR updated_at>?))) "
                    "AND w.assignment_id NOT IN (SELECT r.assignment_id FROM worker_worktrees r "
                    "JOIN assignments b ON b.id=r.assignment_id WHERE r.project_id=? AND r.state='retained' "
                    "ORDER BY b.ended_at DESC,r.assignment_id DESC LIMIT ?) "
                    "ORDER BY w.updated_at,w.assignment_id LIMIT 4",
                    (self.node, project, due, overdue, project, recent, project,
                     policy.get("keep_latest", 1))).fetchall())
        busy = set()
        deferred = []
        for raw in rows:
            if self.stop.is_set():
                break
            row = dict(raw)
            if row["project_id"] in busy:
                deferred.append(row)
                continue
            try:
                with self.metrics.phase("worktree_gc"):
                    self.retire(row)
            except WorktreeLockTimeout:
                busy.add(row["project_id"])
                deferred.append(row)
            except (Preserve, UserError, OSError, ValueError, subprocess.SubprocessError) as exc:
                self._record(row, "protected", str(exc) if isinstance(exc, Preserve) else "unverified")
        if deferred:
            self._defer(deferred)
        return len(rows) - len(deferred) + self._release_refs(defer_refs, busy)

    def _defer(self, rows):
        # Move the busy group behind other projects without advancing its state.
        # Do not overwrite a newer decision made by another maintenance pass.
        with self.store.tx() as db:
            for row in rows:
                db.execute("UPDATE worker_worktrees SET updated_at=?,reason='repo_busy' "
                           "WHERE node=? AND assignment_id=? AND state=? AND updated_at=?",
                           (now(), self.node, row["assignment_id"], row["state"], row["updated_at"]))
        self.count("busy_batches")

    def _release_refs(self, defer, busy):
        # A branch is no longer on the worktree hot path. Amortize two Git
        # launches across several retirements, including after a restart.
        with self.store.tx(write=False) as db:
            pending = db.execute("SELECT * FROM worker_worktrees WHERE node=? AND state='ref_pending' "
                                 "ORDER BY updated_at,assignment_id LIMIT 16", (self.node,)).fetchall()
        if not pending or (defer and len(pending) < 4 and pending[0]["updated_at"] >
                           (datetime.now(timezone.utc) - timedelta(seconds=8)).isoformat(timespec="milliseconds")):
            return 0
        groups = defaultdict(list)
        for raw in pending:
            row = dict(raw)
            groups[row["project_id"]].append(row)
        deferred = []
        for project, items in groups.items():
            if project in busy:
                deferred.extend(items)
                continue
            try:
                repo, _ = self.paths(project, items[0]["assignment_id"])
                ensure_no_reparse_components(repo / ".git")
                with _worktree_git_lock(repo, timeout=3, maintenance=True):
                    eligible = []
                    with self.store.tx(write=False) as db:
                        for row in items:
                            if not db.execute("SELECT 1 FROM worker_worktrees WHERE assignment_id=? AND node=? "
                                              "AND state='ref_pending'", (row["assignment_id"], self.node)).fetchone():
                                continue
                            _, tree = self.paths(project, row["assignment_id"])
                            try:
                                self._eligible(db, row, repo, tree)
                                check(not os.path.lexists(tree), "path_reappeared")
                                eligible.append(row)
                            except (ValueError, Preserve):
                                pass
                    blocked = (release_branches(repo, {r["branch"]: r["base_commit"] for r in eligible})
                               if eligible else set())
                    done = []
                    for row in items:
                        if row in eligible and row["branch"] not in blocked:
                            done.append(row["assignment_id"])
                        else:
                            self._record(row, "protected", "ref_retained")
                    if done:
                        marks = ",".join("?" for _ in done)
                        with self.store.tx() as db:
                            count = db.execute(
                                "UPDATE worker_worktrees SET state='reclaimed',reason='',updated_at=? WHERE node=? "
                                f"AND state='ref_pending' AND assignment_id IN ({marks})",
                                (now(), self.node, *done)).rowcount
                        with self.lock:
                            self.counts["reclaimed"] += count
            except WorktreeLockTimeout:
                deferred.extend(items)
            except (Preserve, WorkspaceBindingError, OSError, ValueError, subprocess.SubprocessError):
                for row in items:
                    self._record(row, "protected", "ref_unverified")
        if deferred:
            self._defer(deferred)
        return len(pending) - len(deferred)

    def _record(self, row, state, reason=""):
        with self.store.tx() as db:
            n = db.execute("UPDATE worker_worktrees SET state=?,reason=?,updated_at=? "
                           "WHERE assignment_id=? AND node=? AND state=?",
                           (state, reason, now(), row["assignment_id"], self.node, row["state"])).rowcount
        if n:
            self.count(state)

    def _eligible(self, db, row, repo, tree):
        task, assignment = row["task_id"], row["assignment_id"]
        result = db.execute(
            "SELECT t.result,t.workspace,a.attempt_no,p.root_ref,a.worktree_branch,a.session_id "
            "FROM tasks t JOIN assignments a ON t.id=a.ticket_id "
            "JOIN execution_bindings b ON b.assignment_id=a.id AND b.task_id=t.id "
            "JOIN projects p ON p.id=t.project_id AND p.id=b.project_id "
            "WHERE t.id=? AND a.id=? AND t.current_assignment_id IS NULL "
            "AND a.status='succeeded' AND t.status IN ('ready_for_review','inspection_completed','accepted') "
            "AND a.attempt_no=t.attempt AND a.attempt_no=b.attempt AND p.id=? AND p.kind='managed' AND p.status='active' "
            "AND p.binding_version=? AND t.binding_version=p.binding_version AND b.binding_version=p.binding_version "
            "AND b.base_commit=t.base_commit AND t.base_commit=? AND t.repository=? "
            "AND NOT EXISTS (SELECT 1 FROM task_pauses WHERE ticket_id=t.id) "
            "AND NOT EXISTS (SELECT 1 FROM ctx_checkpoints WHERE task_id=t.id) "
            "AND NOT EXISTS (SELECT 1 FROM threads WHERE last_worktree=? OR last_branch=?)",
            (task, assignment, row["project_id"], row["binding_version"], row["base_commit"],
             self.config.repository, str(tree), row["branch"])).fetchone()
        check(result and result["workspace"] == str(tree.parent) and result["root_ref"] == str(repo)
              and not result["worktree_branch"] and not result["session_id"], "pinned_or_stale")
        prefix = f"sa/{task[:12]}-{result['attempt_no']}-"
        check(re.fullmatch(re.escape(prefix) + r"\d{6}", row["branch"]), "invalid_branch")
        meta = json.loads(result["result"] or "null")
        check(isinstance(meta, dict) and not any(meta.get(key) for key in (
            "worktree", "branch", "conversation_id")), "published")
        archived = bool(meta.get("delivery_archive"))
        if archived:
            check(row["state"] != "registered" and "retain_seconds" in self.config.delivery_storage.get(
                row["project_id"], {}), "policy_disabled")
            version = meta.get("snapshot_id")
            check(isinstance(version, str) and VERSION.fullmatch(version) and meta.get("archive_fingerprint")
                  and isinstance(meta.get("delivery_archive"), dict)
                  and isinstance(meta["delivery_archive"].get("sha256"), str)
                  and re.fullmatch("[a-f0-9]{64}", meta["delivery_archive"]["sha256"])
                  and version == f"snap-v2-{row['project_id']}-{meta.get('snapshot_sha256')}"
                  and meta.get("snapshot_uri") == self.snapshots.uri(version)
                  and meta.get("snapshot_request_id") == f"{task}:{assignment}", "archive_binding")
        else:
            check(not meta.get("changed_files") and not meta.get("snapshot_id")
                  and row["state"] != "retained", "published")
        report = str(tree.parent / "report.json")
        artifacts = db.execute("SELECT uri,kind,sha256,ticket_id FROM artifacts WHERE assignment_id=?",
                               (assignment,)).fetchall()
        expected = {("execution-report", meta.get("artifact"), meta.get("sha256"), task)}
        if archived:
            expected.add(("workspace-snapshot", meta["snapshot_uri"], meta["snapshot_sha256"], task))
        if archived and self.snapshots.storage_id:
            report = "report:sha256:" + str(meta.get("sha256"))
        check(len(artifacts) == len(expected) and report == meta.get("artifact") and
              {(a["kind"], a["uri"], a["sha256"], a["ticket_id"]) for a in artifacts} == expected, "artifact")
        for job in db.execute("SELECT task_id,cwd FROM background_jobs WHERE status IN ('running','needs_review')").fetchall():
            check(job["task_id"] != task and not Path(job["cwd"]).is_relative_to(tree.parent), "job")
        return meta

    def _reserve(self, row, repo, tree):
        with self.store.tx() as db:
            self.store.lock_task(db, row["task_id"])
            self.store.lock_event_key(db, "capacity", "background_jobs")
            meta = self._eligible(db, row, repo, tree)
            count = db.execute(
                "UPDATE worker_worktrees SET state='removing',updated_at=? WHERE assignment_id=? "
                "AND node=? AND state=? AND updated_at=?",
                (now(), row["assignment_id"], self.node, row["state"], row["updated_at"])).rowcount
        return meta if count else None

    def retire(self, row):
        repo, tree = self.paths(row["project_id"], row["assignment_id"])
        check(row["node"] == self.node and row["state"] in ("registered", "removing", "retained"), "wrong_owner")
        check(re.fullmatch(r"repo\d*", row["admin_id"]), "invalid_admin")
        ensure_no_reparse_components(repo / ".git")
        ensure_no_reparse_components(tree)
        with self.store.tx(write=False) as db:
            meta = self._eligible(db, row, repo, tree)
        archived = bool(meta.get("delivery_archive"))
        branch, base = row["branch"], row["base_commit"]
        present = os.path.lexists(tree)
        check(present or row["state"] == "removing", "unexplained_absence")
        if present and not archived:
            check(registration(repo, tree, branch) == row["admin_id"], "moved")
            status = git(tree, "status", "--porcelain=v2", "--branch", "--ignored",
                         "--untracked-files=all", "--ignore-submodules=none")
            check(status.splitlines() == [b"# branch.oid " + base.encode(), b"# branch.head " + branch.encode()],
                  "dirty_or_moved")
        with _worktree_git_lock(repo, timeout=3, maintenance=True):
            current = self._reserve(row, repo, tree)
            if not current:
                return
            row["state"] = "removing"
            check(current == meta, "result_changed")
            digest = meta["sha256"]
            with self.metrics.phase("worktree_remove"):
                report = ensure_no_reparse_components(tree.parent / "report.json")
                check(report.is_file() and report.stat().st_size <= 16 * 1024 * 1024
                      and hashlib.sha256(report.read_bytes()).hexdigest() == digest, "report_unverified")
                if archived:
                    manifest = self._verify_archive(row, meta, report)
                check(os.path.lexists(tree) == present, "path_changed")
                if present:
                    check(registration(repo, tree, branch) == row["admin_id"], "moved")
                    if archived:
                        self._remove_archive(repo, tree, row, manifest, meta)
                    else:
                        check(fingerprint(tree) == row["fingerprint"], "changed")
                        self._remove(repo, tree, row)
                else:
                    check(not os.path.lexists(repo / ".git" / "worktrees" / row["admin_id"]), "missing_tree")
            self._record(row, "ref_pending")

    def _verify_archive(self, row, meta, report):
        source = json.loads(report.read_bytes())
        if self.snapshots.storage_id:
            check(source == read_report(self.snapshots.root_dir, self.snapshots.storage_id, meta["artifact"],
                                        meta["sha256"], row["task_id"]), "remote_report")
        check(isinstance(source, dict) and source.get("task_id") == row["task_id"]
              and source.get("branch") == row["branch"] and source.get("worktree") == str(report.parent / "repo")
              and all(source.get(key) == meta[key] for key in ("snapshot_id", "snapshot_uri", "snapshot_sha256")),
              "report_binding")
        data = self.snapshots.manifest(
            meta["snapshot_id"], expected_project_id=row["project_id"], expected_ticket_id=row["task_id"],
            expected_base_commit=row["base_commit"], expected_binding_version=row["binding_version"],
            expected_digest=meta["snapshot_sha256"], expected_request_id=meta["snapshot_request_id"])
        check(data["scope"] == "full" and data["head_sha"] == row["base_commit"]
              and data["attempt"] == source.get("attempt"), "wrong_snapshot")
        return data

    def _remove_archive(self, repo, tree, row, manifest, meta):
        # Ordinary removal rejects delivered edits. Permit them only for an
        # exact archived filesystem with no unarchived index or ignored data.
        admin = repo / ".git" / "worktrees" / row["admin_id"]
        check(not any(os.path.lexists(admin / marker) for marker in (
            "index.lock", "HEAD.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG",
            "rebase-apply", "rebase-merge", "sequencer", "modules")), "git_operation")
        status = git(tree, "status", "--porcelain=v2", "--branch", "-z", "--ignored",
                     "--untracked-files=all", "--ignore-submodules=none").split(b"\0")
        check(status[:2] == [b"# branch.oid " + row["base_commit"].encode(),
                             b"# branch.head " + row["branch"].encode()], "dirty_or_moved")
        check(all(not entry or entry.startswith((b"1 .M ", b"1 .D ", b"? "))
                  for entry in status[2:]), "staged_or_ignored")
        git(tree, "diff", "--cached", "--quiet", "--no-ext-diff", row["base_commit"], "--")
        check(fingerprint(tree, expected=manifest["file_sha256"]) == meta.get("archive_fingerprint"), "changed")
        check(registration(repo, tree, row["branch"]) == row["admin_id"], "moved")
        self._remove(repo, tree, row, archived=True)
        self.count("archived")

    def _remove(self, repo, tree, row, *, archived=False):
        try:
            git(repo, "worktree", "remove", *(["--force"] if archived else []), str(tree))
        except Preserve as exc:
            # Git for Windows can deregister a checkout and remove every
            # file, yet fail to remove the last directory due to a handle.
            # Only finish the same removal under the original repository lock.
            if str(exc) != "git_rejected" or not os.path.lexists(tree):
                raise
        if not os.path.lexists(tree):
            return
        admin = repo / ".git" / "worktrees" / row["admin_id"]
        for delay in (0.15, 0.5, 1.0, None):
            ensure_no_reparse_components(tree)
            check(not os.path.lexists(admin) and tree.is_dir() and not any(tree.iterdir()), "git_rejected")
            try:
                tree.rmdir()  # Never recurse. New files or subdirectories stop removal.
                self.count("empty_root_recovered")
                return
            except OSError as exc:
                if delay is None or getattr(exc, "winerror", None) != 32:
                    raise
                time.sleep(delay)
