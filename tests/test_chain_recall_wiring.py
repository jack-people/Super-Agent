"""Chain-of-recall wired into the live Router evaluation path (Phase 6 item 2)."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from super_agent.adapters.models import CallableModelGateway
from super_agent.application.chain_recall import StorageReferenceGraph
from super_agent.application.context_builder import ThreadContextBuilder, estimate_tokens
from super_agent.bootstrap.application import Application
from super_agent.config import Config

REPO = "example/demo"
HISTORY_ACTOR = "alice"
OTHER_ACTOR = "bob"


def _gateway(answers, captured):
    def fn(prompt_bundle, slow_input):
        captured.append(prompt_bundle)
        return answers[len(captured) - 1] if len(answers) >= len(captured) else answers[-1]

    return CallableModelGateway(fn, model_name="recording")


def _event(external_id, text, *, actor=HISTORY_ACTOR, repository=REPO):
    return {"source": "manual", "external_id": external_id, "repository": repository, "actor": actor,
            "kind": "issue", "thread_key": f"web:{external_id}", "text": text, "addressed": True}


def _seed_history(app, suffix, *, repository=REPO, actor=HISTORY_ACTOR, artifact_assignment="succeeded",
                  memory=True, keyword="exportreport", title=None):
    """Insert a finished ticket with an attempt, an artifact and an approved memory entry."""
    stamp = "2026-12-14T10:00:00.000+00:00"
    thread_id, event_id, task_id, assignment_id = (f"{suffix}-{part}" for part in ("thread", "event", "task", "asg"))
    with app.store.tx() as db:
        db.execute("INSERT INTO threads(id,external_key,title,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                   (thread_id, f"web:{suffix}-hist", f"{keyword} 历史话题", "done", stamp, stamp))
        db.execute("INSERT INTO events(id,source,external_id,repository,payload,decision,reason,task_id,created_at) "
                   "VALUES(?,?,?,?,?,?,?,?,?)",
                   (event_id, "manual", f"{suffix}-hist", repository, "{}", "accepted", "accepted for implementation",
                    task_id, stamp))
        db.execute("INSERT INTO tasks(id,event_id,repository,actor,title,text,status,created_at,updated_at,result) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (task_id, event_id, repository, actor, title or f"{keyword} 导出功能", "please build the export tool",
                    "ready_for_review", stamp, stamp,
                    json.dumps({"summary": "built the export tool", "changed_files": [f"src/{keyword}.py"]})))
        db.execute("INSERT INTO tickets(id,thread_id,status,created_at,updated_at) VALUES(?,?,?,?,?)",
                   (task_id, thread_id, "ready_for_review", stamp, stamp))
        db.execute("INSERT INTO thread_events(thread_id,event_id,kind,received_at) VALUES(?,?,?,?)",
                   (thread_id, event_id, "trigger", stamp))
        db.execute("INSERT INTO assignments(id,ticket_id,executor_type,worker_id,status,attempt_no,started_at,"
                   "heartbeat_at,ended_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (assignment_id, task_id, "simulation", "w1", artifact_assignment, 1, stamp, stamp, stamp, stamp))
        db.execute("INSERT INTO artifacts(id,ticket_id,assignment_id,uri,kind,created_at) VALUES(?,?,?,?,?,?)",
                   (f"{suffix}-art", task_id, assignment_id, f"C:/state/private/{suffix}/report.patch", "patch", stamp))
        if memory:
            db.execute("INSERT INTO memory_entries(id,repository,kind,title,content,source_ticket_id,source_thread_id,"
                       "status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (f"{suffix}-mem", repository, "lesson", "导出需保留表头", "keep the header row",
                        task_id, thread_id, "approved", stamp, stamp))
    return {"thread": thread_id, "task": task_id, "assignment": assignment_id}


class ChainRecallWiringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix="sa-chain-")
        self.captured = []
        self.answer = {"intent": "question", "reason": "informational", "final_answer": "ok", "confidence": 0.9}
        self.app = Application(Path(self.tmp.name) / "state",
                               Config(step_delay=0, repository=REPO, allowed_actors=(HISTORY_ACTOR, OTHER_ACTOR),
                                      evaluator_mode="model_gateway", evaluator_fallback_to_rules=False),
                               model_gateway=_gateway([self.answer], self.captured))

    def tearDown(self):
        self.app.close()
        self.tmp.cleanup()

    def _last_project_memory(self):
        self.assertTrue(self.captured, "the model gateway was not called")
        payload = json.loads(self.captured[-1]["user_prompt"])
        return payload.get("project_memory") or {}

    def test_router_prompt_includes_cross_thread_history(self):
        ids = _seed_history(self.app, "a")
        # A second, unrelated ticket in another thread exists but shares no token with the trigger.
        _seed_history(self.app, "z", keyword="inventorysync", title="inventorysync 库存同步工具", memory=False)
        self.app.engine.receive(_event("new-1", "exportreport 导出现在支持表头了吗"))

        chain = self._last_project_memory().get("chain") or []
        kinds = {node["kind"] for node in chain}
        for kind in ("ticket", "attempt", "artifact", "review", "thread", "event"):
            self.assertIn(kind, kinds)
        summaries = " ".join(node["summary"] for node in chain)
        self.assertIn("exportreport 导出功能", summaries)
        self.assertIn("report.patch", summaries)
        self.assertIn("导出需保留表头", summaries)
        # Only history related to the trigger is expanded.
        self.assertNotIn("inventorysync", summaries)
        # Local state-directory paths never reach the model; ids are kind-prefixed.
        self.assertNotIn("C:/state/private", json.dumps(self._last_project_memory(), ensure_ascii=False))
        self.assertEqual([n["id"] for n in chain if n["kind"] == "thread"], [f"thread:{ids['thread']}"])

    def test_unrelated_history_actor_is_isolated(self):
        _seed_history(self.app, "own", actor=HISTORY_ACTOR)
        _seed_history(self.app, "priv", actor="carol", keyword="exportreport")
        self.app.engine.receive(_event("new-2", "exportreport status", actor=HISTORY_ACTOR))

        chain = self._last_project_memory().get("chain") or []
        summaries = " ".join(node["summary"] for node in chain)
        self.assertIn("own", summaries)
        self.assertIn("exportreport", summaries)
        # Carol is outside the trust boundary, so her ticket is only expanded for its own actor.
        self.assertNotIn("priv-task", [n["id"] for n in chain])
        self.assertNotIn("carol", json.dumps(self._last_project_memory(), ensure_ascii=False))

    def test_other_repository_history_is_never_recalled(self):
        _seed_history(self.app, "x", repository="other/repo", keyword="exportreport")
        self.app.engine.receive(_event("new-3", "exportreport status"))
        self.assertNotIn("chain", self._last_project_memory())

    def test_failed_attempt_artifact_is_stale_and_skipped(self):
        _seed_history(self.app, "stale", artifact_assignment="failed")
        self.app.engine.receive(_event("new-4", "exportreport status"))
        chain = self._last_project_memory().get("chain") or []
        self.assertFalse(any("report.patch" in node["summary"] for node in chain))

    def test_chain_can_be_disabled_and_budgeted(self):
        _seed_history(self.app, "d")
        self.app.engine.config = Config(**{**self.app.engine.config.__dict__, "chain_recall_enabled": False})
        self.app.memory.config = self.app.engine.config
        self.app.engine.router.config = self.app.engine.config
        self.app.engine.receive(_event("new-5", "exportreport status"))
        self.assertNotIn("chain", self._last_project_memory())

    def test_prompt_budget_trims_chain_first(self):
        _seed_history(self.app, "b1")
        _seed_history(self.app, "b2", keyword="exportreport")
        _seed_history(self.app, "b3", keyword="exportreport")
        self.app.engine.receive(_event("new-6", "exportreport status"))
        memory = self._last_project_memory()
        budget = self.captured[-1]["context_budget"]["allocated"]["project_memory"]
        self.assertLessEqual(estimate_tokens(json.dumps(memory, ensure_ascii=False)), budget + 8)
        self.assertTrue(memory.get("related_tickets"))
        trimmed = ThreadContextBuilder._trim_project_memory(memory, 120)
        self.assertEqual(trimmed.get("chain"), [])
        self.assertTrue(trimmed is not None)
        self.assertLessEqual(estimate_tokens(json.dumps(trimmed, ensure_ascii=False)), 120 + 8)

    def test_graph_lookup_is_repository_scoped(self):
        ids = _seed_history(self.app, "g")
        graph = StorageReferenceGraph(self.app.store, repository=REPO, shared_actors=(HISTORY_ACTOR, OTHER_ACTOR))
        seed = graph.ticket_seeds([ids["task"]])
        self.assertEqual(len(seed), 1)
        neighbours = graph.neighbors(seed[0])
        self.assertGreaterEqual(len(neighbours), 4)
        wrong = StorageReferenceGraph(self.app.store, repository="else/where", shared_actors=())
        self.assertEqual(wrong.ticket_seeds([ids["task"]]), [])
        self.assertEqual(wrong.ticket_seeds([None, ""]), [])

    def test_attempt_artifact_and_review_link_back_to_their_ticket(self):
        ids = _seed_history(self.app, "back")
        graph = StorageReferenceGraph(self.app.store, repository=REPO, shared_actors=(HISTORY_ACTOR, OTHER_ACTOR))
        seed = graph.ticket_seeds([ids["task"]])[0]
        children = {node.kind: node for node in graph.neighbors(seed)}
        for kind in ("attempt", "artifact", "review"):
            back = graph.neighbors(children[kind])
            self.assertEqual([node.id for node in back], [f"ticket:{ids['task']}"], kind)
        event = [n for n in graph.neighbors(children["thread"]) if n.kind == "event"][0]
        self.assertEqual([n.id for n in graph.neighbors(event)], [f"ticket:{ids['task']}"])
        # Back-references into another repository resolve to nothing.
        foreign = StorageReferenceGraph(self.app.store, repository="else/where", shared_actors=())
        self.assertEqual(foreign.neighbors(children["attempt"]), [])
        self.assertEqual(foreign.neighbors(children["review"]), [])


if __name__ == "__main__":
    unittest.main()
