"""V0.4 upgrade tests:
- Phase 1: AgyCliExecutor `--resume`, automatic fallback on resume failure, `--mode plan`,
  and live bidirectional `--input-format stream-json --output-format stream-json` injection.
- Phase 2: Schema V4 (`memory_entries` + `threads.summary`), MemoryService + `PROJECT_MEMORY.md`,
  FTS5/keyword cross-Thread recall into Router & Worker prompts, rolling Thread summaries, and `/api/memory`.
- Phase 3: OpenSandboxExecutor end-to-end with an injected OpenSandboxClient fake (official SDK
  contract), strict env filtering, path-traversal rejection, sandbox teardown, and Mandate enforcement.
"""
from __future__ import annotations

import base64
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from typing import Any
import unittest

from super_agent.adapters.models import CallableModelGateway
from super_agent.core import Application, Config
from super_agent.runtime.executors import create_executor, parse_agy_stream_json_output
from super_agent.server import make_server
from tests.p1_test_paths import git_temporary_directory


def _init_git_repo(repo_dir: Path) -> None:
    git = shutil.which("git")
    assert git, "git is required"
    subprocess.run([git, "init", str(repo_dir)], check=True, capture_output=True, text=True)
    subprocess.run([git, "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run([git, "-C", str(repo_dir), "config", "user.name", "Test User"], check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    (repo_dir / "app.py").write_text("def run():\n    return 'v1'\n", encoding="utf-8")
    subprocess.run([git, "-C", str(repo_dir), "add", "."], check=True, capture_output=True)
    subprocess.run([git, "-C", str(repo_dir), "commit", "-m", "initial commit"], check=True, capture_output=True)


def _make_wrapper(root: Path, name: str, script_path: Path) -> Path:
    wrapper = root / (f"{name}.cmd" if os.name == "nt" else f"{name}.sh")
    if os.name == "nt":
        wrapper.write_text(f'@"{sys.executable}" -u "{script_path}" %*\n', encoding="utf-8")
    else:
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" -u "{script_path}" "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
    return wrapper


class _FakeOpenSandboxClient:
    """In-memory implementation of the OpenSandboxClient Protocol.

    Replaces the former fake REST server now that the default client speaks the
    official SDK contract. Keeps the same observable attributes so the safety
    assertions (env isolation, cwd, teardown, traversal guard) still apply.
    """

    def __init__(self, *, mutate_files: dict[str, bytes] | None = None, inject_traversal: bool = False):
        self.created_sandboxes: list[dict] = []
        self.uploaded_files: dict[str, dict[str, bytes]] = {}
        self.commands_run: list[dict] = []
        self.deleted_sandboxes: list[str] = []
        self.mutate_files = mutate_files or {}
        self.inject_traversal = inject_traversal

    @property
    def base_url(self) -> str:
        return "http://127.0.0.1:8080"

    def create_sandbox(self, *, image: str, timeout_seconds: int, env: dict[str, str], network_policy: str) -> str:
        sid = f"sb-{len(self.created_sandboxes) + 1}"
        self.created_sandboxes.append({
            "id": sid,
            "image": image,
            "timeout_seconds": timeout_seconds,
            "env": dict(env),
            "network_policy": network_policy,
        })
        return sid

    def upload_files(self, sandbox_id: str, files: dict[str, bytes]) -> None:
        self.uploaded_files[sandbox_id] = dict(files)

    def run_command(self, sandbox_id: str, argv: list[str], cwd: str, timeout: float) -> dict:
        self.commands_run.append({"sandbox_id": sandbox_id, "argv": list(argv), "cwd": cwd, "timeout": timeout})
        return {"exit_code": 0, "stdout": "ran inside opensandbox\n", "stderr": ""}

    def download_changes(self, sandbox_id: str) -> dict:
        files_out = {
            rel: base64.b64encode(content).decode("ascii")
            for rel, content in self.mutate_files.items()
        }
        if self.inject_traversal:
            files_out["../escape.txt"] = base64.b64encode(b"pwned").decode("ascii")
            files_out[".git/HEAD"] = base64.b64encode(b"corrupt").decode("ascii")
        return {"files": files_out, "deleted": []}

    def delete_sandbox(self, sandbox_id: str) -> None:
        self.deleted_sandboxes.append(sandbox_id)

    def close(self) -> None:
        return None


class V04UpgradeTests(unittest.TestCase):
    def event(self, **overrides):
        base = {
            "source": "manual",
            "external_id": "v04-1",
            "repository": "example/demo",
            "actor": "local-user",
            "kind": "issue",
            "text": "Update app.py to return v2",
            "addressed": True,
        }
        base.update(overrides)
        return base

    # ------------------------------------------------------------------
    # Phase 1: Native --resume, fallback, --mode plan, and stream-json
    # ------------------------------------------------------------------

    def test_agy_cli_native_resume_and_read_only_plan_mode(self):
        with git_temporary_directory(prefix="sa-v04-resume-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            args_log = root / "agy_invocations.jsonl"
            fake_cli = root / "fake_agy_resume.py"
            fake_cli.write_text(
                "import json, pathlib, sys\n"
                "args = sys.argv[1:]\n"
                f"with pathlib.Path(r'{args_log}').open('a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps(args) + '\\n')\n"
                "if '--resume' in args:\n"
                "    cid = args[args.index('--resume') + 1]\n"
                "    assert cid == 'conv-round-1'\n"
                "    prompt = args[args.index('-p') + 1]\n"
                "    assert 'Continuing conversation conv-round-1' in prompt\n"
                "    assert '[Thread Conversation History]' not in prompt\n"
                "    print(json.dumps({'conversation_id': 'conv-round-2', 'status': 'SUCCESS', 'response': 'resumed ok'}))\n"
                "else:\n"
                "    pathlib.Path('app.py').write_text(\"def run():\\n    return 'v2'\\n\", encoding='utf-8')\n"
                "    print(json.dumps({'conversation_id': 'conv-round-1', 'status': 'SUCCESS', 'response': 'round 1 ok'}))\n",
                encoding="utf-8",
            )
            wrapper = _make_wrapper(root, "fake_agy_resume", fake_cli)
            cfg = Config(
                executor_mode="agy_cli",
                executor_command=[str(wrapper)],
                workspace_root=str(repo),
                executor_resume_session=True,
                step_delay=0,
                task_timeout=60,
            )
            app = Application(root / "state", cfg)
            try:
                # Round 1
                r1 = app.engine.receive(self.event(external_id="res-1", thread_key="case:resume"))
                c1 = app.engine.claim(worker_id="w1")
                app.workers.execute(c1)
                self.assertEqual(app.store.task(r1["task_id"])["thread"]["last_conversation_id"], "conv-round-1")

                # Round 2 (reopened) -> must pass --resume conv-round-1
                r2 = app.engine.receive(self.event(
                    external_id="res-2",
                    thread_key="case:resume",
                    kind="comment",
                    text="@super-agent Also verify edge case",
                ))
                self.assertEqual(r2["decision"], "reopened")
                c2 = app.engine.claim(worker_id="w1")
                app.workers.execute(c2)

                t2 = app.store.task(r2["task_id"])
                self.assertEqual(t2["task"]["status"], "ready_for_review")
                rep2 = json.loads(Path(json.loads(t2["task"]["result"])["artifact"]).read_text(encoding="utf-8"))
                self.assertTrue(rep2["resume_attempted"])
                self.assertFalse(rep2["resume_fallback_used"])
                self.assertEqual(rep2["conversation_id"], "conv-round-2")

                invocations = [json.loads(line) for line in args_log.read_text(encoding="utf-8").splitlines()]
                self.assertIn("accept-edits", invocations[0])
                self.assertIn("--resume", invocations[1])

                # Check read-only Mandate uses `--mode plan`
                ro_cfg = Config(
                    executor_mode="agy_cli",
                    executor_command=[str(wrapper)],
                    workspace_root=str(repo),
                    mandate_permissions=("workspace.read",),
                )
                ro_exec = create_executor(ro_cfg)
                argv_ro, _ = ro_exec._build_argv({"id": "ro1", "title": "Inspect", "text": "Read only"}, repo, "Inspect")
                self.assertEqual(argv_ro[argv_ro.index("--mode") + 1], "plan")
            finally:
                app.close()

    def test_agy_cli_resume_automatic_fallback_on_failure(self):
        with git_temporary_directory(prefix="sa-v04-fb-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            fake_cli = root / "fake_agy_fb.py"
            fake_cli.write_text(
                "import json, pathlib, sys\n"
                "args = sys.argv[1:]\n"
                "if '--resume' in args:\n"
                "    print(json.dumps({'status': 'ERROR', 'response': 'conversation expired'}))\n"
                "    sys.exit(1)\n"
                "prompt = args[args.index('-p') + 1]\n"
                "pathlib.Path('app.py').write_text(\"def run():\\n    return 'fallback-ok'\\n\", encoding='utf-8')\n"
                "print(json.dumps({'conversation_id': 'conv-fresh', 'status': 'SUCCESS', 'response': 'fallback ok'}))\n",
                encoding="utf-8",
            )
            wrapper = _make_wrapper(root, "fake_agy_fb", fake_cli)
            cfg = Config(
                executor_mode="agy_cli",
                executor_command=[str(wrapper)],
                workspace_root=str(repo),
                executor_resume_session=True,
                step_delay=0,
                task_timeout=60,
            )
            executor = create_executor(cfg)
            res = executor.execute(
                {
                    "id": "task-fb-0001",
                    "attempt": 1,
                    "title": "Follow up",
                    "text": "Apply patch",
                    "repository": "example/demo",
                    "parent_conversation_id": "conv-expired-999",
                    "thread_history": [
                        {"seq": 1, "kind": "issue", "payload": json.dumps({"actor": "local-user", "text": "Initial issue"})},
                        {"seq": 2, "kind": "comment", "payload": json.dumps({"actor": "local-user", "text": "Apply patch"})},
                    ],
                },
                root / "ws",
                heartbeat=lambda **_: None,
                cancelled=lambda: False,
                stopping=threading.Event(),
            )
            self.assertEqual(res["status"], "ready_for_review")
            rep = json.loads(Path(json.loads(res["result"])["artifact"]).read_text(encoding="utf-8"))
            self.assertTrue(rep["resume_attempted"])
            self.assertTrue(rep["resume_fallback_used"])
            self.assertEqual(rep["conversation_id"], "conv-fresh")

    def test_agy_cli_stream_json_live_bidirectional_followup_injection(self):
        with git_temporary_directory(prefix="sa-v04-stream-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            turn1_marker = root / "turn1_started.flag"

            fake_stream = root / "fake_agy_stream.py"
            fake_stream.write_text(
                "import json, pathlib, sys, time\n"
                "args = sys.argv[1:]\n"
                "assert '--input-format' in args and 'stream-json' in args\n"
                "assert '--output-format' in args\n"
                "turns = []\n"
                "for raw in sys.stdin:\n"
                "    raw = raw.strip()\n"
                "    if not raw:\n"
                "        continue\n"
                "    msg = json.loads(raw)\n"
                "    content = msg['message']['content']\n"
                "    turns.append(content)\n"
                "    if len(turns) == 1:\n"
                f"        pathlib.Path(r'{turn1_marker}').write_text('1', encoding='utf-8')\n"
                "        print(json.dumps({'type': 'system', 'conversation_id': 'conv-stream-1'}), flush=True)\n"
                "        time.sleep(0.5)\n"
                "        print(json.dumps({'type': 'result', 'status': 'SUCCESS', 'response': 'turn 1 done', 'conversation_id': 'conv-stream-1'}), flush=True)\n"
                "    else:\n"
                "        pathlib.Path('STREAM_LIVE.txt').write_text(content, encoding='utf-8')\n"
                "        print(json.dumps({'type': 'result', 'status': 'SUCCESS', 'response': 'live follow-up applied', 'conversation_id': 'conv-stream-1', 'num_turns': 2}), flush=True)\n",
                encoding="utf-8",
            )
            wrapper = _make_wrapper(root, "fake_agy_stream", fake_stream)
            cfg = Config(
                executor_mode="agy_cli",
                executor_command=[str(wrapper)],
                workspace_root=str(repo),
                executor_stream_json=True,
                max_followup_waves=2,
                step_delay=0,
                task_timeout=30,
                workers=1,
            )
            app = Application(root / "state", cfg)
            try:
                created = app.engine.receive(self.event(external_id="stream-1", thread_key="case:stream-live"))
                app.workers.start()

                # Wait until turn 1 has started inside the live subprocess, then post a continued follow-up
                import time as _time
                deadline = _time.monotonic() + 10.0
                while not turn1_marker.is_file() and _time.monotonic() < deadline:
                    _time.sleep(0.05)
                self.assertTrue(turn1_marker.is_file())

                followup = app.engine.receive(self.event(
                    external_id="stream-2",
                    thread_key="case:stream-live",
                    kind="comment",
                    text="补充：LIVE_INJECT: write STREAM_LIVE.txt immediately",
                    addressed=False,
                ))
                self.assertEqual(followup["decision"], "continued")

                deadline = _time.monotonic() + 15.0
                while _time.monotonic() < deadline:
                    t = app.store.task(created["task_id"])["task"]
                    if t["status"] == "ready_for_review":
                        break
                    _time.sleep(0.1)

                details = app.store.task(created["task_id"])
                self.assertEqual(details["task"]["status"], "ready_for_review")
                # Only 1 attempt was needed; follow-up was injected live into stdin!
                self.assertEqual(len(details["assignments"]), 1)
                rep = json.loads(Path(json.loads(details["task"]["result"])["artifact"]).read_text(encoding="utf-8"))
                self.assertTrue(rep["stream_mode"])
                self.assertGreaterEqual(rep["injected_events_count"], 1)
                self.assertEqual(rep["conversation_id"], "conv-stream-1")
                self.assertTrue(any("STREAM_LIVE.txt" in f for f in rep["changed_files"]))

                parsed_stream = parse_agy_stream_json_output(rep["stdout"])
                self.assertEqual(parsed_stream["conversation_id"], "conv-stream-1")
            finally:
                app.close()

    # ------------------------------------------------------------------
    # Phase 2: Global Project Memory + Thread Rolling Summary + API
    # ------------------------------------------------------------------

    def test_claim_binds_task_memory_after_router_and_includes_resident_in_jit(self):
        from super_agent.runtime.executors import ConfiguredProcessExecutor
        from super_agent.runtime.context import JITContextManager, ContextSettings
        from super_agent.runtime.context.memory import ContextMemory
        from super_agent.runtime.memory_worker import MemoryExtractionWorker

        with git_temporary_directory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            seen = []

            def evaluate(bundle, request):
                seen.append(request.project_memory)
                return {"decision": "accepted", "reason": "test", "confidence": 0.95,
                        "requested_permissions": ["workspace.read"]}

            cfg = Config(workspace_root=str(repo), executor_command=[sys.executable], context_management_enabled=True,
                         evaluator_mode="model_gateway", evaluator_fallback_to_rules=False)
            app = Application(root / "state", cfg, model_gateway=CallableModelGateway(evaluate))
            try:
                def save(scope, subject, marker):
                    app.memory.commit_decision(repository="example/demo", owner_id="local-user",
                        kind="decision", title="editor", content=marker, memory_key="editor",
                        scope=scope, subject_id=subject, source_event_seq=1)

                save("resident", "local-user", "GLOBAL-RULE")
                save("task", "other", "FOREIGN-ONLY")
                receipt = app.engine.receive(self.event(text="Update app.py using the editor"))
                self.assertIn("GLOBAL-RULE", str(seen))
                self.assertNotIn("FOREIGN-ONLY", str(seen))
                task_id = receipt["task_id"]
                context = app.memory.context_store
                info = ContextMemory(context, ContextSettings(enabled=True)).save(
                    task_id, info_type="tool_output", content="task evidence")
                context.append_memory_event(task_id, "event-1", info_id=info["id"])
                worker = MemoryExtractionWorker(app.memory, worker_id="extract", decide=lambda packet: [{
                    "scope": "task", "owner_id": "wrong", "project_id": "wrong", "subject_id": "other",
                    "title": "editor", "content": "OWN-ONLY", "memory_key": "editor",
                    "source_event_seq": packet["events"][0]["seq"],
                }])
                worker.process_task(task_id)
                task = app.engine.claim(worker_id="worker")
                prompt = ConfiguredProcessExecutor(cfg)._build_prompt(task)
                manager = JITContextManager(context, ContextSettings(enabled=True),
                                            task_id=task_id, owner="worker")
                manager.start_task(task_id=task_id, goal="inspect", constraints=[], acceptance=[],
                                   user_prompt=task["text"], instruction_event_id="check",
                                   first_step={"id": "S1"})
                assembly = manager.before_request([{"role": "system", "content": "rules"},
                                                   {"role": "user", "content": prompt}], [], 1)
                for message in (prompt, str(assembly.messages)):
                    self.assertIn("OWN-ONLY", message)
                    self.assertIn("GLOBAL-RULE", message)
                    self.assertNotIn("FOREIGN-ONLY", message)
            finally:
                app.close()

    def test_project_memory_handoff_scope_expiry_and_invalidation(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from super_agent.application.memory import MemoryService

        with TemporaryDirectory() as root:
            store = Mock()
            store.list_memory_entries.return_value = []
            service = MemoryService(store, SimpleNamespace(repository="demo"), Path(root))
            service._lookup = Mock(return_value={"memories": []})
            args = dict(repository="demo", query_text="query", actor="one", project_id="project",
                        exclude_thread_id="thread")
            for change in ({"actor": "two"}, {"project_id": "other"}, {"query_text": "different"},
                           {"repository": "other"}, {"exclude_thread_id": "other"}):
                service.recall(**args, route_event_id="event")
                service._lookup.reset_mock()
                service.recall(**{**args, **change}, claim_event_id="event")
                service._lookup.assert_called_once()
            with patch("super_agent.application.memory.monotonic", return_value=10):
                service.recall(**args, route_event_id="expired")
            with patch("super_agent.application.memory.monotonic", return_value=41):
                service._lookup.reset_mock()
                service.recall(**args, claim_event_id="expired")
                service._lookup.assert_called_once()
            service.recall(**args, route_event_id="invalid")
            service.sync_markdown_file()
            service._lookup.reset_mock()
            service.recall(**args, claim_event_id="invalid")
            service._lookup.assert_called_once()
            service.recall(**args, route_event_id="once")
            service._lookup.reset_mock()
            service.recall(**args, claim_event_id="once")
            service._lookup.assert_not_called()
            service.recall(**args, claim_event_id="once")
            service._lookup.assert_called_once()

    def test_project_memory_schema_v4_fts_recall_rolling_summary_and_api(self):
        with git_temporary_directory(prefix="sa-v04-mem-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            (repo / "PROJECT_MEMORY.md").write_text("Always run `python -m unittest` before marking ready.\n", encoding="utf-8")

            seen_router_inputs = []

            def fake_llm(prompt_bundle, slow_input):
                seen_router_inputs.append(slow_input)
                return {
                    "decision": "accepted",
                    "reason": "Memory-aware route decision",
                    "confidence": 0.95,
                    "requested_permissions": ["workspace.read", "workspace.write"],
                }

            cfg = Config(
                workspace_root=str(repo),
                evaluator_mode="model_gateway",
                evaluator_fallback_to_rules=False,
                memory_enabled=True,
                memory_max_items=3,
                memory_thread_summary_threshold=4,
                step_delay=0,
            )
            app = Application(root / "state", cfg, model_gateway=CallableModelGateway(fake_llm))
            token = "test-mem-api-token-0123456"
            server = make_server(app, 0, token=token)
            srv_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            srv_thread.start()
            try:
                self.assertGreaterEqual(app.store.db.execute("PRAGMA user_version").fetchone()[0], 4)

                # 1. Propose & approve a memory entry via HTTP API -> syncs state PROJECT_MEMORY.md
                def req(method, path, payload=None):
                    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    try:
                        conn.request(
                            method,
                            path,
                            body=json.dumps(payload).encode("utf-8") if payload is not None else None,
                            headers={"Content-Type": "application/json", "X-Super-Agent-Token": token},
                        )
                        r = conn.getresponse()
                        return r.status, json.loads(r.read())
                    finally:
                        conn.close()

                code, proposed = req("POST", "/api/memory", {
                    "kind": "convention",
                    "title": "CSV export encoding rule",
                    "content": "Always open CSV files with encoding='utf-8-sig' for Excel compatibility.",
                    "tags": "csv,export,encoding",
                })
                self.assertEqual(code, 201)
                self.assertEqual(proposed["status"], "pending_review")

                code, approved = req("POST", f"/api/memory/{proposed['id']}/approve", {})
                self.assertEqual(code, 200)
                self.assertEqual(approved["status"], "approved")
                self.assertTrue((root / "state" / "PROJECT_MEMORY.md").is_file())
                self.assertIn("utf-8-sig", (root / "state" / "PROJECT_MEMORY.md").read_text(encoding="utf-8"))

                # 2. Complete an earlier Ticket on thread A so cross-Thread ticket recall also works
                t_a = app.engine.receive(self.event(
                    external_id="mem-past-1",
                    thread_key="case:past-export",
                    text="Fix CSV export header order",
                ))
                c_a = app.engine.claim(worker_id="w-mem")
                app.workers.execute(c_a)
                # Pending ticket_summary candidate should be auto-proposed without breaking log count
                pending_mems = app.memory.list(status="pending_review")
                self.assertGreaterEqual(len(pending_mems), 1)

                # 3. New unrelated Thread B about CSV export should recall both approved memory + past Ticket A + PROJECT_MEMORY.md
                t_b = app.engine.receive(self.event(
                    external_id="mem-new-2",
                    thread_key="case:new-export",
                    text="Investigate CSV export garbled characters in Excel",
                ))
                self.assertEqual(t_b["decision"], "inspect")
                last_slow_input = seen_router_inputs[-1]
                self.assertIsNotNone(last_slow_input.project_memory)
                self.assertIn("python -m unittest", last_slow_input.project_memory["markdown_excerpt"])
                self.assertTrue(any("CSV export encoding rule" in m["title"] for m in last_slow_input.project_memory["memories"]))
                self.assertTrue(any(pt["ticket_id"] == t_a["task_id"] for pt in last_slow_input.project_memory["related_tickets"]))

                # Recall starts independent read transactions. SQLite otherwise
                # silently loses the chain and PostgreSQL aborts the claim.
                from unittest.mock import patch
                memory = app.engine.dispatcher.memory
                recall = memory.recall
                transaction_states = []

                def observe_recall(*args, **kwargs):
                    transaction_states.append(app.store.db.in_transaction)
                    return recall(*args, **kwargs)

                with patch.object(memory, "recall", side_effect=observe_recall), \
                        patch.object(memory, "_lookup", wraps=memory._lookup) as lookup:
                    claimed_b = app.engine.claim(worker_id="w-mem")
                    lookup.assert_not_called()
                self.assertEqual(transaction_states, [False])
                self.assertIsNotNone(claimed_b["project_memory"])

                # 4. Long Thread (>8 events) builds earlier_events_summary & persists threads.summary
                for idx in range(1, 11):
                    app.engine.receive(self.event(
                        external_id=f"long-evt-{idx}",
                        thread_key="case:new-export",
                        kind="comment",
                        text=f"补充：Follow-up detail #{idx}",
                        addressed=False,
                    ))
                # Subscribed follow-ups build a deterministic summary without
                # re-entering the Router model. A later unsubscribed event must
                # still receive that history through the normal Slow Path.
                self.assertEqual(len(seen_router_inputs), 2)
                app.engine.finish_managed(claimed_b["id"], "ready_for_review")
                app.engine.receive(self.event(
                    external_id="long-evt-final",
                    thread_key="case:new-export",
                    kind="comment",
                    text="Final check note",
                    addressed=False,
                ))
                self.assertEqual(len(seen_router_inputs), 3)
                self.assertIsNotNone(seen_router_inputs[-1].thread_context.get("earlier_events_summary"))
                th_row = app.store.thread(t_b["thread_id"])["thread"]
                self.assertTrue(th_row.get("summary"))

                # 5. Archive memory entry via HTTP API removes it from active recall
                code, arch = req("POST", f"/api/memory/{proposed['id']}/archive", {})
                self.assertEqual(code, 200)
                self.assertEqual(arch["status"], "archived")
                code, search_res = req("GET", "/api/memory?q=CSV")
                self.assertEqual(code, 200)
                self.assertEqual(search_res["memories"], [])
            finally:
                server.shutdown()
                server.server_close()
                srv_thread.join(timeout=5)
                app.close()

    # ------------------------------------------------------------------
    # Phase 3: OpenSandboxExecutor Container Isolation
    # ------------------------------------------------------------------

    def test_pause_during_sandbox_command_preserves_files_and_pending_amendment(self):
        with git_temporary_directory(prefix="sa-paused-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            client = _FakeOpenSandboxClient(mutate_files={"app.py": b"print('checkpoint')\n"})
            cfg = Config(executor_mode="opensandbox", workspace_root=str(repo), max_attempts=1,
                         executor_command=["python", "-c", "print('ok')"], step_delay=0)
            app = Application(root / "state", cfg)
            try:
                app.workers.executor.client = client
                item = app.engine.receive(self.event(thread_key="web:pause"))
                task_id = item["task_id"]
                original = client.run_command

                def run(*args):
                    updated = app.engine.receive(self.event(thread_key="web:pause", external_id="edit",
                                                           text="补充：增加导出测试"))
                    self.assertEqual(updated["decision"], "continued")
                    self.assertEqual(app.engine.control(task_id, "pause")["status"], "pausing")
                    return original(*args)

                client.run_command = run
                app.workers.execute(app.engine.claim())
                self.assertEqual(len(client.commands_run), 1)
                self.assertEqual(client.deleted_sandboxes, ["sb-1"])
                self.assertEqual(app.store.task(task_id)["task"]["status"], "paused")
                self.assertEqual(app.engine.control(task_id, "resume")["status"], "queued")
                client.run_command = original
                task = app.engine.claim()
                self.assertEqual(task["attempt"], 1)
                self.assertEqual(len(task["follow_up_events"]), 1)
                self.assertIn("增加导出测试", json.loads(task["follow_up_events"][0]["payload"])["text"])
                app.workers.execute(task)
                self.assertEqual(client.uploaded_files["sb-2"]["app.py"], b"print('checkpoint')\n")
                self.assertEqual(app.store.task(task_id)["task"]["status"], "ready_for_review")
            finally:
                app.close()

    def test_opensandbox_executor_lifecycle_env_isolation_and_path_traversal_guard(self):
        with git_temporary_directory(prefix="sa-v04-osb-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            mock_sb = _FakeOpenSandboxClient(
                mutate_files={"app.py": b"def run():\n    return 'from-sandbox'\n"},
                inject_traversal=True,
            )
            old_secret = os.environ.get("AMBIENT_HOST_SECRET")
            old_allowed = os.environ.get("SANDBOX_SAFE_VAR")
            os.environ["AMBIENT_HOST_SECRET"] = "TOP_SECRET_MUST_NOT_LEAK"
            os.environ["SANDBOX_SAFE_VAR"] = "visible-value"

            cfg = Config(
                executor_mode="opensandbox",
                executor_command=["python", "-c", "print('hello')"],
                workspace_root=str(repo),
                executor_env_passthrough=("SANDBOX_SAFE_VAR",),
                opensandbox_domain=mock_sb.base_url,
                opensandbox_image="python:3.12-slim",
                opensandbox_network_policy="deny_all",
                step_delay=0,
                task_timeout=30,
            )
            app = Application(root / "state", cfg)
            # Inject the fake SDK-contract client so no server is required.
            old_client = getattr(app.workers.executor, "client", None)
            app.workers.executor.client = mock_sb
            if hasattr(old_client, "close"):
                old_client.close()
            try:
                created = app.engine.receive(self.event(external_id="osb-1"))
                claimed = app.engine.claim(worker_id="w-osb")
                app.workers.execute(claimed)

                details = app.store.task(created["task_id"])
                self.assertEqual(details["task"]["status"], "ready_for_review")

                # Verify sandbox creation, strict env isolation, command cwd, and guaranteed cleanup
                self.assertEqual(len(mock_sb.created_sandboxes), 1)
                sb_env = mock_sb.created_sandboxes[0]["env"]
                self.assertEqual(sb_env, {"SANDBOX_SAFE_VAR": "visible-value"})
                self.assertNotIn("AMBIENT_HOST_SECRET", sb_env)
                self.assertEqual(mock_sb.created_sandboxes[0]["network_policy"], "deny_all")
                self.assertEqual(mock_sb.commands_run[0]["cwd"], "/workspace")
                self.assertEqual(mock_sb.deleted_sandboxes, ["sb-1"])

                # Verify valid change applied to isolated worktree, traversal rejected, and main repo untouched
                rep = json.loads(Path(json.loads(details["task"]["result"])["artifact"]).read_text(encoding="utf-8"))
                self.assertEqual(rep["mode"], "opensandbox")
                self.assertEqual(rep["sandbox_id"], "sb-1")
                self.assertIn("../escape.txt", rep["rejected_paths"])
                self.assertIn(".git/HEAD", rep["rejected_paths"])
                wt = Path(rep["worktree"])
                self.assertIn("from-sandbox", (wt / "app.py").read_text(encoding="utf-8"))
                self.assertFalse((wt.parent / "escape.txt").exists())
                self.assertIn("return 'v1'", (repo / "app.py").read_text(encoding="utf-8"))
            finally:
                if old_secret is None:
                    os.environ.pop("AMBIENT_HOST_SECRET", None)
                else:
                    os.environ["AMBIENT_HOST_SECRET"] = old_secret
                if old_allowed is None:
                    os.environ.pop("SANDBOX_SAFE_VAR", None)
                else:
                    os.environ["SANDBOX_SAFE_VAR"] = old_allowed
                app.close()
                mock_sb.close()

    def test_opensandbox_aider_read_only_history_is_not_a_project_edit(self):
        class AiderClient(_FakeOpenSandboxClient):
            def run_command(self, sandbox_id, argv, cwd, timeout):
                env = self.created_sandboxes[-1]["env"]
                for key, default in (
                    ("AIDER_INPUT_HISTORY_FILE", ".aider.input.history"),
                    ("AIDER_CHAT_HISTORY_FILE", ".aider.chat.history.md"),
                ):
                    path = env.get(key, default)
                    if not path.startswith("/tmp/"):
                        self.mutate_files[path] = b"runtime history"
                return super().run_command(sandbox_id, argv, cwd, timeout)

        for writes_project in (False, True):
            with self.subTest(writes_project=writes_project), git_temporary_directory() as tmp:
                root = Path(tmp)
                repo = root / "repo"
                _init_git_repo(repo)
                client = AiderClient(mutate_files={"app.py": b"unauthorized edit"} if writes_project else {})
                cfg = Config(
                    executor_mode="opensandbox", executor_command=["aider", "--message", "{prompt}"],
                    workspace_root=str(repo), mandate_permissions=("workspace.read",), step_delay=0,
                )
                from super_agent.runtime.opensandbox_executor import OpenSandboxExecutor
                executor = OpenSandboxExecutor(cfg, client=client)
                result = executor.execute(
                    {"id": "aider-read-only", "attempt": 1, "title": "1+1=", "text": "1+1="},
                    root / "attempt", heartbeat=lambda **_: None, cancelled=lambda: False,
                    stopping=threading.Event(),
                )
                self.assertEqual(result["status"], "blocked" if writes_project else "ready_for_review")
                report = json.loads((root / "attempt/report.json").read_text(encoding="utf-8"))
                self.assertEqual(report["changed_files"], [])
                if writes_project:
                    self.assertEqual(report["violated_files"], ["M app.py"])
                self.assertEqual(client.deleted_sandboxes, ["sb-1"])

    def test_aider_indexes_sources_and_blocks_empty_implementation(self):
        from super_agent.runtime.opensandbox_executor import OpenSandboxExecutor

        for changed in (False, True):
            with self.subTest(changed=changed), git_temporary_directory() as tmp:
                root = Path(tmp)
                repo = root / "repo"
                _init_git_repo(repo)
                files = {".aider.tags.cache.v4/cache.db": b"runtime"}
                if changed:
                    files["app.py"] = b"implemented = True\n"
                client = _FakeOpenSandboxClient(mutate_files=files)
                executor = OpenSandboxExecutor(Config(
                    executor_mode="opensandbox", workspace_root=str(repo),
                    executor_command=["aider", "--no-git", "--message", "{prompt}"],
                ), client=client)
                result = executor.execute(
                    {"id": "coding", "attempt": 1, "title": "Continue the game", "text": "Continue"},
                    root / "attempt", heartbeat=lambda **_: None, cancelled=lambda: False,
                    stopping=threading.Event(),
                )
                self.assertEqual(result["status"], "ready_for_review" if changed else "blocked")
                self.assertEqual(client.commands_run[0]["argv"], ["git", "init", "--quiet"])
                self.assertEqual(client.commands_run[1]["argv"], ["git", "add", "--all", "--", "."])
                argv = client.commands_run[2]["argv"]
                self.assertNotIn("--no-git", argv)
                self.assertIn("--no-auto-commits", argv)
                self.assertIn("--no-dirty-commits", argv)
                report = json.loads((root / "attempt/report.json").read_text(encoding="utf-8"))
                self.assertFalse((Path(report["worktree"]) / ".aider.tags.cache.v4").exists())
                if not changed:
                    self.assertEqual(json.loads(result["result"])["block_reason"], "no_file_changes")
                self.assertEqual(client.deleted_sandboxes, ["sb-1"])

    def test_aider_attaches_restored_files_without_counting_them_as_new_work(self):
        from super_agent.runtime.opensandbox_executor import OpenSandboxExecutor

        with git_temporary_directory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            (repo / "module.py").write_text("value = 42", encoding="utf-8")
            client = _FakeOpenSandboxClient()
            executor = OpenSandboxExecutor(Config(
                executor_mode="opensandbox", workspace_root=str(repo),
                executor_command=["aider", "--message", "{prompt}"],
            ), client=client)
            result = executor.execute(
                {"id": "followup", "attempt": 1, "title": "Extend", "text": "Extend",
                 "previous_worktree": str(repo), "resume_required": True},
                root / "attempt", heartbeat=lambda **_: None, cancelled=lambda: False,
                stopping=threading.Event(),
            )
            self.assertIn("/workspace/module.py", client.commands_run[-1]["argv"])
            self.assertEqual(client.uploaded_files["sb-1"]["module.py"], b"value = 42")
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(json.loads(result["result"])["changed_files"], [])

    def test_aider_index_failure_stops_execution_and_destroys_sandbox(self):
        from super_agent.runtime.opensandbox_executor import OpenSandboxExecutor

        class BrokenIndex(_FakeOpenSandboxClient):
            def run_command(self, *args, **kwargs):
                super().run_command(*args, **kwargs)
                return {"exit_code": 1}

        with git_temporary_directory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            client = BrokenIndex()
            executor = OpenSandboxExecutor(Config(
                executor_mode="opensandbox", workspace_root=str(repo), executor_command=["aider"],
            ), client=client)
            with self.assertRaisesRegex(RuntimeError, "source index initialization failed"):
                executor.execute(
                    {"id": "coding", "attempt": 1, "title": "game", "text": "game"},
                    root / "attempt", heartbeat=lambda **_: None, cancelled=lambda: False,
                    stopping=threading.Event(),
                )
            self.assertEqual(len(client.commands_run), 1)
            self.assertEqual(client.deleted_sandboxes, ["sb-1"])

    def test_opensandbox_read_only_mandate_rolls_back_and_blocks(self):
        with git_temporary_directory(prefix="sa-v04-osb-ro-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            mock_sb = _FakeOpenSandboxClient(
                mutate_files={"app.py": b"def run():\n    return 'unauthorized'\n"},
            )
            cfg = Config(
                executor_mode="opensandbox",
                executor_command=["python", "-c", "print('ro')"],
                workspace_root=str(repo),
                mandate_permissions=("workspace.read",),
                opensandbox_domain=mock_sb.base_url,
                step_delay=0,
                task_timeout=30,
            )
            app = Application(root / "state", cfg)
            old_client = getattr(app.workers.executor, "client", None)
            app.workers.executor.client = mock_sb
            if hasattr(old_client, "close"):
                old_client.close()
            try:
                created = app.engine.receive(self.event(external_id="osb-ro-1"))
                claimed = app.engine.claim(worker_id="w-osb-ro")
                app.workers.execute(claimed)

                details = app.store.task(created["task_id"])
                self.assertEqual(details["task"]["status"], "blocked")
                self.assertIn("Mandate violation", details["task"]["error"])
                self.assertEqual(mock_sb.deleted_sandboxes, ["sb-1"])
            finally:
                app.close()
                mock_sb.close()


class OpenSandboxSdkClientTests(unittest.TestCase):
    """Verify the official-SDK adapter mapping without a live server."""

    def test_client_maps_sdk_calls_and_network_policy(self):
        from super_agent.runtime.opensandbox_executor import OpenSandboxSdkClient

        client = OpenSandboxSdkClient(domain="http://127.0.0.1:8080", api_key="", timeout=5)
        try:
            self.assertTrue(client._loop.is_running())

            np_deny = client._network_policy("deny_all")
            np_allow = client._network_policy("unrestricted")
            self.assertEqual(np_deny.default_action, "deny")
            self.assertEqual(np_allow.default_action, "allow")

            calls: dict[str, Any] = {}

            class _Logs:
                stdout = [type("M", (), {"text": "out1"})(), type("M", (), {"text": "out2"})()]
                stderr = [type("M", (), {"text": "err1"})()]

            class _Execution:
                logs = _Logs()
                exit_code = 0

            class _Files:
                async def write_files(self, entries):
                    calls["write"] = list(entries)

                async def list_directory(self, entry):
                    calls["list"] = entry
                    return [
                        type("I", (), {"path": "/workspace/app.py", "entry_type": "file"})(),
                        type("I", (), {"path": "/workspace/pkg", "entry_type": "directory"})(),
                        *([type("I", (), {"path": "/workspace/pkg/nested/new.py", "entry_type": "file"})()]
                          if (entry.depth or 1) >= 3 else []),
                        type("I", (), {"path": "/workspace/.git/config", "entry_type": "file"})(),
                        type("I", (), {"path": "/workspace/../escape", "entry_type": "file"})(),
                    ]

                async def read_bytes(self, path):
                    calls.setdefault("read", []).append(path)
                    return b"content"

            class _Commands:
                async def run(self, argv, opts):
                    calls["argv"] = list(argv)
                    calls["cwd"] = opts.working_directory
                    return _Execution()

            class _Sandbox:
                id = "sb-sdk-1"
                files = _Files()
                commands = _Commands()

                async def destroy(self):
                    calls["destroy"] = True

            async def fake_create(**kwargs):
                calls["create"] = kwargs
                return _Sandbox()

            client._Sandbox = type("S", (), {"create": staticmethod(fake_create)})

            sid = client.create_sandbox(
                image="python:3.12-slim",
                timeout_seconds=120,
                env={"SAFE": "1"},
                network_policy="deny_all",
            )
            self.assertEqual(sid, "sb-sdk-1")
            self.assertEqual(calls["create"]["image"], "python:3.12-slim")
            self.assertEqual(calls["create"]["env"], {"SAFE": "1"})

            client.upload_files(sid, {"app.py": b"x", "../bad": b"y"})
            self.assertEqual(len(calls["write"]), 1)  # traversal path filtered

            result = client.run_command(sid, ["python", "-c", "print(1)"], "/workspace", 30.0)
            self.assertEqual(result["exit_code"], 0)
            self.assertIn("out1", result["stdout"])
            self.assertIn("err1", result["stderr"])
            self.assertEqual(calls["argv"], ["python", "-c", "print(1)"])
            self.assertEqual(calls["cwd"], "/workspace")

            changes = client.download_changes(sid)
            self.assertEqual(changes["deleted"], [])
            self.assertEqual(list(changes["files"].keys()), ["app.py", "pkg/nested/new.py"])
            self.assertEqual(calls["read"], ["/workspace/app.py", "/workspace/pkg/nested/new.py"])

            client.delete_sandbox(sid)
            self.assertTrue(calls.get("destroy"))
            calls.clear()
            sid = client.create_sandbox(image="python:3.12-slim", timeout_seconds=None,
                                        env={}, network_policy="deny_all")
            self.assertIsNone(calls["create"]["timeout"])
            client.run_command(sid, ["python", "-V"], "/workspace", None)
            client.delete_sandbox(sid)
            self.assertTrue(calls["destroy"])
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
