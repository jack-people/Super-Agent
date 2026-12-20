import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest

from super_agent.adapters.channels import FeishuNotificationChannel
from super_agent.adapters.models import CallableModelGateway, parse_slow_path_output
from super_agent.application.context_builder import ThreadContextBuilder
from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.ports.models import SlowPathDecision
from super_agent.server import make_server


def event(mid="om_question", **changes):
    return dict(source="feishu", external_id=mid, repository="example/demo", actor="feishu:ou_owner",
                kind="issue", thread_key="feishu:oc_team:om_question", text="1+1=", addressed=True, **changes)


class DirectAnswerTests(unittest.TestCase):
    def config(self, **changes):
        return Config(allowed_actors=["feishu:ou_owner"], feishu_enabled=True,
                      feishu_allowed_chats=["oc_team"], outbound_channels=["feishu"], step_delay=0, **changes)

    def test_actual_http_model_to_durable_feishu_card_and_replay(self):
        model_calls, cards = [], []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/v1/chat/completions":
                    model_calls.append(body)
                    content = '<think>private chain</think>\n' + json.dumps({
                        "decision": "answered", "reason": "private routing reason", "final_answer": "1+1=2",
                        "requested_permissions": ["workspace.write"], "stdout": "private tool logs",
                    })
                    result = {"choices": [{"message": {"content": content, "reasoning_content": "private reasoning"}}]}
                else:
                    cards.append(body)
                    result = {"code": 0}
                encoded = json.dumps(result).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        vendor = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=vendor.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{vendor.server_port}"
        try:
            with TemporaryDirectory() as tmp:
                cfg = self.config(evaluator_mode="model_gateway", evaluator_endpoint=base + "/v1",
                                  evaluator_model="test-model", evaluator_api_key_env="SA_TEST_UNUSED_KEY")
                app = Application(Path(tmp), cfg, channels=[FeishuNotificationChannel(base + "/feishu")])
                server = make_server(app, 0, "direct-answer-http-token")
                server_thread = threading.Thread(target=server.serve_forever, daemon=True)
                server_thread.start()
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
                    conn.request("POST", "/api/feishu/events", json.dumps(event()),
                                 {"X-Super-Agent-Token": "direct-answer-http-token", "Content-Type": "application/json"})
                    response = conn.getresponse()
                    result = json.loads(response.read())
                    conn.close()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(result["decision"], "answered")
                    self.assertEqual(result["final_answer"], "1+1=2")
                    self.assertIsNone(result["task_id"])
                    self.assertEqual(app.store.tasks(), [])
                    self.assertEqual(app.store.db.execute("SELECT COUNT(*) FROM mandates").fetchone()[0], 0)
                    self.assertIsNone(app.engine.claim())
                    bundle = app.store.thread(result["thread_id"])
                    self.assertEqual(bundle["events"][0]["final_answer"], "1+1=2")
                    snapshot = ThreadContextBuilder.build_thread_snapshot(bundle)
                    self.assertEqual(snapshot["recent_events"][0]["final_answer"], "1+1=2")
                    self.assertEqual(cards, [])  # Response must survive a restart before delivery.
                finally:
                    server.shutdown()
                    server_thread.join(timeout=5)
                    server.server_close()
                    app.close()

                app = Application(Path(tmp), cfg, channels=[FeishuNotificationChannel(base + "/feishu")])
                try:
                    duplicate = app.engine.receive(event())
                    self.assertTrue(duplicate["duplicate"])
                    self.assertEqual(duplicate["final_answer"], "1+1=2")
                    self.assertEqual(len(model_calls), 1)
                    app.outbox.dispatch_once()
                    app.outbox.dispatch_once()
                    self.assertEqual(len(cards), 1)
                    self.assertEqual(cards[0]["card"]["elements"][0]["content"], "1+1=2")
                    self.assertNotIn("private", json.dumps(cards))
                    delivery = app.store.db.execute("SELECT status FROM outbound_deliveries").fetchone()
                    self.assertEqual(delivery[0], "delivered")
                finally:
                    app.close()
        finally:
            vendor.shutdown()
            thread.join(timeout=5)
            vendor.server_close()

    def test_permissions_active_followup_and_coding_still_dispatch(self):
        calls = []

        def evaluate(_prompt, slow_input):
            calls.append(slow_input)
            if slow_input.event["external_id"] == "om_code":
                return {"decision": "accepted", "reason": "needs code inspection"}
            return {"decision": "answered", "reason": "ordinary question", "final_answer": "2"}

        with TemporaryDirectory() as tmp:
            app = Application(Path(tmp), self.config(), model_gateway=CallableModelGateway(evaluate), channels=[])
            try:
                denied = event()
                denied["actor"] = "feishu:ou_other"
                self.assertEqual(app.engine.receive(denied)["decision"], "rejected")
                denied = event("om_repo")
                denied["repository"] = "other/repo"
                self.assertEqual(app.engine.receive(denied)["decision"], "rejected")
                self.assertEqual(calls, [])
                unattended = event("om_unaddressed")
                unattended["addressed"] = False
                self.assertEqual(app.engine.receive(unattended)["decision"], "ignored")
                code = app.engine.receive(event("om_code"))
                self.assertEqual(code["decision"], "accepted")
                followup = app.engine.receive(event("om_followup"))
                self.assertEqual(followup["decision"], "answered")
                self.assertIsNone(followup["task_id"])
                self.assertIsNotNone(app.engine.claim())
                self.assertEqual(app.engine.receive(event("om_running_followup"))["decision"], "answered")
                self.assertEqual(app.engine.receive(dict(event("om_update"), text="补充：覆盖空 CSV"))["decision"], "continued")
                self.assertEqual(len(app.store.tasks()), 1)
                self.assertEqual(app.store.db.execute("SELECT COUNT(*) FROM outbox WHERE topic='thread.answered'").fetchone()[0], 2)
            finally:
                app.close()

    def test_progress_reads_same_chat_task_without_dispatch_or_model(self):
        calls = []

        def evaluate(_prompt, slow_input):
            calls.append(slow_input.event["external_id"])
            return {"decision": "accepted", "reason": "work requested"}

        with TemporaryDirectory() as tmp:
            app = Application(Path(tmp), self.config(), model_gateway=CallableModelGateway(evaluate), channels=[])
            try:
                created = app.engine.receive(dict(event("om_code"), text="开发一个象棋游戏"))
                claimed = app.engine.claim()
                check = dict(event("om_status"), text="给我当前象棋开发进度", thread_key="feishu:oc_team:om_status")
                result = app.engine.receive(check)
                self.assertEqual(result["decision"], "answered")
                self.assertIsNone(result["task_id"])
                self.assertIn("执行中", result["final_answer"])
                self.assertIn(created["task_id"], result["final_answer"])
                self.assertTrue(app.engine.receive(check)["duplicate"])
                for index, phrase in enumerate(("当前象棋开发进度", "象棋开发进度", "最新象棋的任务状态")):
                    short_query = app.engine.receive(dict(check, external_id=f"om_short_{index}", text=phrase))
                    self.assertEqual(short_query["decision"], "answered")
                    self.assertIsNone(short_query["task_id"])
                    self.assertIn(created["task_id"], short_query["final_answer"])
                same_thread = app.engine.receive(dict(event("om_same"), text="进度怎么样了？"))
                self.assertEqual(same_thread["decision"], "answered")
                self.assertIn("执行中", same_thread["final_answer"])
                self.assertEqual(app.store.poll_assignment_events(claimed["assignment_id"]), [])
                other_chat = app.engine.receive(dict(check, external_id="om_other", thread_key="feishu:oc_other:om_other"))
                self.assertNotIn(created["task_id"], other_chat["final_answer"])
                app.engine.finish_managed(created["task_id"], "ready_for_review", result=json.dumps({"changed_files": []}))
                updated = app.engine.receive(dict(check, external_id="om_updated"))
                self.assertIn("未产生文件变更", updated["final_answer"])
                self.assertNotIn("待验收", updated["final_answer"])
                self.assertEqual(calls, ["om_code"])
                self.assertEqual(len(app.store.tasks()), 1)
                change = app.engine.receive(dict(check, external_id="om_status_feature", text="新增象棋开发进度展示的任务状态"))
                self.assertEqual(change["decision"], "accepted")
                # A ticket mistakenly created by an older router must not hide the real task.
                with app.store.tx() as db:
                    db.execute("UPDATE tasks SET title=? WHERE id=?", ("当前象棋开发进度", change["task_id"]))
                after_legacy = app.engine.receive(dict(check, external_id="om_after_legacy", text="当前象棋开发进度"))
                self.assertIn(created["task_id"], after_legacy["final_answer"])
                self.assertNotIn(change["task_id"], after_legacy["final_answer"])
            finally:
                app.close()

    def test_router_intent_matrix_and_explicit_resume_target(self):
        def evaluate(_prompt, slow_input):
            if slow_input.event["text"] == "这项工作有交付物吗":
                return {"decision": "progress", "subject": "", "reason": "query"}
            return {"decision": "accepted", "reason": "explicit work"}

        with TemporaryDirectory() as tmp:
            app = Application(Path(tmp), self.config(), model_gateway=CallableModelGateway(evaluate), channels=[])
            def send(mid, text, root="om_game"):
                return app.engine.receive(dict(event(mid), text=text, thread_key="feishu:oc_team:" + root))
            try:
                new = send("om_new", "开发中国象棋")
                self.assertEqual(new["decision"], "accepted")
                for mid, text in (("om_fast", "象棋做到哪了"), ("om_model", "这项工作有交付物吗")):
                    result = send(mid, text)
                    self.assertEqual(result["decision"], "answered")
                    self.assertIn("排队中", result["final_answer"])
                claimed = app.engine.claim()
                self.assertIn("执行中", send("om_running", "当前进度")["final_answer"])
                self.assertEqual(app.store.poll_assignment_events(claimed["assignment_id"]), [])
                app.engine.finish_managed(new["task_id"], "blocked", result=json.dumps({"changed_files": []}))
                self.assertIn("已阻断", send("om_blocked", "当前进度")["final_answer"])
                self.assertEqual(send("om_empty", "继续上次的象棋")["decision"], "clarify")
                self.assertEqual(send("om_missing", "继续上次的象棋", "om_missing")["decision"], "clarify")
                self.assertEqual(len(app.store.tasks()), 1)

                mixed = send("om_mixed", "先给我象棋进度，再检查象棋源码", "om_mixed")
                self.assertEqual(mixed["decision"], "inspect")
                self.assertIn(new["task_id"], mixed["final_answer"])
                self.assertEqual(send("om_mixed", "先给我象棋进度，再检查象棋源码", "om_mixed")["final_answer"], mixed["final_answer"])
                claimed = app.engine.claim()
                self.assertNotIn("workspace.write", claimed["mandate"]["permissions"])
                self.assertEqual(claimed["text"], "检查象棋源码")
                app.engine.finish_managed(claimed["id"], "ready_for_review")
                self.assertEqual(app.store.task(claimed["id"])["task"]["status"], "inspection_completed")

                next_work = send("om_next", "实现象棋棋盘", "om_target")
                app.engine.claim()
                app.engine.finish_managed(next_work["task_id"], "ready_for_review", result=json.dumps({
                    "changed_files": ["index.html"], "worktree": tmp,
                }))
                # Stage C requires an explicit amendment to revise a delivered task.
                resumed = send("om_resume", "继续 " + next_work["task_id"] + "，补充棋盘样式", "om_resume")
                self.assertEqual(resumed["decision"], "reopened")
                resumed_task = app.engine.claim()
                self.assertEqual(resumed_task["previous_worktree"], tmp)
                self.assertTrue(resumed_task["resume_required"])
                self.assertIn("实现象棋棋盘", resumed_task["router_plan"])
                self.assertEqual(send("om_cancel", "取消任务 " + resumed_task["id"], "om_cancel")["decision"], "answered")
                self.assertTrue(app.store.task(resumed_task["id"])["task"]["cancel_requested"])
            finally:
                app.close()

    def test_final_answer_validation_and_redaction(self):
        for answer in (None, "", " " * 5, 2, "x" * 2001, "<think>unfinished", "<analysis>private</analysis>"):
            with self.subTest(answer=repr(answer)[:30]), self.assertRaises(ValueError):
                parse_slow_path_output({"decision": "answered", "reason": "qa", "final_answer": answer})
        parsed = parse_slow_path_output(SlowPathDecision("answered", "qa", final_answer="<think>private</think>2"))
        self.assertEqual(parsed.final_answer, "2")
        with TemporaryDirectory() as tmp:
            app = Application(Path(tmp), self.config(), model_gateway=CallableModelGateway(lambda *_: {
                "decision": "answered", "reason": "private reason", "final_answer": "2; token=abcdefgh12345678",
            }), channels=[])
            try:
                result = app.engine.receive(event())
                self.assertNotIn("abcdefgh12345678", result["final_answer"])
                self.assertEqual(app.engine.receive(event())["final_answer"], result["final_answer"])
                self.assertNotIn("abcdefgh12345678", app.store.pending_outbox()[0]["payload"])
            finally:
                app.close()

    def test_unavailable_model_keeps_safe_fallback(self):
        def offline(*_):
            raise ConnectionError("offline")

        with TemporaryDirectory() as tmp:
            app = Application(Path(tmp), self.config(), model_gateway=CallableModelGateway(offline), channels=[])
            try:
                self.assertEqual(app.engine.receive(event())["decision"], "clarify")
                self.assertEqual(app.engine.receive(dict(event("om_fix"), text="修复导出失败"))["decision"], "accepted")
                self.assertEqual(len(app.store.tasks()), 1)
                self.assertEqual(app.store.db.execute("SELECT COUNT(*) FROM outbox WHERE topic='thread.answered'").fetchone()[0], 0)
            finally:
                app.close()


if __name__ == "__main__":
    unittest.main()
