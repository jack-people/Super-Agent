"""P1-3: shared-executor concurrency, lease loss isolation and cleanup order.

Every round drives the real Application -> Workers.execute -> DirectModelExecutor ->
SQLite store path with an in-memory fake model and a directory-backed sandbox double.
Gates (Events with timeouts) pin the interleaving; each scenario is repeated 20 times.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_direct_model_executor as dm  # noqa: E402
from p1_test_paths import cleanup_temporary_directory, short_temporary_directory  # noqa: E402

from super_agent.bootstrap.application import Application  # noqa: E402
from super_agent.config import Config  # noqa: E402
from super_agent.runtime.context.config import settings_from_config  # noqa: E402
from super_agent.runtime.context.manager import JITContextManager  # noqa: E402

ROUNDS = int(os.environ.get("SA_P1_CONCURRENCY_ROUNDS", "20"))
GATE_TIMEOUT = 30.0
BASE_CONTENT = "ALPHA = 'alpha-token'\nBETA = 'beta-token'\n"


def revision_from(messages):
    for message in reversed(messages):
        content = str(message.get("content") or "")
        if message.get("role") == "system" and content.startswith("WORKING STATE"):
            try:
                return int(json.loads(content.split("\n", 1)[1])["revision"])
            except Exception:
                pass
    return 1


class GateChatClient:
    """Scripted chat client that can hold a specific call at a gate.

    ``gates`` maps ``(marker, call_index_for_that_marker)`` to ``(entered, release)``.
    Budget reservations are made before the gate and settled after it, matching
    the production client ordering, so a blocked call holds a pending charge.
    """

    model = "fake-worker-model"

    def __init__(self, scripts, gates=None):
        self.scripts = {key: list(value) for key, value in scripts.items()}
        self.gates = dict(gates or {})
        self.counts: dict[str, int] = {}
        self.requests: list[dict] = []
        self._lock = threading.Lock()

    def complete(self, messages, tools=None, *, budget=None):
        text = " ".join(str(m.get("content") or "") for m in messages if m.get("role") == "user")
        key = next((k for k in self.scripts if k in text), None)
        if key is None:
            raise AssertionError("no scripted reply matches prompt")
        reservation = budget.reserve(len(json.dumps(messages).encode("utf-8")), 4096) if budget else None
        with self._lock:
            index = self.counts.get(key, 0)
            self.counts[key] = index + 1
            self.requests.append({"key": key, "index": index})
        gate = self.gates.get((key, index))
        if gate is not None:
            entered, release = gate
            entered.set()
            if not release.wait(GATE_TIMEOUT):
                raise AssertionError(f"gate timeout for {key} call {index}")
        with self._lock:
            script = self.scripts[key]
            if not script:
                raise AssertionError(f"GateChatClient ran out of replies for {key}")
            reply = script.pop(0)
        if callable(reply):
            reply = reply(messages, index)
        if budget and not isinstance(reply, Exception):
            budget.settle(reservation, {
                "prompt_tokens": reply.get("prompt_tokens", 0),
                "completion_tokens": reply.get("completion_tokens", 0),
            })
        if isinstance(reply, Exception):
            raise reply
        return reply


def _write_script(name: str, tag: str):
    lower = name.lower()
    original_sha = hashlib.sha256(BASE_CONTENT.encode("utf-8")).hexdigest()
    return [
        dm._reply_tool(("read_file", {"path": "app.py", "limit": 50})),
        dm._reply_tool((
            "edit_file",
            {
                "path": "app.py",
                "old_text": f"{name} = '{lower}-token'",
                "new_text": f"{name} = '{lower}-done'",
                "expected_sha256": original_sha,
            },
        )),
        dm._reply_text(f"Updated {name}. {tag}"),
    ]


def _readonly_script(name: str, tag: str):
    return [
        dm._reply_tool(("read_file", {"path": "app.py", "limit": 50})),
        lambda m, i: dm._reply_tool(("step_complete", {
            "step": "S1", "revision": revision_from(m), "artifact_refs": [], "pending_checks": [],
        })),
        dm._reply_text(f"Analyzed {name} without changes. {tag}"),
    ]


def _config(repo: Path, *, context_enabled: bool, **overrides) -> Config:
    values = dict(
        repository="example/demo",
        allowed_actors=("local-user",),
        executor_mode="direct_model",
        workspace_root=str(repo),
        evaluator_provider="openai_compatible",
        evaluator_endpoint="http://127.0.0.1:9/v1",
        evaluator_model="deepseek-v4-flash",
        executor_model="deepseek-v4-pro",
        evaluator_api_key_env="SA_TEST_UNUSED_KEY",
        opensandbox_domain="http://127.0.0.1:8080",
        opensandbox_image="python:3.12-slim",
        opensandbox_network_policy="deny_all",
        opensandbox_timeout_seconds=120,
        step_delay=0,
        task_timeout=60,
        mandate_permissions=("workspace.read", "workspace.write", "commands.run"),
        executor_task_tokens=100000,
        context_management_enabled=context_enabled,
        workers=2,
    )
    values.update(overrides)
    return Config(**values)


class P1ConcurrencyBase(unittest.TestCase):
    CONTEXT_ENABLED = False
    EXTRA_CONFIG: dict = {}

    def setUp(self):
        self._tmp = short_temporary_directory("sa-p1-conc-")
        self.addCleanup(cleanup_temporary_directory, self._tmp)
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        dm._init_git_repo(self.repo)
        dm._commit_file(self.repo, "app.py", BASE_CONTENT)
        self.config = _config(self.repo, context_enabled=self.CONTEXT_ENABLED, **self.EXTRA_CONFIG)
        self.sandbox = dm.LocalSandboxClient()
        self.addCleanup(self.sandbox.close)
        self.app = Application(self.root / "state", self.config)
        self.addCleanup(self.app.close)
        old = getattr(self.app.workers.executor, "client", None)
        self.app.workers.executor.client = self.sandbox
        if hasattr(old, "close"):
            old.close()
        self.executor = self.app.workers.executor
        self.counter = 0

    @staticmethod
    def token(name: str, round_no: int) -> str:
        return f"{name}-P1R{round_no}"

    def event(self, name: str, round_no: int, *, readonly: bool = False, project_id: str = ""):
        self.counter += 1
        n = self.counter
        token = self.token(name, round_no)
        if readonly:
            text = (f"Fix app.py bug by first checking {token} status "
                    f"(read-only, do not modify)")
        else:
            text = f"Update {token} in app.py to the new value"
        payload = {
            "source": "manual",
            "external_id": f"p1c-{round_no}-{name}-{n}",
            "repository": "example/demo",
            "actor": "local-user",
            "kind": "issue",
            "text": text,
            "addressed": True,
            "thread_key": f"web:p1c-{round_no}-{name}-{n}",
        }
        if project_id:
            payload["project_id"] = project_id
        return payload

    def create(self, name: str, round_no: int, *, readonly: bool = False, project_id: str = ""):
        created = self.app.engine.receive(self.event(name, round_no, readonly=readonly, project_id=project_id))
        self.assertTrue(created.get("task_id"), created)
        return created["task_id"]

    def task(self, task_id: str):
        return self.app.store.task(task_id)["task"]

    def marker_of(self, task_id: str):
        text = self.task(task_id)["text"]
        return "ALPHA" if "ALPHA" in text else "BETA"

    def subscriptions(self, assignment_id: str):
        with self.app.store.tx(write=False) as db:
            rows = db.execute(
                "SELECT id,thread_id,status,last_event_seq FROM subscriptions WHERE assignment_id=?",
                (assignment_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def outbox_statuses(self, task_id: str):
        with self.app.store.tx(write=False) as db:
            rows = db.execute(
                "SELECT payload FROM outbox WHERE topic='ticket.status_changed' AND aggregate_id=? ORDER BY created_at,id",
                (task_id,),
            ).fetchall()
        return [json.loads(row["payload"])["status"] for row in rows]

    def budget(self, task_id: str):
        from super_agent.runtime.worker_budget import WorkerBudget
        return WorkerBudget(self.app.state_dir / "worker-budget.sqlite", task_id, self.config)

    def alive_sandboxes(self):
        return set(s["id"] for s in self.sandbox.created_sandboxes) - set(self.sandbox.deleted_sandboxes)

    def wait(self, event: threading.Event, label: str, futures=()):
        # Surface a worker that failed or finished early instead of waiting out
        # the full timeout with no diagnostic.
        deadline = time.monotonic() + GATE_TIMEOUT
        while time.monotonic() < deadline:
            if event.wait(0.05):
                return
            for future in futures:
                if future.done():
                    exc = future.exception()
                    if exc is not None:
                        raise AssertionError(
                            f"worker failed before {label}: {type(exc).__name__}: {exc}") from exc
                    raise AssertionError(f"worker finished before {label}: result={future.result()!r}")
        self.fail(f"timed out waiting for {label}")

    def assert_no_thread_leak(self):
        # Workers are driven through execute() in a ThreadPoolExecutor; every pool
        # context above is joined before this check, so no executor thread remains.
        leftovers = [t.name for t in threading.enumerate()
                     if t is not threading.current_thread() and t.name.startswith("agent-worker")]
        self.assertEqual(leftovers, [])


class SharedExecutorIsolationTests(P1ConcurrencyBase):
    CONTEXT_ENABLED = False

    # -- scenario 1: T1 holds mid-execution while T2 runs to completion -----
    def test_t1_blocks_t2_completes_then_t1_finishes_isolated(self):
        """Repeat 20x: T2 finishes entirely while T1 is blocked after reserving budget."""
        for round_no in range(ROUNDS):
            alpha_id = self.create("ALPHA", round_no)
            beta_id = self.create("BETA", round_no)
            claimed = [self.app.engine.claim("w-a1"), self.app.engine.claim("w-a2")]
            self.assertEqual({c["id"] for c in claimed}, {alpha_id, beta_id})
            by_task = {c["id"]: c for c in claimed}
            t1 = next(tid for tid in by_task if self.marker_of(tid) == "ALPHA")
            t2 = next(tid for tid in by_task if tid != t1)
            a1, a2 = by_task[t1], by_task[t2]
            entered, release = threading.Event(), threading.Event()
            alpha_token = self.token("ALPHA", round_no)
            beta_token = self.token("BETA", round_no)
            chat = GateChatClient(
                {
                    alpha_token: _write_script("ALPHA", f"r{round_no}"),
                    beta_token: _write_script("BETA", f"r{round_no}"),
                },
                gates={(alpha_token, 0): (entered, release)},
            )
            self.executor.chat_client = chat
            created_before = len(self.sandbox.created_sandboxes)
            deleted_before = len(self.sandbox.deleted_sandboxes)
            with ThreadPoolExecutor(max_workers=2) as pool:
                try:
                    f1 = pool.submit(self.app.workers.execute, a1)
                    self.wait(entered, f"round {round_no + 1} ALPHA first model call", [f1])
                    # T1 is mid-execution: worktree + sandbox + subscription + pending budget.
                    self.assertEqual(self.task(t1)["status"], "running")
                    self.assertEqual(self.task(t1)["current_assignment_id"], a1["assignment_id"])
                    self.assertTrue(self.app.engine.heartbeat(t1, a1["assignment_id"]))
                    self.assertEqual(self.budget(t1).snapshot()["unconfirmed_requests"], 1)
                    self.assertEqual(self.subscriptions(a1["assignment_id"])[0]["status"], "active")

                    f2 = pool.submit(self.app.workers.execute, a2)
                    f2.result(timeout=GATE_TIMEOUT)
                    # T2 finished while T1 still holds its sandbox, assignment and reservation.
                    self.assertEqual(self.task(t2)["status"], "ready_for_review",
                                     (self.task(t2).get("error"), round_no))
                    self.assertEqual(self.task(t1)["status"], "running")
                    self.assertEqual(self.task(t1)["current_assignment_id"], a1["assignment_id"])
                    self.assertFalse(f1.done())
                    alive = set(s["id"] for s in self.sandbox.created_sandboxes[created_before:]) - set(
                        self.sandbox.deleted_sandboxes[deleted_before:])
                    self.assertEqual(len(alive), 1, "T2 cleanup must not delete T1's sandbox")
                    self.assertTrue(self.app.engine.heartbeat(t1, a1["assignment_id"]))
                    self.assertEqual(self.subscriptions(a1["assignment_id"])[0]["status"], "active")
                    self.assertEqual(self.subscriptions(a2["assignment_id"])[0]["status"], "closed")
                    self.assertEqual(self.outbox_statuses(t2), ["ready_for_review"])
                    self.assertEqual(self.outbox_statuses(t1), [])
                    self.assertEqual(self.budget(t2).snapshot()["task_tokens"], 360)
                    self.assertEqual(self.budget(t2).snapshot()["unconfirmed_requests"], 0)
                    self.assertEqual(self.budget(t1).snapshot()["unconfirmed_requests"], 1)
                finally:
                    release.set()
                f1.result(timeout=GATE_TIMEOUT)

            # T1 now finishes normally with its own result and resources released.
            self.assertEqual(self.task(t1)["status"], "ready_for_review",
                             (self.task(t1).get("error"), round_no))
            self.assertEqual(self.outbox_statuses(t1), ["ready_for_review"])
            self.assertEqual(self.subscriptions(a1["assignment_id"])[0]["status"], "closed")
            report1 = json.loads(self.task(t1)["result"])
            report2 = json.loads(self.task(t2)["result"])
            self.assertNotEqual(report1["worktree"], report2["worktree"])
            worktree1 = (Path(report1["worktree"]) / "app.py").read_text(encoding="utf-8")
            worktree2 = (Path(report2["worktree"]) / "app.py").read_text(encoding="utf-8")
            self.assertIn("ALPHA = 'alpha-done'", worktree1)
            self.assertIn("BETA = 'beta-token'", worktree1)
            self.assertIn("BETA = 'beta-done'", worktree2)
            self.assertIn("ALPHA = 'alpha-token'", worktree2)
            self.assertEqual(self.budget(t1).snapshot()["task_tokens"], 360)
            self.assertEqual(self.budget(t1).snapshot()["unconfirmed_requests"], 0)
            self.assertEqual(
                len(self.sandbox.created_sandboxes[created_before:])
                - len(self.sandbox.deleted_sandboxes[deleted_before:]),
                0,
                "both sandboxes must be released after both tasks finish",
            )
            # Per-task model requests: each marker saw exactly its own three turns.
            for token in (alpha_token, beta_token):
                self.assertEqual(sum(1 for r in chat.requests if r["key"] == token), 3)
            print(f"[P1-3] same-project round {round_no + 1}/{ROUNDS}: "
                  f"t1={t1[:8]} t2={t2[:8]} budgets=360/360 sandboxes_left=0", flush=True)
        self.assert_no_thread_leak()

    # -- scenario 1b: tasks bound to two different registered projects ------
    def test_different_projects_shared_executor_isolation(self):
        """Repeat 20x: two tasks bound to different projects never cross worktrees or resources."""
        from super_agent.application.projects import ProjectService
        repo_a = self.root / "proj-a"
        repo_b = self.root / "proj-b"
        for repo in (repo_a, repo_b):
            dm._init_git_repo(repo)
            dm._commit_file(repo, "app.py", BASE_CONTENT)
        service = ProjectService(self.app.store, self.config, self.root / "state")
        service.register_project(
            project_id="p1-proj-a", repository="example/demo", owner="local-user",
            source="manual", display_name="P1 Project A", root_ref=str(repo_a),
        )
        service.register_project(
            project_id="p1-proj-b", repository="example/demo", owner="local-user",
            source="manual", display_name="P1 Project B", root_ref=str(repo_b),
        )
        for round_no in range(ROUNDS):
            t1 = self.create("ALPHA", round_no, project_id="p1-proj-a")
            t2 = self.create("BETA", round_no, project_id="p1-proj-b")
            self.assertEqual(self.task(t1)["project_id"], "p1-proj-a")
            self.assertEqual(self.task(t2)["project_id"], "p1-proj-b")
            claimed = [self.app.engine.claim("w-a1"), self.app.engine.claim("w-a2")]
            self.assertEqual({c["id"] for c in claimed}, {t1, t2})
            by_task = {c["id"]: c for c in claimed}
            a1, a2 = by_task[t1], by_task[t2]
            entered, release = threading.Event(), threading.Event()
            alpha_token = self.token("ALPHA", round_no)
            beta_token = self.token("BETA", round_no)
            chat = GateChatClient(
                {
                    alpha_token: _write_script("ALPHA", f"proj-r{round_no}"),
                    beta_token: _write_script("BETA", f"proj-r{round_no}"),
                },
                gates={(alpha_token, 0): (entered, release)},
            )
            self.executor.chat_client = chat
            created_before = len(self.sandbox.created_sandboxes)
            deleted_before = len(self.sandbox.deleted_sandboxes)
            with ThreadPoolExecutor(max_workers=2) as pool:
                try:
                    f1 = pool.submit(self.app.workers.execute, a1)
                    self.wait(entered, f"round {round_no + 1} project A first model call", [f1])
                    f2 = pool.submit(self.app.workers.execute, a2)
                    f2.result(timeout=GATE_TIMEOUT)
                    self.assertEqual(self.task(t2)["status"], "ready_for_review",
                                     (self.task(t2).get("error"), round_no))
                    self.assertEqual(self.task(t1)["status"], "running")
                    self.assertTrue(self.app.engine.heartbeat(t1, a1["assignment_id"]))
                    self.assertEqual(self.subscriptions(a1["assignment_id"])[0]["status"], "active")
                    self.assertEqual(self.subscriptions(a2["assignment_id"])[0]["status"], "closed")
                    self.assertEqual(self.outbox_statuses(t2), ["ready_for_review"])
                    self.assertEqual(self.outbox_statuses(t1), [])
                finally:
                    release.set()
                f1.result(timeout=GATE_TIMEOUT)
            self.assertEqual(self.task(t1)["status"], "ready_for_review",
                             (self.task(t1).get("error"), round_no))
            self.assertEqual(self.outbox_statuses(t1), ["ready_for_review"])
            report1 = json.loads(self.task(t1)["result"])
            report2 = json.loads(self.task(t2)["result"])
            self.assertNotEqual(report1["worktree"], report2["worktree"])
            worktree1 = (Path(report1["worktree"]) / "app.py").read_text(encoding="utf-8")
            worktree2 = (Path(report2["worktree"]) / "app.py").read_text(encoding="utf-8")
            self.assertIn("ALPHA = 'alpha-done'", worktree1)
            self.assertNotIn("BETA = 'beta-done'", worktree1)
            self.assertIn("BETA = 'beta-done'", worktree2)
            self.assertNotIn("ALPHA = 'alpha-done'", worktree2)
            self.assertEqual(self.budget(t1).snapshot()["task_tokens"], 360)
            self.assertEqual(self.budget(t2).snapshot()["task_tokens"], 360)
            self.assertEqual(self.budget(t1).snapshot()["unconfirmed_requests"], 0)
            self.assertEqual(self.budget(t2).snapshot()["unconfirmed_requests"], 0)
            self.assertEqual(
                len(self.sandbox.created_sandboxes[created_before:])
                - len(self.sandbox.deleted_sandboxes[deleted_before:]), 0)
            for token in (alpha_token, beta_token):
                self.assertEqual(sum(1 for r in chat.requests if r["key"] == token), 3)
            print(f"[P1-3] different-projects round {round_no + 1}/{ROUNDS}: "
                  f"a={t1[:8]} b={t2[:8]} worktrees=distinct budgets=360/360 sandboxes_left=0",
                  flush=True)
        self.assert_no_thread_leak()

    # -- scenario 2: Windows workspace handle release ------------------------
    def test_windows_workspace_directories_are_releasable(self):
        t = self.create("ALPHA", 900)
        claimed = self.app.engine.claim("w-win")
        self.assertEqual(claimed["id"], t)
        self.executor.chat_client = GateChatClient({self.token("ALPHA", 900): _write_script("ALPHA", "win")})
        self.app.workers.execute(claimed)
        self.assertEqual(self.task(t)["status"], "ready_for_review", self.task(t).get("error"))
        report = json.loads(self.task(t)["result"])
        worktree = Path(report["worktree"])
        workspace_dir = worktree.parent
        self.assertTrue(workspace_dir.exists())
        # Every file created by the run must be closed: rename/delete must work
        # immediately on Windows without WinError 32.
        renamed = workspace_dir.with_name(workspace_dir.name + "-moved")
        try:
            os.rename(workspace_dir, renamed)
        except OSError as exc:
            self.fail(f"workspace directory still held open after task completion: {exc}")
        shutil.rmtree(renamed)
        self.assertFalse(renamed.exists())


class ContextLeaseIsolationTests(P1ConcurrencyBase):
    CONTEXT_ENABLED = True

    def _force_lease_takeover(self, task_id: str):
        with self.app.context_store.tx() as db:
            db.execute(
                "UPDATE ctx_task_states SET lease_until='2000-01-01T00:00:00.000+00:00' WHERE task_id=?",
                (task_id,),
            )
        intruder = JITContextManager(
            self.app.context_store, settings_from_config(self.config),
            task_id=task_id, owner="takeover-worker", lease_seconds=30,
        )
        taken = intruder.claim_execution(assignment="takeover-assignment")
        self.assertTrue(taken["ok"], taken)

    # -- scenario 3: lease loss on one task never touches its peer -----------
    def test_lease_loss_and_peer_completion_isolated(self):
        """Repeat 20x alternating roles: one task loses its context lease, the peer completes."""
        for round_no in range(ROUNDS):
            victim = "ALPHA" if round_no % 2 == 0 else "BETA"
            peer = "BETA" if victim == "ALPHA" else "ALPHA"
            victim_id = self.create(victim, round_no, readonly=False)
            peer_id = self.create(peer, round_no, readonly=True)
            claimed = [self.app.engine.claim("w-1"), self.app.engine.claim("w-2")]
            self.assertEqual({c["id"] for c in claimed}, {victim_id, peer_id})
            by_task = {c["id"]: c for c in claimed}
            a_victim, a_peer = by_task[victim_id], by_task[peer_id]
            v_entered, v_release = threading.Event(), threading.Event()
            p_entered, p_release = threading.Event(), threading.Event()
            victim_token = self.token(victim, round_no)
            peer_token = self.token(peer, round_no)
            chat = GateChatClient(
                {
                    victim_token: _write_script(victim, f"victim-{round_no}"),
                    peer_token: _readonly_script(peer, f"peer-{round_no}"),
                },
                gates={(victim_token, 0): (v_entered, v_release), (peer_token, 0): (p_entered, p_release)},
            )
            self.executor.chat_client = chat
            created_before = len(self.sandbox.created_sandboxes)
            deleted_before = len(self.sandbox.deleted_sandboxes)
            victim_key = (victim_id, a_victim["assignment_id"])
            peer_key = (peer_id, a_peer["assignment_id"])
            with ThreadPoolExecutor(max_workers=2) as pool:
                try:
                    fv = pool.submit(self.app.workers.execute, a_victim)
                    fp = pool.submit(self.app.workers.execute, a_peer)
                    self.wait(v_entered, f"round {round_no + 1} {victim} first call", [fv])
                    self.wait(p_entered, f"round {round_no + 1} {peer} first call", [fp])
                    # Peer heartbeat, lease, manager, subscription and sandbox are healthy.
                    self.assertTrue(self.app.engine.heartbeat(peer_id, a_peer["assignment_id"]))
                    peer_manager = self.executor._jit_managers[peer_key]
                    self.assertTrue(peer_manager.lease_healthy())
                    self.assertEqual(self.subscriptions(a_peer["assignment_id"])[0]["status"], "active")
                    self.assertIn(victim_key, self.executor._jit_managers)
                    # Force the victim's context lease to be taken over (epoch advances).
                    self._force_lease_takeover(victim_id)
                    # Release the victim: its next heartbeat renews nothing and stops it.
                    v_release.set()
                    fv.result(timeout=GATE_TIMEOUT)
                    # Victim stopped on lease loss: no finish, sandbox cleaned, manager popped.
                    self.assertEqual(self.task(victim_id)["status"], "running")
                    self.assertIsNone(self.task(victim_id)["result"])
                    self.assertEqual(self.outbox_statuses(victim_id), [])
                    self.assertNotIn(victim_key, self.executor._jit_managers)
                    self.assertEqual(self.outbox_statuses(peer_id), [])
                    self.assertEqual(self.task(peer_id)["status"], "running")
                    self.assertTrue(self.app.engine.heartbeat(peer_id, a_peer["assignment_id"]))
                    self.assertTrue(peer_manager.lease_healthy())
                    self.assertIn(peer_key, self.executor._jit_managers)
                    self.assertEqual(self.subscriptions(a_peer["assignment_id"])[0]["status"], "active")
                    alive = set(s["id"] for s in self.sandbox.created_sandboxes[created_before:]) - set(
                        self.sandbox.deleted_sandboxes[deleted_before:])
                    self.assertEqual(len(alive), 1, "only the victim sandbox may be cleaned up")
                    self.assertEqual(self.budget(victim_id).snapshot()["task_tokens"], 120)
                    self.assertEqual(self.budget(victim_id).snapshot()["unconfirmed_requests"], 0)
                    p_release.set()
                    fp.result(timeout=GATE_TIMEOUT)
                finally:
                    v_release.set()
                    p_release.set()
            # Peer completes with its own result while the victim stays untouched.
            self.assertEqual(self.task(peer_id)["status"], "ready_for_review",
                             (self.task(peer_id).get("error"), round_no))
            self.assertEqual(self.outbox_statuses(peer_id), ["ready_for_review"])
            self.assertEqual(self.subscriptions(a_peer["assignment_id"])[0]["status"], "closed")
            self.assertEqual(self.task(victim_id)["status"], "running")
            self.assertIsNone(self.task(victim_id)["result"])
            self.assertEqual(self.budget(peer_id).snapshot()["task_tokens"], 360)
            self.assertEqual(self.budget(peer_id).snapshot()["unconfirmed_requests"], 0)
            peer_report = json.loads(self.task(peer_id)["result"])
            report = json.loads(Path(peer_report["artifact"]).read_text(encoding="utf-8"))
            self.assertIn(f"peer-{round_no}", report.get("final_summary", ""))
            self.assertEqual(
                len(self.sandbox.created_sandboxes[created_before:])
                - len(self.sandbox.deleted_sandboxes[deleted_before:]),
                0,
            )
            # Recover the still-running victim and cancel it before the next round.
            self.app.engine.recover()
            self.assertEqual(self.task(victim_id)["status"], "queued")
            self.app.engine.cancel(victim_id)
            self.assertEqual(self.task(victim_id)["status"], "cancelled")
            print(f"[P1-3] lease-loss round {round_no + 1}/{ROUNDS}: victim={victim} "
                  f"peer={peer} peer=ready_for_review victim=cancelled budgets=120/360 sandboxes_left=0",
                  flush=True)
        self.assertEqual(self.executor._jit_managers, {})
        self.assert_no_thread_leak()


class ContextTakeoverCleanupTests(P1ConcurrencyBase):
    CONTEXT_ENABLED = True
    EXTRA_CONFIG = {"context_takeover_enabled": True}

    # -- scenario 4: new assignment registered before old cleanup ------------
    def test_new_assignment_manager_survives_old_assignment_cleanup(self):
        for round_no in range(ROUNDS):
            t = self.create("ALPHA", round_no, readonly=True)
            first = self.app.engine.claim("w-old")
            self.assertEqual(first["id"], t)
            old_assignment = first["assignment_id"]
            old_entered, old_release = threading.Event(), threading.Event()
            new_entered, new_release = threading.Event(), threading.Event()

            class OrderedClient:
                model = "fake-worker-model"

                def __init__(self):
                    self.calls = 0
                    self.lock = threading.Lock()
                    self.old_script = _readonly_script("ALPHA", f"old-{round_no}")
                    self.new_script = _readonly_script("ALPHA", f"new-{round_no}")

                def complete(self, messages, tools=None, *, budget=None):
                    reservation = budget.reserve(len(json.dumps(messages).encode("utf-8")), 4096) if budget else None
                    with self.lock:
                        index = self.calls
                        self.calls += 1
                    if index == 0:
                        old_entered.set()
                        if not old_release.wait(GATE_TIMEOUT):
                            raise AssertionError("old gate timeout")
                        reply = self.old_script.pop(0)
                    elif index <= 3:
                        if index == 3:
                            new_entered.set()
                            if not new_release.wait(GATE_TIMEOUT):
                                raise AssertionError("new gate timeout")
                        reply = self.new_script.pop(0)
                    else:
                        raise AssertionError("stale worker issued an extra model request")
                    if callable(reply):
                        reply = reply(messages, index)
                    if budget:
                        budget.settle(reservation, {
                            "prompt_tokens": reply.get("prompt_tokens", 0),
                            "completion_tokens": reply.get("completion_tokens", 0),
                        })
                    return reply

            chat = OrderedClient()
            self.executor.chat_client = chat
            with ThreadPoolExecutor(max_workers=2) as pool:
                try:
                    old_future = pool.submit(self.app.workers.execute, first)
                    self.wait(old_entered, f"round {round_no + 1} old assignment first call", [old_future])
                    # Simulate lease expiry after a crash, then restart recovery + new claim
                    # while the old assignment is still alive (takeover explicitly enabled).
                    with self.app.context_store.tx() as db:
                        db.execute(
                            "UPDATE ctx_task_states SET lease_until='2000-01-01T00:00:00.000+00:00' WHERE task_id=?",
                            (t,),
                        )
                    self.app.engine.recover()
                    second = self.app.engine.claim("w-new")
                    self.assertIsNotNone(second)
                    self.assertEqual(second["id"], t)
                    self.assertEqual(second["attempt"], 2)
                    self.assertNotEqual(second["assignment_id"], old_assignment)
                    new_future = pool.submit(self.app.workers.execute, second)
                    self.wait(new_entered, f"round {round_no + 1} new assignment final call", [new_future])
                    new_key = (t, second["assignment_id"])
                    old_key = (t, old_assignment)
                    self.assertIn(new_key, self.executor._jit_managers)
                    new_manager = self.executor._jit_managers[new_key]
                    self.assertTrue(new_manager.lease_healthy())
                    deleted_before_old_cleanup = len(self.sandbox.deleted_sandboxes)
                    # Release the old worker: its heartbeat is rejected and cleanup runs.
                    old_release.set()
                    old_future.result(timeout=GATE_TIMEOUT)
                    self.assertNotIn(old_key, self.executor._jit_managers)
                    self.assertIn(new_key, self.executor._jit_managers,
                                  "old cleanup must not remove the new assignment manager")
                    self.assertIs(self.executor._jit_managers[new_key], new_manager)
                    self.assertTrue(new_manager.lease_healthy())
                    self.assertEqual(self.task(t)["status"], "running")
                    self.assertEqual(self.task(t)["current_assignment_id"], second["assignment_id"])
                    self.assertEqual(self.subscriptions(second["assignment_id"])[0]["status"], "active")
                    self.assertEqual(len(self.sandbox.deleted_sandboxes), deleted_before_old_cleanup + 1)
                    self.assertEqual(len(self.alive_sandboxes()), 1,
                                     "new assignment sandbox must survive old cleanup")
                finally:
                    old_release.set()
                    new_release.set()
                new_future.result(timeout=GATE_TIMEOUT)
            # New assignment finishes; a late finish from the old one is rejected.
            self.assertEqual(self.task(t)["status"], "ready_for_review",
                             (self.task(t).get("error"), round_no))
            self.assertEqual(self.outbox_statuses(t), ["ready_for_review"])
            result = json.loads(self.task(t)["result"])
            report = json.loads(Path(result["artifact"]).read_text(encoding="utf-8"))
            self.assertIn(f"new-{round_no}", report.get("final_summary", ""))
            self.assertNotIn(f"old-{round_no}", report.get("final_summary", ""))
            self.assertIsNone(self.app.engine.finish(
                t, "failed", error="late old failure", assignment_id=old_assignment))
            self.assertEqual(self.task(t)["status"], "ready_for_review")
            self.assertEqual(self.outbox_statuses(t), ["ready_for_review"])
            self.assertEqual(self.executor._jit_managers, {})
            print(f"[P1-3] takeover-cleanup round {round_no + 1}/{ROUNDS}: "
                  f"old={old_assignment[:8]} new={second['assignment_id'][:8]} "
                  f"status=ready_for_review managers=0", flush=True)
        self.assert_no_thread_leak()


if __name__ == "__main__":
    unittest.main()
