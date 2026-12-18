"""Tests for S4 conservative same-ticket sandbox replacement."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import tempfile
import threading
import unittest

import test_direct_model_executor as dm

from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.runtime.context.models import Checkpoint
from super_agent.runtime.context.storage import ContextStore
from super_agent.runtime.executors import create_executor
from super_agent.runtime.sandbox_replacement import (
    FailureKind, ReplacementDecision, SandboxInvalid, SandboxProfile,
    SandboxReplacementBlocked, SandboxReplacementController,
    classify_sandbox_failure, interruption_action, replacement_gate,
)
from super_agent.runtime.sandbox_session import (
    SandboxCleanupRegistry, SandboxSession, SandboxSessionError, SandboxSessionStale,
)
from super_agent.runtime.sandbox_start import SandboxStartController
from super_agent.tools.cli.testing import decode_files, snapshot


class RepoClient(dm.LocalSandboxClient):
    """LocalSandboxClient double that lets tests mutate the backing files."""

    def __init__(self):
        super().__init__()

    def raw_files(self, sandbox_id: str) -> dict[str, bytes]:
        return {rel: base64.b64decode(raw)
                for rel, raw in self.download_changes(sandbox_id)["files"].items()}

    def overwrite(self, sandbox_id: str, rel: str, content: bytes) -> None:
        target = self.base / sandbox_id / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


class RecordingChat(dm.FakeChatClient):
    """FakeChatClient that records each tool result the model receives."""

    def __init__(self, replies):
        super().__init__(replies)
        self.tool_results: list[str] = []
        self.request_count = 0

    def complete(self, messages, tools=None):
        self.request_count += 1
        for message in reversed(messages):
            if isinstance(message, dict) and message.get("role") == "tool":
                self.tool_results.append(str(message.get("content") or ""))
                break
        return super().complete(messages, tools)


def _report_of(result: dict) -> dict:
    meta = result
    raw = result.get("result")
    if isinstance(raw, str):
        try:
            meta = json.loads(raw)
        except ValueError:
            meta = result
    artifact = meta.get("artifact") if isinstance(meta, dict) else None
    if artifact and Path(artifact).exists():
        return json.loads(Path(artifact).read_text(encoding="utf-8"))
    return {}


class SandboxReplacementTests(unittest.TestCase):
    def _config(self, repo: Path, **overrides) -> Config:
        values = dict(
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
            context_management_enabled=True,
        )
        values.update(overrides)
        return Config(**values)

    def _run(self, root: Path, cfg: Config, sandbox, chat, *, task=None):
        executor = create_executor(cfg, client=sandbox)
        executor.chat_client = chat
        payload = {"id": "s4-task", "attempt": 1, "title": "Patch app", "text": "Update app.py"}
        payload.update(task or {})
        return executor.execute(
            payload, root / "attempt", heartbeat=lambda **_: None,
            cancelled=lambda: False, stopping=threading.Event(),
        )

    # -- classifier and gate ---------------------------------------------
    def test_classifier_is_conservative_and_separates_business_failures(self):
        self.assertIs(classify_sandbox_failure(SandboxInvalid("instance gone")),
                      FailureKind.INSTANCE_INVALID)
        self.assertIs(classify_sandbox_failure(TimeoutError("socket timed out")),
                      FailureKind.TRANSIENT)
        self.assertIs(classify_sandbox_failure(ConnectionError("reset")),
                      FailureKind.TRANSIENT)
        self.assertIs(classify_sandbox_failure(PermissionError("denied")),
                      FailureKind.PERMISSION_DENIED)
        self.assertIs(classify_sandbox_failure(RuntimeError("result unknown after send")),
                      FailureKind.RESULT_UNKNOWN)
        self.assertIs(classify_sandbox_failure(AssertionError("expected 2 got 3")),
                      FailureKind.RESULT_UNKNOWN)

    def test_replacement_gate_blocks_every_unverified_precondition(self):
        def cp(**kw):
            base = dict(task_id="t1", revision=2, cursor=0, lease_owner="o", lease_until="",
                        snapshot_sha256="a" * 64, snapshot_ref="ref", last_seq=7)
            base.update(kw)
            return Checkpoint(**base)

        ok = replacement_gate(
            enabled=True, exc=SandboxInvalid("gone"), task={"id": "t1", "revision": 2}, checkpoint=cp(),
            context_enabled=True, unresolved_intents=[], unknown_side_effects=[],
            baseline_ok=True, snapshot_ok=True, budget_ok=True, deadline_ok=True, authorization_ok=True,
            attempts_used=0, max_attempts=1,
        )
        self.assertTrue(ok.allowed)
        cases = {
            "disabled": dict(enabled=False),
            "transient": dict(exc=TimeoutError("socket")),
            "permission": dict(exc=PermissionError("403")),
            "unknown": dict(exc=RuntimeError("lost result")),
            "context_off": dict(context_enabled=False),
            "no_checkpoint": dict(checkpoint=None),
            "no_snapshot": dict(checkpoint=cp(snapshot_sha256="")),
            "no_cursor": dict(checkpoint=cp(last_seq=0)),
            "identity": dict(checkpoint=cp(task_id="other")),
            "revision": dict(task={"id": "t1", "revision": 3}),
            "intent": dict(unresolved_intents=[{"intent_key": "k"}]),
            "side_effect": dict(unknown_side_effects=["write_file"]),
            "baseline": dict(baseline_ok=False),
            "snapshot": dict(snapshot_ok=False),
            "budget": dict(budget_ok=False),
            "deadline": dict(deadline_ok=False),
            "authorization": dict(authorization_ok=False),
            "limit": dict(attempts_used=1),
        }
        for name, override in cases.items():
            kw = dict(
                enabled=True, exc=SandboxInvalid("gone"), task={"id": "t1", "revision": 2},
                checkpoint=cp(), context_enabled=True, unresolved_intents=[], unknown_side_effects=[],
                baseline_ok=True, snapshot_ok=True, budget_ok=True, deadline_ok=True,
                authorization_ok=True, attempts_used=0, max_attempts=1,
            )
            kw.update(override)
            decision = replacement_gate(**kw)
            self.assertFalse(decision.allowed, name)
            self.assertTrue(decision.reason, name)

    def test_interruption_table_forbids_blind_retry_of_unknown_side_effects(self):
        self.assertEqual(interruption_action("before_dispatch", verified_snapshot=False,
                                             unknown_side_effect=False)["action"], "redispatch")
        self.assertEqual(interruption_action("read_only_request", verified_snapshot=True,
                                             unknown_side_effect=False)["action"],
                         "reread_after_version_check")
        self.assertFalse(interruption_action("read_only_request", verified_snapshot=False,
                                             unknown_side_effect=False)["allowed"])
        self.assertEqual(interruption_action("write_confirmed", verified_snapshot=True,
                                             unknown_side_effect=False)["action"],
                         "restore_verified_snapshot")
        self.assertEqual(interruption_action("command", verified_snapshot=True,
                                             unknown_side_effect=True)["action"],
                         "pause_for_human_reconciliation")
        self.assertFalse(interruption_action("command", verified_snapshot=True,
                                             unknown_side_effect=True)["allowed"])
        self.assertFalse(interruption_action("mcp_external", verified_snapshot=False,
                                             unknown_side_effect=False)["allowed"])
        self.assertEqual(interruption_action("step_committed_before_checkpoint", verified_snapshot=True,
                                             unknown_side_effect=False)["action"],
                         "reconcile_cursor_from_committed_step")
        for position in ("cancelled", "authorization_revoked", "budget_exhausted"):
            decision = interruption_action(position, verified_snapshot=True, unknown_side_effect=False)
            self.assertEqual(decision["action"], "stop_without_replacement")
            self.assertFalse(decision["allowed"])

    # -- session regeneration and stale handles --------------------------
    def test_rebind_swaps_generation_verifies_snapshot_and_rejects_stale_handles(self):
        client = RepoClient()
        registry = SandboxCleanupRegistry()
        bundle = {"app.py": b"app.py: v1\n"}
        session = SandboxSession(
            client, image="python:3.12-slim", timeout_seconds=30, upload_bundle=bundle,
            owner="t1:a1:gen-1", generation=1, registry=registry,
        )
        old_handle = session.ensure_ready()
        profile = SandboxProfile(client=client, image="python:3.12-slim", timeout_seconds=30,
                                 upload_bundle=bundle, owner="t1:a1:gen-1", registry=registry)
        controller = SandboxReplacementController(profile)
        allowed = ReplacementDecision(True, "confirmed_invalid_instance", FailureKind.INSTANCE_INVALID)
        expected = snapshot(bundle)
        # A corrupted restored snapshot is rejected and the candidate is reclaimed.
        client.overwrite = client.overwrite  # no-op reference
        blocked = False
        try:
            original_download = client.download_changes

            def corrupted(sandbox_id):
                changes = original_download(sandbox_id)
                changes = dict(changes)
                changes["files"] = dict(changes["files"])
                changes["files"]["app.py"] = base64.b64encode(b"tampered").decode("ascii")
                return changes

            client.download_changes = corrupted
            with self.assertRaises(SandboxReplacementBlocked):
                controller.rebind(session, decision=allowed, expected_snapshot_sha256=expected)
            blocked = True
            client.download_changes = original_download
        finally:
            self.assertTrue(blocked)
        self.assertEqual(controller.attempts, 1)
        self.assertEqual(session.generation, 1)  # unchanged after a rejected replacement
        # The next attempt succeeds: new generation, fresh instance, old handle stale.
        new_handle = controller.rebind(session, decision=allowed, expected_snapshot_sha256=expected)
        self.assertEqual(new_handle.generation, 2)
        self.assertNotEqual(new_handle.sandbox_id, old_handle.sandbox_id)
        self.assertIn("gen-2", session.owner)
        with self.assertRaises(SandboxSessionStale):
            old_handle.ensure_current()
        # the restored sandbox content equals the verified snapshot
        self.assertEqual(snapshot(decode_files(session.export_changes(new_handle))), expected)
        session.close()

    def test_rebind_failure_closes_candidate_and_blocks_execution_stop(self):
        client = RepoClient()
        registry = SandboxCleanupRegistry()
        session = SandboxSession(client, image="img", timeout_seconds=30,
                                 upload_bundle={"a.txt": b"x"}, owner="t1:gen-1", generation=1,
                                 registry=registry)
        session.ensure_ready()
        stopped = {"stop": False}
        profile = SandboxProfile(client=client, image="img", timeout_seconds=30,
                                 upload_bundle={"a.txt": b"x"}, owner="t1:gen-1",
                                 registry=registry, should_upload=lambda: stopped["stop"])
        controller = SandboxReplacementController(profile)
        stopped["stop"] = True
        with self.assertRaises((SandboxReplacementBlocked, SandboxSessionError)) as ctx:
            controller.rebind(session, decision=ReplacementDecision(
                True, "confirmed_invalid_instance", FailureKind.INSTANCE_INVALID),
                expected_snapshot_sha256="x")
        self.assertIn("execution stopped", str(ctx.exception).lower())
        self.assertEqual(client.deleted_sandboxes, ["sb-2"])  # candidate reclaimed
        with self.assertRaises(SandboxReplacementBlocked):
            controller.rebind(session, decision=ReplacementDecision(
                False, "sandbox_replacement_disabled", FailureKind.INSTANCE_INVALID),
                expected_snapshot_sha256="x")
        session.close()

    # -- executor integration -------------------------------------------
    def test_disabled_replacement_keeps_evidence_and_blocks_delivery(self):
        with dm.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            dm._init_git_repo(repo)
            sandbox = RepoClient()
            sandbox.run_command = lambda sid, argv, cwd, timeout: (_ for _ in ()).throw(
                SandboxInvalid("instance gone"))
            cfg = self._config(repo, direct_model_sandbox_replace_enabled=False,
                               context_management_enabled=False)
            chat = RecordingChat([
                dm._reply_tool(("run_command", {"argv": ["python3", "-c", "print(1)"]})),
                dm._reply_text("done"),
            ])
            result = self._run(root, cfg, sandbox, chat)
            report = _report_of(result)
            self.assertIn("sandbox_replace", report)
            self.assertEqual(report["sandbox_replace"]["enabled"], False)
            self.assertEqual(report["sandbox_replace"]["attempts"], 0)
            self.assertEqual(len(sandbox.created_sandboxes), 1)
            self.assertEqual(len(report["sandbox_replace"]["events"]), 1)
            self.assertFalse(report["sandbox_replace"]["events"][0]["allowed"])

    def test_schema_config_defaults_and_validation(self):
        self.assertFalse(Config().direct_model_sandbox_replace_enabled)
        self.assertEqual(Config().direct_model_sandbox_max_replacements, 1)
        with dm.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            dm._init_git_repo(repo)
            with self.assertRaises(UserError):
                self._config(repo, direct_model_sandbox_replace_enabled="yes")
            for bad in (0, 4, True, "1"):
                with self.assertRaises(UserError):
                    self._config(repo, direct_model_sandbox_max_replacements=bad)


if __name__ == "__main__":
    unittest.main()
