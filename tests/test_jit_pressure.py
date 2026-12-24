"""Offline tests of the actual direct-model before-request hook."""
import json
import time
import unittest
from concurrent.futures import Future
from threading import Event
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.manager import JITContextManager
from super_agent.runtime.context.pressure import ARCHIVED_TOOL_PREFIX, PressureHook, encode, merge_ranges
from super_agent.runtime.context.storage import ContextStore
from super_agent.runtime.context.working_set import REPLAY_REVIEW, ContextBudgetError
from super_agent.runtime.model_worker import run_tool_loop


class PressureTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = ContextStore.sqlite(Path(tmp.name) / "test.sqlite")
        self.addCleanup(self.store.close)
        self.settings = ContextSettings(enabled=True, target_tokens=1800, tool_preview_chars=10000)
        self.manager = JITContextManager(self.store, self.settings, task_id="worker", owner="local")
        self.manager.start_task(task_id="worker", goal="inspect inputs", constraints=["preserve API"],
                                acceptance=[], user_prompt="read", instruction_event_id="init",
                                first_step={"id": "S1", "objective": "inspect"})
        self.manager.sync_instructions()

    def run_loop(self, texts, classify, limit=6):
        self.calls, self.reviews = [], []
        budget = object()

        def complete(messages, tools, **kwargs):
            self.assertIs(kwargs["budget"], budget)
            self.calls.append(messages)
            if len(self.calls) == 1:
                return {"tool_calls": [
                    {"id": f"call{i}", "name": "read_file", "arguments": encode({"i": i})}
                    for i in range(len(texts))], "reasoning_content": "private trace"}
            if messages[0]["content"].startswith("Manage working memory"):
                self.assertFalse(tools)
                self.assertNotIn("private trace", encode(messages))
                items = json.loads(messages[1]["content"])["items"]
                self.reviews.append(items)
                return {"content": encode(classify(list(items), len(self.reviews))),
                        "prompt_tokens": 25, "completion_tokens": 7}
            hook = self.manager.builder.pressure
            pending = hook.pending
            if pending or hook.ready:
                # Simulate one foreground tool turn while the reviewer finishes.
                if pending:
                    pending[0].result(timeout=2)
                return {"tool_calls": [{"id": f"next{len(self.calls)}", "name": "read_file",
                                        "arguments": "{}"}]}
            return {"content": "done"}

        return run_tool_loop(client=SimpleNamespace(complete=complete),
                             system_prompt="rules", user_prompt="read", tools=[],
                             execute_tool=lambda name, args: texts[args["i"]] if "i" in args else "ok",
                             max_steps=limit, deadline=time.monotonic() + 60,
                             budget=budget, context_manager=self.manager)

    def test_large_completed_write_resumes_without_repeating_tool(self):
        for field in ("reasoning", "arguments"):
            with self.subTest(field=field):
                requests, writes = [], []
                body = "X" * (12000 if field == "arguments" else 500)

                def complete(messages, tools):
                    if messages[0]["content"].startswith("Manage working memory"):
                        return {"content": "{}"}
                    requests.append(messages)
                    if len(requests) == 1:
                        return {"reasoning_content": "PRIVATE" * (2000 if field == "reasoning" else 1),
                                "tool_calls": [{"id": field, "name": "write_file",
                                                "arguments": encode({"path": "index.html", "content": body})}]}
                    return {"content": "done"}

                result = run_tool_loop(client=SimpleNamespace(complete=complete),
                                       system_prompt="rules", user_prompt="read", tools=[],
                                       execute_tool=lambda _, args: writes.append(args) or "saved successfully",
                                       max_steps=4, deadline=time.monotonic() + 10,
                                       context_manager=self.manager)
                self.assertEqual(result["status"], "completed", result.get("error"))
                self.assertEqual(writes, [{"path": "index.html", "content": body}])
                self.assertEqual(len(requests), 2)
                self.assertTrue(result["tool_pairing"]["ok"])
                self.assertIn("context_ref", encode(requests[-1]))
                self.assertIn("write_file", encode(requests[-1]))
                self.assertIn("index.html", encode(requests[-1]))
                self.assertNotIn("PRIVATE", encode(requests[-1]))
                self.assertNotIn(body, encode(requests[-1]))
                metrics = result["context_metrics"][-1]
                self.assertLessEqual(metrics["final_request_tokens"], 1800)
                self.assertIn("checkpoint_tool_history", metrics["degradation_actions"])

    def test_fixed_overflow_report_includes_failed_assembly(self):
        result = run_tool_loop(client=None, system_prompt="X" * 10000, user_prompt="read",
                               tools=[], execute_tool=None, max_steps=2,
                               deadline=time.monotonic() + 10, context_manager=self.manager)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["context_metrics"][-1]["reason_code"], "FIXED_INFO_OVERFLOW")

    def test_blocked_reviewer_never_blocks_main_call_or_exit(self):
        started, release, finished = Event(), Event(), Event()
        work = []

        def complete(messages, tools):
            if messages[0]["content"].startswith("Manage working memory"):
                started.set()
                release.wait(5)
                finished.set()
                return {"content": "{}"}
            work.append(messages)
            if len(work) == 1:
                return {"tool_calls": [{"id": "read", "name": "read_file", "arguments": "{}"}]}
            self.assertTrue(started.wait(2))
            self.assertFalse(finished.is_set())
            return {"content": "done"}

        try:
            result = run_tool_loop(client=SimpleNamespace(complete=complete),
                                   system_prompt="rules", user_prompt="read", tools=[],
                                   execute_tool=lambda *_: "X" * 5800,
                                   max_steps=4, deadline=time.monotonic() + 10,
                                   context_manager=self.manager)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["pending_reviews"], 1)
            self.assertTrue(result["tool_pairing"]["ok"])
            self.assertIn("context_ref", encode(work[-1]))
            self.assertLessEqual(result["context_metrics"][-1]["final_request_tokens"], 1800)
        finally:
            release.set()
            self.assertTrue(finished.wait(2))

    def test_review_consumed_once_only_for_current_instruction(self):
        state = self.manager.state
        ref = self.manager.record_tool(call_id="a", name="read_file", args={},
                                       result="test material", step_id="S1")["info_id"]
        messages = [{"role": "tool", "content": encode({"context_ref": ref, "preview": "test material"})}]
        hook = PressureHook(self.store, self.settings)
        for stale in (True, False):
            job = Future()
            hook.prepare(messages, state, set(), lambda _: 1500, lambda _: job, {})
            hook.prepare(messages, state, set(), lambda _: 1500, self.fail, {})
            if stale:
                state.instruction_version += 1
            job.set_result({"content": encode({"L0": [], "L1": {}, "L2": [ref]})})
            metrics = {}
            hook.prepare(messages, state, set(), lambda _: 1500, self.fail, metrics)
            self.assertEqual(metrics["review_status"], "stale" if stale else "applied")
            self.assertEqual(ref in hook.choices, not stale)

    def test_three_levels_restore_and_budget(self):
        texts = ["A" * 1800, "B" * 1700, "C" * 1600]
        result = self.run_loop(texts, lambda ids, n: {
            "L0": ids[:1], "L1": {ids[1]: "short B"}, "L2": ids[2:]})
        self.assertEqual(result["status"], "completed")
        self.assertEqual((result["steps"], result["prompt_tokens"], result["completion_tokens"]), (4, 25, 7))
        self.assertTrue(result["tool_pairing"]["ok"])
        final = encode(self.calls[-1])
        self.assertIn(texts[0], final)
        self.assertIn("short B", final)
        self.assertNotIn(texts[1], final)
        self.assertNotIn(texts[2], final)
        self.assertIn("preserve API", final)
        for key, value in self.reviews[0].items():
            self.assertEqual(self.manager.memory.load("worker", key, level="L2")["content"], value)
            self.assertFalse(self.manager.memory.load("other", key, level="L2")["ok"])
        resumed = JITContextManager(self.store, self.settings, task_id="worker", owner="local")
        rebuilt = resumed.before_request([{"role": "system", "content": "rules"},
                                          {"role": "user", "content": "read"}], [], 5, review=self.fail)
        self.assertIn("short B", encode(rebuilt.messages))
        self.assertIn(texts[0], encode(rebuilt.messages))
        self.assertNotIn(texts[2], encode(rebuilt.messages))

    def test_second_pass_keeps_level(self):
        result = self.run_loop(["A" * 5000], lambda ids, n: (
            {"L0": ids, "L1": {}, "L2": []} if n == 1 else {ids[0]: "A essentials"}))
        self.assertEqual(result["steps"], 6)
        self.assertIn("A essentials", encode(self.calls[-1]))
        self.assertEqual([m["review_calls"] for m in result["context_metrics"]], [0, 1, 1, 0])
        self.assertEqual(set(result["context_metrics"][-1]["retention"].values()), {"L0"})

    def test_duplicate_results_avoid_model_review(self):
        result = self.run_loop(["Z" * 2700] * 2, self.fail)
        self.assertEqual(result["steps"], 2)
        self.assertEqual(encode(self.calls[-1]).count("Z" * 2700), 1)
        self.assertTrue(result["tool_pairing"]["ok"])
        self.assertEqual(result["context_metrics"][-1]["duplicate_results"], 1)

    def test_bad_reply_cannot_discard_data(self):
        result = self.run_loop(["Q" * 4900], lambda ids, n: {"L0": ids, "L1": {}, "L2": ids})
        self.assertEqual(result["steps"], 4)
        self.assertIn("Q" * 4900, encode(self.calls[-1]))
        self.assertFalse(self.manager.builder.pressure.choices)

    def test_last_turn_reserved(self):
        result = self.run_loop(["W" * 5000], self.fail, limit=2)
        self.assertEqual(result["steps"], 2)
        self.assertEqual(result["status"], "completed")

    def test_boundary_and_protected(self):
        state = self.manager.state
        ref = self.manager.record_tool(call_id="a", name="read_file", args={},
                                       result="test material", step_id="S1")["info_id"]
        messages = [{"role": "tool", "content": encode({"context_ref": ref, "preview": "test material"})}]
        hook = PressureHook(self.store, self.settings)
        for count, protected in ((1439, set()), (1440, {ref})):
            hook.prepare(messages, state, protected, lambda m: count, self.fail, {})
        hook.prepare(messages, state, set(), lambda m: 1440,
                     lambda _: encode({"L0": [], "L1": {}, "L2": [ref]}), {})
        self.assertEqual(hook.choices[ref][0], "L2")

    def test_overlap_requires_identical_source_version_and_line(self):
        def page(lo, hi, version="a", path="x.py"):
            return encode({"path": path, "sha256": version * 64, "start_line": lo, "end_line": hi,
                           "content": "\n".join(f"{i}: " + "z" * 80 for i in range(lo, hi + 1))})

        pages = {"a": page(1, 3), "b": page(2, 4), "c": page(2, 4, "b"), "d": page(2, 4, path="y.py")}
        result = merge_ranges(pages)
        self.assertEqual(json.loads(result["b"])["shared_lines"], {"a": [2, 3]})
        self.assertEqual(result["c"], pages["c"])
        self.assertEqual(result["d"], pages["d"])

    def test_stale_file_and_explicit_release_never_reappear(self):
        state = self.manager.state
        hook = self.manager.builder.pressure
        body = encode({"path": "demo.py", "sha256": "a" * 64, "content": "OLD_FILE"})
        ref = self.manager.record_tool(call_id="x", name="read_file", args={"path": "demo.py"},
                                       result=body, step_id="S1")["info_id"]
        msg = [{"role": "tool", "content": encode({"context_ref": ref, "preview": body})}]
        result = hook.prepare(msg, state, set(), lambda m: 1500,
                              lambda _: encode({"L0": [], "L1": {ref: "old summary"}, "L2": []}), {})
        self.assertIn("old summary", encode(result))
        self.manager.invalidate_version(content_ref="demo.py", old_version="a" * 64, new_version="b" * 64)
        result = hook.prepare(result, state, set(), lambda m: 400, self.fail, {})
        self.assertNotIn("old summary", encode(result))
        self.assertTrue(json.loads(result[0]["content"])["historical"])
        other = self.manager.record_tool(call_id="b", name="search_text", args={},
                                         result="remove this", step_id="S1")["info_id"]
        hook.release(state.task_id, other)
        restored = PressureHook(self.store, self.settings)
        restored.prepare([], state, set(), lambda m: 400, self.fail, {})
        self.assertEqual(restored.choices[other], ["L2", ""])

    def test_long_loop_collects_old_results_and_preserves_tool_pairs(self):
        work, reviews = [], []
        def complete(messages, tools):
            if messages[0]["content"].startswith("Manage working memory"):
                data = json.loads(messages[1]["content"])
                reviews.append(data["items"])
                return {"content": encode({"L0": [], "L1": {}, "L2": list(data["items"])})}
            work.append(messages)
            n = len(work)
            if n == 13:
                return {"content": "done"}
            return {"content": "visible note " + str(n), "reasoning_content": "private trace",
                    "tool_calls": [{"id": f"c{n}", "name": "read_file", "arguments": encode({"n": n})}]}

        result = run_tool_loop(client=SimpleNamespace(complete=complete),
                               system_prompt="rules", user_prompt="read", tools=[],
                               execute_tool=lambda name, args: str(args["n"]) + ":" + "z" * 810,
                               max_steps=25, deadline=time.monotonic() + 60,
                               context_manager=self.manager)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(reviews)
        self.assertIn("visible note 1", reviews[0].values())
        self.assertIn("1:" + "z" * 810, reviews[0].values())
        self.assertNotIn("private trace", encode(reviews))
        self.assertTrue(all(self.manager.verify_pairing(m)["ok"] for m in work))
        self.assertTrue(all(m["final_request_tokens"] <= m["target_tokens"]
                            for m in result["context_metrics"]))
        self.assertEqual(result["steps"], len(work) + len(reviews))

    def test_calibration_and_no_phantom_usage(self):
        hook = self.manager.builder.pressure
        hook.calibrate(900, 600)
        metrics = {}
        hook.prepare([], self.manager.state, set(), lambda m: 500, self.fail, metrics)
        self.assertEqual(metrics["pressure_threshold"], 960)
        hook.calibrate(0, 600)
        self.assertEqual(hook.usage_ratio, 1.5)

    def test_identical_results_isolated_across_tasks(self):
        first, second = [self.manager.memory.tool_output(
            task, name="read_file", step_id="S1", output="common")["id"]
            for task in ("worker", "other")]
        self.assertNotEqual(first, second)
        self.assertEqual(self.manager.memory.load("other", second, level="L2")["content"], "common")
        self.assertFalse(self.manager.memory.load("other", first, level="L2")["ok"])

    def _archived_projection_manager(self, target):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = ContextStore.sqlite(Path(tmp.name) / "archived.sqlite")
        self.addCleanup(store.close)
        settings = ContextSettings(enabled=True, target_tokens=target,
                                   soft_limit_tokens=target - 50, reserve_tokens=64,
                                   recent_turns=2, tool_preview_chars=500)
        manager = JITContextManager(store, settings, task_id="t1", owner="local")
        manager.start_task(task_id="t1", goal="g", constraints=[], acceptance=[],
                           user_prompt="read data", instruction_event_id="init",
                           first_step={"id": "S1", "objective": "inspect"})
        manager.sync_instructions()
        ids = []
        for index in range(4):
            body = json.dumps({"ok": True, "path": f"f{index}.txt",
                               "content": chr(65 + index) * 500})
            observation = manager.record_tool(
                call_id=f"c{index}", name="read_file", args={"path": f"f{index}.txt"},
                result=body, step_id="S1")
            ids.append(observation["info_id"])
        manager.memory.pin("t1", ids[0], expires_step="S1", reason="keep", step_id="S1")
        hook = manager.builder.pressure
        hook.task = "t1"
        hook.choices = {info_id: ["L0", ""] for info_id in ids[1:]}
        hook.observed = {
            info_id: ("S1", json.dumps({"ok": True, "path": "f.txt", "content": "X" * 500}))
            for info_id in ids[1:]
        }
        return manager, ids

    def test_archived_projection_is_trimmed_instead_of_blocking(self):
        manager, ids = self._archived_projection_manager(target=500)
        assembly = manager.builder.assemble(
            messages=[{"role": "system", "content": "rules"},
                      {"role": "user", "content": "read data"}],
            tools=[], state=manager.state, turn=2, step_id="S1",
            review=REPLAY_REVIEW, read_only=True)
        metrics = assembly.metrics
        self.assertLessEqual(metrics["final_request_tokens"], 500)
        self.assertTrue(any(action.startswith("trim_archived_projection:")
                            for action in metrics["degradation_actions"]), metrics)
        self.assertIn("archived_projection", metrics["degraded"])
        # The pinned reference stays in the request and the trimmed entries remain
        # durable, reloadable evidence.
        refs = [m for m in assembly.messages
                if str(m.get("content", "")).startswith("REFERENCE ")]
        self.assertTrue(any(ids[0] in str(m.get("content", "")) for m in refs))
        archived = [m for m in assembly.messages
                    if str(m.get("content", "")).startswith(ARCHIVED_TOOL_PREFIX)]
        self.assertEqual(len(archived), 1)
        remaining = json.loads(archived[0]["content"][len(ARCHIVED_TOOL_PREFIX):])
        self.assertTrue(set(remaining) < set(ids[1:]))
        for index, info_id in enumerate(ids[1:], start=1):
            loaded = manager.memory.load("t1", info_id, level="L2")
            self.assertTrue(loaded["ok"])
            self.assertIn(chr(65 + index) * 500, loaded["content"])

    def test_archived_projection_trim_keeps_budget_enforcement(self):
        manager, _ids = self._archived_projection_manager(target=250)
        with self.assertRaises(ContextBudgetError) as caught:
            manager.builder.assemble(
                messages=[{"role": "system", "content": "rules"},
                          {"role": "user", "content": "read data"}],
                tools=[], state=manager.state, turn=2, step_id="S1",
                review=REPLAY_REVIEW, read_only=True)
        metrics = caught.exception.metrics
        self.assertTrue(metrics["blocked"])
        self.assertGreater(metrics["final_request_tokens"], 250)
        self.assertTrue(any(action.startswith("trim_archived_projection:")
                            for action in metrics["degradation_actions"]), metrics)

    def test_stale_archived_projection_is_not_kept_as_user_turn(self):
        manager, ids = self._archived_projection_manager(target=2000)
        stale = ARCHIVED_TOOL_PREFIX + json.dumps({ids[1]: "X" * 300})
        messages = [
            {"role": "system", "content": "rules"},
            {"role": "user", "content": "read data"},
            {"role": "user", "content": stale},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c9", "type": "function",
                 "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c9", "content": "{}"},
        ]
        assembly = manager.builder.assemble(
            messages=messages, tools=[], state=manager.state, turn=3,
            step_id="S1", review=None)
        self.assertFalse(any(
            str(message.get("content", "")).startswith(ARCHIVED_TOOL_PREFIX)
            for message in assembly.messages))
        self.assertTrue(any(
            message.get("role") == "tool" and message.get("tool_call_id") == "c9"
            for message in assembly.messages))
