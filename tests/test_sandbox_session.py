"""Tests for the task-round SandboxSession lifecycle (S1)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading
import unittest

from super_agent.runtime.sandbox_session import (
    SandboxAborted,
    SandboxCleanupRegistry,
    SandboxHandle,
    SandboxSession,
    SandboxSessionClosed,
    SandboxSessionError,
    SandboxSessionStale,
    SandboxState,
)


class FakeSandboxClient:
    """Deterministic OpenSandbox client double with controllable failure points."""

    def __init__(self):
        self.lock = threading.Lock()
        self.create_calls: list[dict] = []
        self.upload_calls: list[tuple[str, dict]] = []
        self.download_calls: list[str] = []
        self.delete_calls: list[str] = []
        self.changes: dict = {"files": {}, "deleted": []}
        self.create_error: BaseException | None = None
        self.upload_error: BaseException | None = None
        self.delete_error: BaseException | None = None
        self.create_gate: threading.Event | None = None
        self.create_started = threading.Event()
        self.upload_gate: threading.Event | None = None
        self.upload_started = threading.Event()
        self.download_hook = None
        self._counter = 0

    def create_sandbox(self, *, image, timeout_seconds, env, network_policy):
        with self.lock:
            self.create_calls.append({
                "image": image, "timeout_seconds": timeout_seconds,
                "env": dict(env), "network_policy": network_policy,
            })
        self.create_started.set()
        if self.create_gate is not None:
            self.create_gate.wait(5)
        if self.create_error is not None:
            raise self.create_error
        with self.lock:
            self._counter += 1
            return f"sb-{self._counter}"

    def upload_files(self, sandbox_id, files):
        with self.lock:
            self.upload_calls.append((sandbox_id, dict(files)))
        self.upload_started.set()
        if self.upload_gate is not None:
            self.upload_gate.wait(5)
        if self.upload_error is not None:
            raise self.upload_error

    def download_changes(self, sandbox_id):
        with self.lock:
            self.download_calls.append(sandbox_id)
        if self.download_hook is not None:
            self.download_hook(sandbox_id)
        return json.loads(json.dumps(self.changes))

    def delete_sandbox(self, sandbox_id):
        with self.lock:
            self.delete_calls.append(sandbox_id)
        if self.delete_error is not None:
            raise self.delete_error


def _session(client, registry, owner="task-1:asg-1:gen-1", **overrides):
    options = dict(
        image="python:3.12-slim", timeout_seconds=120, env={"LANG": "C"},
        network_policy="deny_all", upload_bundle={"app.py": b"v1", "README.md": b"# demo"},
        owner=owner, generation=1, registry=registry,
    )
    options.update(overrides)
    return SandboxSession(client, **options)


class SandboxSessionTests(unittest.TestCase):
    def test_prepare_starts_once_and_all_waiters_observe_same_result(self):
        client = FakeSandboxClient()
        client.create_gate = threading.Event()
        registry = SandboxCleanupRegistry()
        session = _session(client, registry, env={"A": "1"}, timeout_seconds=60)
        results: list[str] = []
        errors: list[BaseException] = []

        def worker():
            try:
                results.append(session.ensure_ready().sandbox_id)
            except BaseException as exc:  # noqa: BLE001 - collected for assertions
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        self.assertTrue(client.create_started.wait(2))
        self.assertEqual(session.state, SandboxState.PREPARING)
        client.create_gate.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(results, ["sb-1"] * 4)
        self.assertEqual(len(client.create_calls), 1)
        self.assertEqual(client.create_calls[0], {
            "image": "python:3.12-slim", "timeout_seconds": 60,
            "env": {"A": "1"}, "network_policy": "deny_all",
        })
        self.assertEqual(len(client.upload_calls), 1)
        self.assertEqual(client.upload_calls[0][0], "sb-1")
        self.assertEqual(session.state, SandboxState.READY)
        self.assertEqual(registry.owner_of("sb-1"), "task-1:asg-1:gen-1")
        handle = session.ensure_ready()
        self.assertEqual((handle.sandbox_id, handle.generation), ("sb-1", 1))
        session.close()
        session.close()
        self.assertEqual(session.state, SandboxState.CLOSED)
        self.assertEqual(client.delete_calls, ["sb-1"])
        self.assertEqual(registry.pending(), [])
        self.assertIsNone(registry.owner_of("sb-1"))

    def test_upload_failure_marks_failed_and_close_reclaims_created_instance(self):
        client = FakeSandboxClient()
        client.upload_error = RuntimeError("upload boom")
        registry = SandboxCleanupRegistry()
        session = _session(client, registry, owner="owner-upload")
        with self.assertRaises(RuntimeError) as caught:
            session.prepare()
        self.assertIs(caught.exception, client.upload_error)
        self.assertEqual(session.state, SandboxState.FAILED)
        self.assertEqual(registry.owner_of("sb-1"), "owner-upload")
        # Failed preparation is sticky: no second create/upload.
        with self.assertRaises(RuntimeError):
            session.ensure_ready()
        self.assertEqual(len(client.create_calls), 1)
        self.assertEqual(len(client.upload_calls), 1)
        session.close()
        self.assertEqual(session.state, SandboxState.CLOSED)
        self.assertEqual(client.delete_calls, ["sb-1"])
        self.assertEqual(registry.pending(), [])
        session.close()
        self.assertEqual(client.delete_calls, ["sb-1"])

    def test_upload_failure_is_shared_with_concurrent_waiters(self):
        client = FakeSandboxClient()
        client.upload_gate = threading.Event()
        client.upload_error = RuntimeError("upload boom")
        registry = SandboxCleanupRegistry()
        session = _session(client, registry, owner="owner-shared")
        errors: list[BaseException] = []

        def waiter():
            try:
                session.prepare()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        first = threading.Thread(target=waiter)
        first.start()
        self.assertTrue(client.upload_started.wait(2))
        second = threading.Thread(target=waiter)
        second.start()
        self.assertEqual(session.state, SandboxState.PREPARING)
        client.upload_gate.set()
        first.join(5)
        second.join(5)
        self.assertEqual(len(errors), 2)
        self.assertTrue(all(exc is client.upload_error for exc in errors))
        self.assertEqual(len(client.create_calls), 1)
        self.assertEqual(len(client.upload_calls), 1)
        session.close()
        self.assertEqual(client.delete_calls, ["sb-1"])

    def test_abort_before_upload_skips_upload_and_cleans_up(self):
        client = FakeSandboxClient()
        registry = SandboxCleanupRegistry()
        session = _session(client, registry, owner="owner-abort", should_upload=lambda: True)
        with self.assertRaises(SandboxAborted):
            session.prepare()
        self.assertTrue(session.aborted)
        self.assertEqual(session.state, SandboxState.FAILED)
        self.assertEqual(len(client.create_calls), 1)
        self.assertEqual(client.upload_calls, [])
        session.close()
        self.assertEqual(session.state, SandboxState.CLOSED)
        self.assertEqual(client.delete_calls, ["sb-1"])
        self.assertEqual(registry.pending(), [])

    def test_close_during_creation_deletes_late_result_without_upload(self):
        client = FakeSandboxClient()
        client.create_gate = threading.Event()
        registry = SandboxCleanupRegistry()
        session = _session(client, registry, owner="owner-race-create")
        errors: list[BaseException] = []

        def prepare():
            try:
                session.prepare()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=prepare)
        thread.start()
        self.assertTrue(client.create_started.wait(2))
        session.close()
        self.assertEqual(session.state, SandboxState.CLOSING)
        self.assertEqual(client.delete_calls, [])
        client.create_gate.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(session.state, SandboxState.CLOSED)
        self.assertEqual(client.delete_calls, ["sb-1"])
        self.assertEqual(client.upload_calls, [])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], SandboxSessionClosed)
        session.close()
        self.assertEqual(client.delete_calls, ["sb-1"])
        self.assertEqual(registry.pending(), [])
        self.assertIsNone(registry.owner_of("sb-1"))

    def test_close_during_upload_deletes_after_late_completion(self):
        client = FakeSandboxClient()
        client.upload_gate = threading.Event()
        registry = SandboxCleanupRegistry()
        session = _session(client, registry, owner="owner-race-upload")
        errors: list[BaseException] = []

        def prepare():
            try:
                session.prepare()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=prepare)
        thread.start()
        self.assertTrue(client.upload_started.wait(2))
        session.close()
        self.assertEqual(session.state, SandboxState.CLOSING)
        self.assertEqual(client.delete_calls, [])
        client.upload_gate.set()
        thread.join(5)
        self.assertEqual(session.state, SandboxState.CLOSED)
        self.assertEqual(client.delete_calls, ["sb-1"])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], SandboxSessionClosed)
        self.assertEqual(registry.pending(), [])

    def test_delete_failure_records_retryable_cleanup_and_verifies_owner(self):
        client = FakeSandboxClient()
        client.delete_error = RuntimeError("delete boom")
        registry = SandboxCleanupRegistry()
        session = _session(client, registry, owner="owner-delete")
        session.prepare()
        session.close()
        self.assertEqual(session.state, SandboxState.CLOSED)
        pending = registry.pending()
        self.assertEqual(len(pending), 1)
        record = pending[0]
        self.assertEqual((record.sandbox_id, record.owner, record.reason),
                         ("sb-1", "owner-delete", "close_delete_failed"))
        self.assertIn("delete boom", record.error)
        self.assertEqual(registry.owner_of("sb-1"), "owner-delete")
        # Another owner cannot reclaim an instance it does not own.
        self.assertFalse(registry.retry(client, "sb-1", owner="intruder"))
        self.assertEqual(client.delete_calls, ["sb-1"])
        self.assertEqual(len(registry.pending()), 1)
        client.delete_error = None
        self.assertTrue(session.retry_cleanup())
        self.assertEqual(client.delete_calls, ["sb-1", "sb-1"])
        self.assertEqual(registry.pending(), [])
        self.assertIsNone(registry.owner_of("sb-1"))
        self.assertFalse(session.retry_cleanup())
        self.assertEqual(client.delete_calls, ["sb-1", "sb-1"])

    def test_create_failure_without_id_alerts_and_never_retries_creation(self):
        client = FakeSandboxClient()
        client.create_error = TimeoutError("create timed out")
        registry = SandboxCleanupRegistry()
        session = _session(client, registry, owner="owner-timeout", timeout_seconds=None)
        with self.assertRaises(TimeoutError):
            session.prepare()
        self.assertEqual(session.state, SandboxState.FAILED)
        self.assertEqual(len(client.create_calls), 1)
        with self.assertRaises(TimeoutError):
            session.ensure_ready()
        self.assertEqual(len(client.create_calls), 1)
        alerts = registry.alerts()
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["owner"], "owner-timeout")
        self.assertEqual(alerts[0]["reason"], "create_failed")
        self.assertFalse(alerts[0]["bounded_expiry"])
        self.assertIsNone(alerts[0]["timeout_seconds"])
        self.assertEqual(client.delete_calls, [])
        session.close()
        self.assertEqual(session.state, SandboxState.CLOSED)
        self.assertEqual(client.delete_calls, [])

        bounded_client = FakeSandboxClient()
        bounded_client.create_error = TimeoutError("slow create")
        bounded_registry = SandboxCleanupRegistry()
        bounded = _session(bounded_client, bounded_registry, owner="owner-bounded", timeout_seconds=120)
        with self.assertRaises(TimeoutError):
            bounded.prepare()
        alert = bounded_registry.alerts()[0]
        self.assertTrue(alert["bounded_expiry"])
        self.assertEqual(alert["timeout_seconds"], 120)

    def test_conflicting_ownership_does_not_delete_other_sessions_instance(self):
        client = FakeSandboxClient()
        registry = SandboxCleanupRegistry()
        registry.register("sb-1", "other-owner")
        session = _session(client, registry, owner="owner-conflict")
        with self.assertRaises(SandboxSessionError):
            session.prepare()
        self.assertEqual(session.state, SandboxState.FAILED)
        self.assertEqual(client.delete_calls, [])
        self.assertEqual(client.upload_calls, [])
        self.assertEqual(registry.owner_of("sb-1"), "other-owner")
        pending = registry.pending()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].reason, "ownership_conflict")
        self.assertEqual(registry.alerts()[0]["reason"], "ownership_conflict")
        session.close()
        self.assertEqual(session.state, SandboxState.CLOSED)
        self.assertEqual(client.delete_calls, [])

    def test_export_changes_enforces_ready_generation_and_discards_late_results(self):
        client = FakeSandboxClient()
        registry = SandboxCleanupRegistry()
        session = _session(client, registry, owner="owner-export")
        with self.assertRaises(SandboxSessionError):
            session.export_changes()
        session.prepare()
        handle = session.ensure_ready()
        client.changes = {"files": {"app.py": "djE="}, "deleted": []}
        self.assertEqual(handle.export_changes(), client.changes)
        self.assertEqual(client.download_calls, ["sb-1"])
        stale = SandboxHandle(session, handle.generation + 1, handle.sandbox_id)
        with self.assertRaises(SandboxSessionStale):
            stale.ensure_current()
        with self.assertRaises(SandboxSessionStale):
            stale.export_changes()

        def bump_generation(_sandbox_id):
            session._generation += 1

        client.download_hook = bump_generation
        with self.assertRaises(SandboxSessionStale):
            handle.export_changes()
        client.download_hook = None
        with self.assertRaises(SandboxSessionStale):
            handle.ensure_current()
        session.close()
        with self.assertRaises(SandboxSessionClosed):
            handle.ensure_current()
        with self.assertRaises(SandboxSessionClosed):
            session.export_changes(handle)
        with self.assertRaises(SandboxSessionClosed):
            session.prepare()

    def test_three_concurrent_sessions_keep_separate_handles_and_cleanup(self):
        client = FakeSandboxClient()
        registry = SandboxCleanupRegistry()
        sessions = [
            _session(client, registry, owner=f"task-{index}:gen-{index + 1}", generation=index + 1)
            for index in range(3)
        ]
        with ThreadPoolExecutor(max_workers=3) as pool:
            handles = list(pool.map(lambda item: item.ensure_ready(), sessions))
        ids = [handle.sandbox_id for handle in handles]
        self.assertEqual(sorted(ids), ["sb-1", "sb-2", "sb-3"])
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual([handle.generation for handle in handles], [1, 2, 3])
        self.assertEqual(len(client.create_calls), 3)
        self.assertEqual(len(client.upload_calls), 3)
        for index, handle in enumerate(handles):
            self.assertEqual(registry.owner_of(handle.sandbox_id), f"task-{index}:gen-{index + 1}")
        sessions[1].close()
        self.assertEqual(client.delete_calls, [handles[1].sandbox_id])
        self.assertIsNone(registry.owner_of(handles[1].sandbox_id))
        self.assertEqual(handles[0].export_changes(), client.changes)
        self.assertEqual(handles[2].export_changes(), client.changes)
        with self.assertRaises(SandboxSessionClosed):
            handles[1].export_changes()
        sessions[0].close()
        sessions[2].close()
        self.assertEqual(sorted(client.delete_calls), ["sb-1", "sb-2", "sb-3"])
        self.assertEqual(registry.pending(), [])
        self.assertEqual(registry.alerts(), [])

    def test_session_does_not_touch_existing_sandbox_outside_round(self):
        # A session that never prepared closes without deleting anything.
        client = FakeSandboxClient()
        registry = SandboxCleanupRegistry()
        session = _session(client, registry, owner="owner-new")
        self.assertEqual(session.state, SandboxState.NEW)
        session.close()
        self.assertEqual(session.state, SandboxState.CLOSED)
        self.assertEqual(client.delete_calls, [])
        self.assertEqual(client.create_calls, [])
        with self.assertRaises(SandboxSessionClosed):
            session.ensure_ready()


if __name__ == "__main__":
    unittest.main()
