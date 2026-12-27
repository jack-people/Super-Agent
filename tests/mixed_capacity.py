"""History + mixed business workload for tests.capacity_drill. All mutations stay in the lab."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
import secrets
import shutil
import subprocess
import sys
import time
from uuid import uuid4
from zipfile import ZipFile

from super_agent.infrastructure import service_accounts
from super_agent.application.delivery import DeliveryReview
from super_agent.runtime.delivery_storage import PACK, inventory, packed, vault
from super_agent.runtime.tool_artifacts import ToolArtifacts
from super_agent.runtime.workspace_snapshot import WorkspaceSnapshotStore
from tests import capacity_job as job
from tests.capacity_drill import (COUNTERS, DETAIL, TASKS, Lab, burst, duration, percentiles,
                                  require, summarize, wait)

JOBS = {"read": job.READ, "edit": job.WRITE, "long": job.LONG}
MIX = ("read", "edit", "long", "read", "read", "edit", "read", "edit", "read", "read")


def instrument(meter, stack, executor):
    from super_agent.runtime import worktree_lifecycle as lifecycle
    from super_agent.runtime.output_store import OutputStore
    from super_agent.runtime.tool_artifacts import ToolArtifacts

    meter.watch(stack, executor, "_collect_git_changes", "diff_ms")
    meter.watch(stack, executor, "_maybe_capture_snapshot", "snapshot_ms")
    meter.watch(stack, lifecycle, "fingerprint", "fingerprint_ms")
    meter.watch(stack, lifecycle.WorktreeMaintenance, "register", "register_ms")
    meter.watch(stack, lifecycle.WorktreeMaintenance, "retire", "retire_ms")
    meter.watch(stack, WorkspaceSnapshotStore, "manifest", "manifest_ms")
    meter.watch(stack, OutputStore, "publish", "export_ms")
    meter.watch(stack, ToolArtifacts, "entries", "filter_ms")


def git(directory, *args, stdin=None):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="file",
               GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
    return subprocess.run(["git", "-C", str(directory), "-c", "core.longpaths=true", *args],
                          env=env, input=stdin, capture_output=True, check=True, timeout=90).stdout


def history(source):
    source = source.resolve(strict=True)
    require((source / ".git").is_dir(), "expected a trusted standalone Git checkout")
    commit = git(source, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    revisions = int(git(source, "rev-list", "--count", commit))
    files = git(source, "ls-tree", "-rlz", commit).split(b"\0")[:-1]
    require(revisions >= 2 and len(files) <= 1900 and any(f.endswith(b".py") for f in files),
            "need a Python repository with multiple commits and at most 1900 files")
    size = 0
    for f in files:
        meta, name = f.split(b"\t", 1)
        require(meta.split()[0] in (b"100644", b"100755") and name.lower() != job.TARGET.encode(),
                "unsupported tree entry")
        size += int(meta.split()[3])
    require(size <= 15 * 2**20, "source tree exceeds the bounded fingerprint workload")
    return dict(revisions=revisions, files=len(files), source_bytes=size, commit=commit)


def seed(source, destination, commit):
    # No hard links, alternates, origin, uncommitted files or in-place worktrees in source.
    require(git(destination, "ls-files") == b"" and len(list(destination.iterdir())) == 1,
            "expected a newly provisioned empty project")
    git(destination, "fetch", "--no-tags", "--no-recurse-submodules", source.resolve().as_uri(), commit)
    git(destination, "config", "core.autocrlf", "false")
    git(destination, "checkout", "--detach", commit)
    target = destination / job.TARGET
    with target.open("xb") as f:
        f.write(job.INITIAL)
    git(destination, "add", "-f", "--", job.TARGET)
    git(destination, "-c", "user.name=Capacity", "-c", "user.email=test@example.invalid",
        "commit", "-m", "Seed reporting fixture")
    return git(destination, "rev-parse", "HEAD").decode().strip()


def tree_bytes(root):
    total = 0
    with os.scandir(root) as entries:
        for item in entries:
            if item.is_dir(follow_symlinks=False):
                total += tree_bytes(item.path)
            elif item.is_file(follow_symlinks=False):
                total += item.stat(follow_symlinks=False).st_size
            else:
                raise ValueError("unexpected link or device")
    return total


def breakdown(rows, groups):
    grouped = defaultdict(list)
    for row in rows:
        grouped[groups[row["receipt_id"]]].append(row)
    return {key: dict(n=len(items), queue=duration(items, "queued", "started_at"),
                      execution=duration(items, "started_at", "ended_at"),
                      delivery=duration(items, "created_at", "delivered_at")) for key, items in grouped.items()}


def reject_counts(processes, results):
    counts = Counter()
    for data in processes.values():
        counts.update(data["rejections"])
        require(not any(data[k] for k in COUNTERS[2:]), "database failure")
    require(sum(counts.values()) == sum(s == 429 for s, *_ in results), "unattributed rejection")
    return dict(counts)


class MixedLab(Lab):
    def prepare(self, args):
        source = history(args.history)
        total = int(args.steady_seconds * args.rate) + (100 if args.spikes else 0)
        require(shutil.disk_usage(self.root).free > (total + 10) * (5 * source["source_bytes"] +
                source["files"] * 8192) + 2 * 2**30, "insufficient temporary space")
        self.repos = {self.body["project_id"]: Path(self.cfg.workspace_root)}
        while len(self.repos) < args.projects:
            p = self.app.projects.create_managed_project(
                repository=self.cfg.repository, owner="alice", source="manual", display_name=uuid4().hex)
            self.repos[p["id"]] = Path(p["root_ref"])
        self.bases = {pid: seed(args.history, repo, source["commit"]) for pid, repo in self.repos.items()}
        self.secrets = []
        actors = ["alice"]
        for _ in range(4):
            client = "app" + uuid4().hex
            token = secrets.token_urlsafe(32)
            actors.append("v1:" + client)
            self.secrets.append(token)
            service_accounts.configure(self.app.store, client, token, list(self.repos), service_accounts.SCOPES,
                                       (datetime.now(timezone.utc) + timedelta(days=1)).isoformat())
        self.cfg = replace(self.cfg, consumer_jobs=("monitor",), allowed_actors=actors,
                           executor_mode="local_process", task_timeout=120,
                           executor_command=(sys.executable, "-I", "-B", str(Path(job.__file__).resolve())))
        self.archive = args.archive
        if self.archive:
            self.asset_root = self.root / "archive"
            self.asset_root.mkdir()
            self.cfg = replace(self.cfg, artifact_store_dir=str(self.asset_root), delivery_storage={
                pid: dict(quota_bytes=128 * 2**20, retain_seconds=0, keep_latest=1) for pid in self.repos})
            self.artifacts = ToolArtifacts(self.asset_root, lambda: None)
            self.review = DeliveryReview(SimpleNamespace(store=self.app.store, config=self.cfg,
                                         router=SimpleNamespace(artifacts=self.artifacts)), self.app.outputs)
        self.kinds = {}
        self.projects = {}
        self.emit("history", **source, projects=args.projects, slots=args.slots, archive=self.archive,
                  storage_sampling=self.archive,
                  repo_limit=self.cfg.worker_repo_limit, spikes=args.spikes, seconds=args.steady_seconds,
                  rate=args.rate, project_limit=self.cfg.http_max_per_project,
                  global_limit=self.cfg.http_max_concurrent, base_bytes=sum(map(tree_bytes, self.repos.values())))
        self.add("api")
        self.add("api")
        for _ in range(args.worker_processes):
            self.add("worker")
        self.add("coordinator")
        wait(lambda: all(self.http(i, "/health/ready")[0] == 200 for i in range(2)), timeout=45)

    def request(self, i, kind, client, project, key):
        return self.http(i, key=key, secret=self.secrets[client],
                         body=dict(instruction=JOBS[kind], project_id=list(self.repos)[project]))

    def settle(self, submitted):
        expected = {}
        for receipt, kind, project in submitted:
            require(receipt not in self.kinds, "duplicate receipt")
            self.kinds[receipt] = kind
            self.projects[receipt] = project
            expected[receipt] = "inspection_completed" if kind == "read" else "ready_for_review"
        receipts = list(expected)
        finished, stats = self.drain(receipts, True, sustained=True, expected=expected)
        expected_exports = 0 if self.archive else sum(v != "read" for v in self.kinds.values())
        deadline = time.monotonic() + 120
        while len(self.exports()) != expected_exports:
            if time.monotonic() >= deadline:
                raise AssertionError(f"incomplete exports: {len(self.exports())} of {expected_exports}")
            time.sleep(0.2)
        stats["export_wait_s"] = round(time.perf_counter() - finished, 3)
        rows = self.rows(DETAIL, receipts)
        return finished, dict(stats, kinds=breakdown(rows, self.kinds), projects=breakdown(rows, self.projects))

    def depth(self):
        return self.rows("""
            SELECT (SELECT count(*) FROM message_inbox WHERE status<>'completed') AS routing,
                   count(*) FILTER (WHERE status='queued') AS queued,
                   count(*) FILTER (WHERE status='running') AS running,
                   count(DISTINCT project_id) FILTER (WHERE status='running') AS active_projects,
                   count(*) FILTER (WHERE status IN ('ready_for_review','inspection_completed')) AS ready
            FROM tasks
        """)[0]

    def mixed(self, seconds, rate):
        self.metrics()
        start = time.perf_counter()

        def send(i):
            due = start + i / rate
            time.sleep(max(0, due - time.perf_counter()))
            began = time.perf_counter()
            status, row = self.request(i, MIX[i % len(MIX)], 0, i % len(self.repos), uuid4().hex)
            return status, row, (time.perf_counter() - began) * 1000, (began - due) * 1000

        samples = []
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(send, i) for i in range(int(seconds * rate))]
            for second in range(1, seconds + 1):
                time.sleep(max(0, start + second - time.perf_counter()))
                samples.append(self.depth())
                if second % 30 == 0 or second == seconds:
                    usage = {}
                    if self.archive:
                        inventories = [inventory(vault(self.asset_root, pid), sampling=True) for pid in self.repos]
                        usage = dict(archive_bytes=sum(sum(items.values()) for items in inventories),
                                     manifests=sum(name.endswith(".json") for items in inventories for name in items))
                    self.emit("checkpoint", second=second, depth=samples[-1], worktrees=self.worktree_counts(), **usage,
                              status=dict(Counter(f.result()[0] for f in futures if f.done())))
            results = [f.result() for f in futures]
        summary = summarize(results, 202)
        require(503 not in summary["status"], "unexpected 503 while online")
        accepted = [(v["receipt_id"], MIX[i % len(MIX)], i % len(self.repos))
                    for i, (s, v, *_) in enumerate(results) if s == 202]
        finished, stats = self.settle(accepted)
        metrics = self.metrics()
        reasons = reject_counts(metrics, results)
        require(sum(p.get("worktree_ms", {}).get("n", 0) for p in metrics.values()) == len(accepted),
                "missing checkout samples")
        self.emit("mixed", seconds=seconds, rate=rate, depth=samples, processes=metrics, reasons=reasons,
                  dispatch_lag_ms=percentiles(r[3] for r in results), drain_s=round(finished-start-seconds, 3),
                  delivered_per_s=round(len(accepted)/(finished-start), 3), **summary, **stats)

    def spike(self, clients, projects):
        keys = [uuid4().hex for _ in range(32)]

        def submit(i):
            return self.request(i, "read", (i // 2) % clients, i % projects, keys[i])

        self.metrics()
        start, end, results = burst(len(keys), submit)
        first = summarize(results, 202)
        require(503 not in first["status"], "unexpected 503 during burst")
        reasons = reject_counts(self.metrics(), results)
        require(self.http(0, "/health/read")[0] == 200, "unhealthy read path")
        status, task = self.http(1, TASKS + "/" + self.ids[0], secret=self.secrets[0])
        require(status == 200 and task["status"] in ("ready_for_review", "inspection_completed"),
                "query during drain failed")
        accepted = {i: v["receipt_id"] for i, (s, v, *_) in enumerate(results) if s == 202}
        pending = [(i, v["retry_after"]) for i, (s, v, *_) in enumerate(results) if s == 429]
        attempts = 0
        # Respect server backoff, then pace recovery. Never turn retries into first-pass successes.
        for _ in range(3):
            if not pending:
                break
            time.sleep(max(delay for _, delay in pending))
            previous, pending = pending, []
            for i, _ in previous:
                attempts += 1
                status, value = submit(i)
                require(status in (202, 429), "unexpected retry response")
                if status == 202:
                    accepted[i] = value["receipt_id"]
                else:
                    pending.append((i, value["retry_after"]))
        require(len(accepted) == len(keys), "retry budget exhausted")
        finished, stats = self.settle([(receipt, "read", i % projects) for i, receipt in accepted.items()])
        status, prior = submit(0)
        require(status == 200 and prior["receipt_id"] == accepted[0], "idempotency mismatch")
        self.audit()
        self.emit("spike", clients=clients, projects_used=projects, reasons=reasons, retries=attempts,
                  recovered=len(accepted), burst_s=round(end-start, 3), drain_s=round(finished-end, 3),
                  **first, **stats)

    def exports(self):
        return list(self.root.glob("worker*/out/*/v*/manifest.json"))

    def check_worktrees(self):
        start = time.monotonic()
        edits = sum(k != "read" for k in self.kinds.values())
        keep = len({self.projects[k] for k, kind in self.kinds.items() if kind != "read"}) if self.archive else 0
        def terminal():
            states = self.worktree_counts()
            if self.archive:
                if states.get("protected"):
                    raise AssertionError("unexpected protection: " + str(self.rows(
                        "SELECT reason, count(*) AS n FROM worker_worktrees WHERE state='protected' GROUP BY reason")))
                return states.get("retained", 0) == keep and states.get("reclaimed", 0) == len(self.ids)-keep
            return states.get("protected", 0) + states.get("reclaimed", 0) == len(self.ids)

        wait(terminal, timeout=240)
        tail = time.monotonic() - start
        counts = self.worktree_counts()
        rows = self.rows("""
            SELECT t.id,t.result,t.workspace,t.base_commit,t.binding_version,t.project_id,m.receipt_id,
                   w.state,w.branch,w.admin_id,w.assignment_id,w.reason,f.uri,f.sha256,
                   s.uri AS snapshot,s.sha256 AS digest
            FROM tasks t JOIN message_inbox m ON t.id=m.task_id
            JOIN worker_worktrees w ON w.task_id=t.id
            JOIN artifacts f ON f.assignment_id=w.assignment_id AND f.kind='execution-report'
            LEFT JOIN artifacts s ON s.assignment_id=w.assignment_id AND s.kind='workspace-snapshot'
        """)
        require(len(rows) == len(self.ids) and {r["id"] for r in rows} == set(self.ids), "tree ownership mismatch")
        branches, trees = defaultdict(set), defaultdict(set)
        sizes = Counter()
        exports = {}
        for path in self.exports():
            record = json.loads(path.read_bytes())
            package = path.parent / "delivery.zip"
            require(record["ticket"] not in exports and hashlib.sha256(package.read_bytes()).hexdigest()
                    == record["files"]["delivery.zip"]["sha256"], "duplicate or corrupt export")
            with ZipFile(package) as archive:
                require(archive.read(job.TARGET) == job.CORRECTED and
                        (path.parent / "project" / job.TARGET).read_bytes() == job.CORRECTED,
                        "edited source missing in export")
            exports[record["ticket"]] = record["snapshot_sha256"]
            sizes["exports"] += tree_bytes(path.parent)
        child_cpu = 0
        object_refs = defaultdict(set)
        restore_ms = []
        restored_paths = set()
        restored_bytes = 0
        for row in rows:
            pid = row["project_id"]
            rid = row["receipt_id"]
            kind = self.kinds[rid]
            meta = json.loads(row["result"])
            workspace = Path(row["workspace"])
            report = workspace / "report.json"
            tree = workspace / "repo"
            require(pid == list(self.repos)[self.projects[rid]] and row["base_commit"] == self.bases[pid]
                    and workspace.is_relative_to(self.root) and workspace.name == row["assignment_id"]
                    and str(report) == row["uri"] == meta["artifact"]
                    and hashlib.sha256(report.read_bytes()).hexdigest() == row["sha256"] == meta["sha256"],
                    "wrong project, base or report")
            content = json.loads(report.read_bytes())
            output = json.loads(content["stdout"])
            require(output["kind"] == kind and output["checks"] == 100, "wrong subprocess result")
            child_cpu += output["cpu_s"]
            sizes["reports"] += report.stat().st_size
            if kind == "read":
                require(row["state"] == "reclaimed" and not tree.exists() and not row["snapshot"]
                        and not any(k in obj for obj in (meta, content) for k in ("worktree", "branch")),
                        "inspection pin or missing retirement")
                continue
            snapshot = Path(row["snapshot"])
            store = WorkspaceSnapshotStore(self.asset_root if self.archive else snapshot.parent)
            manifest = store.manifest(
                meta["snapshot_id"], expected_ticket_id=row["id"], expected_project_id=pid,
                expected_base_commit=row["base_commit"], expected_binding_version=row["binding_version"],
                expected_digest=row["digest"], expected_request_id=row["id"] + ":" + row["assignment_id"])
            require(manifest["file_sha256"][job.TARGET] == hashlib.sha256(job.CORRECTED).hexdigest(),
                    "wrong snapshot content")
            sizes["snapshots"] += snapshot.stat().st_size
            require(meta["snapshot_uri"] == row["snapshot"] == store.uri(meta["snapshot_id"]), "archive path")
            if self.archive:
                require(not meta.get("worktree") and not meta.get("branch") and meta.get("archive_fingerprint"),
                        "published live path or incomplete checkout")
                object_refs[pid].update(manifest["file_sha256"].values())
                object_refs[pid].add(snapshot.name)
                began = time.monotonic()
                copy = self.review.handle(row["id"], dict(action="restore", digest=row["digest"]))
                restore_ms.append((time.monotonic()-began)*1000)
                path = Path(copy["path"])
                require(path.is_relative_to(self.root) and path.resolve() not in restored_paths,
                        "reused restoration destination")
                restored_paths.add(path.resolve())
                record = json.loads((path / "manifest.json").read_bytes())
                require(record["ticket"] == row["id"] and record["snapshot_sha256"] == row["digest"],
                        "restored the wrong version")
                restored_bytes += tree_bytes(path)
                require((path / "project" / job.TARGET).read_bytes() == job.CORRECTED
                        and hashlib.sha256((path / "delivery.zip").read_bytes()).hexdigest() ==
                        meta["delivery_archive"]["sha256"], "invalid restored delivery")
                if row["state"] == "reclaimed":
                    require(not tree.exists(), "checkout not removed")
                    continue
                require(row["state"] == "retained", "missing retention")
            else:
                require(row["state"] == "protected" and exports.pop(row["id"]) == row["digest"]
                        and meta["worktree"] == str(tree) and meta["branch"] == row["branch"], "lost published change")
            require((tree / job.TARGET).read_bytes() == job.CORRECTED, "checkout has wrong contents")
            trees[pid].add(tree.resolve())
            branches[pid].add(row["branch"])
            sizes["checkouts"] += tree_bytes(tree)
            sizes["admin"] += tree_bytes(self.repos[pid] / ".git" / "worktrees" / row["admin_id"])

        for pid, repo in self.repos.items():
            if self.archive:
                folder = vault(self.asset_root, pid)
                objects = inventory(folder)
                seed_files = packed(folder)
                require((objects.keys() - {PACK}) | seed_files.keys() == object_refs[pid] and
                        not objects.keys() & seed_files.keys() and
                        sum(objects.values()) <= self.cfg.delivery_storage[pid]["quota_bytes"]
                        and len(trees[pid]) == int(bool(objects)), "object inventory or project retention mismatch")
                sizes["unique_files"] += sum(size for key, size in objects.items() if not key.endswith(".json"))
            entries = git(repo, "worktree", "list", "--porcelain", "-z").split(b"\0")
            linked = {Path(os.fsdecode(s[9:])).resolve() for s in entries if s.startswith(b"worktree ")}
            refs = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/sa/").decode().splitlines()
            require(linked == (trees[pid] | {repo.resolve()}) and set(refs) == branches[pid]
                    and git(repo, "rev-parse", "HEAD").decode().strip() == self.bases[pid]
                    and not git(repo, "status", "--porcelain"), "unexpected worktree, ref or source modification")
        n = sum(map(len, trees.values()))
        require(not exports and n == (keep if self.archive else edits)
                and self.rows("SELECT count(*) AS n FROM artifacts")[0]["n"] == len(rows) + edits,
                "retention or artifact count drift")
        if self.archive:
            require(len(restore_ms) == edits and not self.exports(), "incomplete history recovery")
            self.emit("recovery", restored=edits, projects_with_edits=keep, restore_ms=percentiles(restore_ms),
                      retries=self.app.traffic.events["restore_retries"],
                      copy_bytes=restored_bytes)
            self.audit()
        workers = self.metrics()
        deferred = sum(p.get("worktree_counts", {}).get("busy_batches", 0) for p in workers.values())
        empty_roots = sum(p.get("worktree_counts", {}).get("empty_root_recovered", 0) for p in workers.values())
        retries = sum(p["exports"]["export_retries"] for p in workers.values())
        require(not any(p["exports"]["export_failures"] for p in workers.values()), "export failure")
        self.emit("retention", counts=counts, logical_bytes=dict(sizes), child_cpu_s=round(child_cpu, 3),
                  deferred_batches=deferred, export_retries=retries, empty_roots_recovered=empty_roots,
                  per_retained_bytes=round((sizes["checkouts"]+sizes["admin"])/n) if n else 0,
                  linked=n, branches=n, tail_s=round(tail, 3), verify_s=round(time.monotonic()-start-tail, 3))

    def exercise(self, args):
        self.prepare(args)
        self.mixed(args.steady_seconds, args.rate)
        self.measure_reads()
        if args.spikes:
            for clients, projects in dict.fromkeys([(1, 1), (4, 1), (4, args.projects)]):
                self.spike(clients, projects)
        self.emit("passed", tasks=len(self.ids))

    def measure_reads(self):
        for same in (True, False):
            def query(i):
                task = self.ids[0 if same else i % len(self.ids)]
                return self.http(i, TASKS + "/" + task, secret=self.secrets[0])
            self.metrics()
            _, _, results = burst(32, query)
            summary = summarize(results, 200)
            require(503 not in summary["status"] and all(v["status"] in ("inspection_completed", "ready_for_review")
                    for s, v, *_ in results if s == 200), "incorrect task read")
            metrics = self.metrics()
            self.emit("reads", same=same, reasons=reject_counts(metrics, results), processes=metrics, **summary)
