"""Phase 5 item 4: chain-of-recall tests."""
import unittest

from super_agent.application.chain_recall import (
    ARTIFACT,
    EVENT,
    PUBLIC_OWNER,
    REVIEW,
    THREAD,
    TICKET,
    WORK,
    ReferenceNode,
    chain_recall,
)


def _n(nid, kind=EVENT, refs=(), owner=PUBLIC_OWNER, repo="org/repo", stale=False, summary="s"):
    return ReferenceNode(
        id=nid, kind=kind, summary=summary, ref_ids=tuple(refs),
        owner_actor=owner, repository=repo, stale=stale,
    )


class NodeContractTests(unittest.TestCase):
    def test_unknown_kind_rejected(self):
        with self.assertRaises(ValueError):
            _n("x", kind="bogus")

    def test_empty_id_rejected(self):
        with self.assertRaises(ValueError):
            _n("")

    def test_serialization_redacts(self):
        node = _n("e1", summary="hello sk-abcdefghijklmnop world")
        data = node.to_dict()
        self.assertNotIn("sk-abcdefghijklmnop", data["summary"])
        self.assertEqual(data["id"], "e1")
        self.assertEqual(data["ref_ids"], [])


class RecallTests(unittest.TestCase):
    def test_multi_hop_expansion(self):
        graph = {
            "e1": [_n("t1", THREAD, ["w1"])],
            "t1": [_n("k1", TICKET, ["a1"])],
            "w1": [],
            "k1": [_n("a1", ARTIFACT)],
            "a1": [],
        }
        result = chain_recall(
            [_n("e1", EVENT, ["t1"])], lambda n: graph.get(n.id, []),
            actor="alice", repository="org/repo", max_depth=4, max_nodes=10,
        )
        ids = [n["id"] for n in result.nodes]
        self.assertEqual(ids[:3], ["e1", "t1", "k1"])
        self.assertIn("a1", ids)
        self.assertEqual(result.depth_reached, 3)

    def test_summary_contains_next_hop_ids(self):
        result = chain_recall(
            [_n("e1", EVENT, ["t1", "t2"])], lambda n: [],
            actor="alice", repository="org/repo",
        )
        self.assertEqual(result.nodes[0]["ref_ids"], ["t1", "t2"])
        self.assertNotIn("full_content", result.nodes[0])

    def test_max_depth(self):
        graph = {f"n{i}": [_n(f"n{i+1}")] for i in range(6)}
        graph["n6"] = []
        result = chain_recall(
            [_n("n0")], lambda n: graph.get(n.id, []),
            actor="alice", repository="org/repo", max_depth=2,
        )
        self.assertLessEqual(result.depth_reached, 2)
        self.assertEqual(len(result.nodes), 3)  # n0, n1, n2 -- stops at depth boundary
        # No nodes beyond max_depth were admitted; no truncation flag needed.
        self.assertTrue(all(n["id"] in {"n0", "n1", "n2"} for n in result.nodes))

    def test_max_nodes(self):
        graph = {f"n{i}": [_n(f"n{i+1}")] for i in range(20)}
        result = chain_recall(
            [_n("n0")], lambda n: graph.get(n.id, []),
            actor="alice", repository="org/repo", max_depth=30, max_nodes=4,
        )
        self.assertEqual(len(result.nodes), 4)
        self.assertTrue(result.truncated)
        self.assertTrue(any(s["reason"] == "node_limit" for s in result.skipped))

    def test_token_budget(self):
        graph = {f"n{i}": [_n(f"n{i+1}", summary="x" * 200)] for i in range(10)}
        result = chain_recall(
            [_n("n0", summary="y" * 200)], lambda n: graph.get(n.id, []),
            actor="alice", repository="org/repo", max_depth=20, max_nodes=20,
            token_budget=100,
        )
        self.assertLessEqual(result.tokens, 100)
        self.assertTrue(result.truncated)
        self.assertTrue(any(s["reason"] == "budget" for s in result.skipped))

    def test_loop_protection(self):
        graph = {"a": [_n("b")], "b": [_n("a")]}
        result = chain_recall(
            [_n("a")], lambda n: graph.get(n.id, []),
            actor="alice", repository="org/repo", max_depth=8,
        )
        self.assertEqual(len(result.nodes), 2)
        self.assertTrue(any(s["reason"] == "loop" for s in result.skipped))

    def test_cross_user_filtered(self):
        graph = {"e1": [_n("bob-thread", owner="bob")]}
        result = chain_recall(
            [_n("e1")], lambda n: graph.get(n.id, []),
            actor="alice", repository="org/repo",
        )
        self.assertEqual([n["id"] for n in result.nodes], ["e1"])
        self.assertTrue(any(s["reason"] == "owner" for s in result.skipped))

    def test_public_owner_included(self):
        result = chain_recall([_n("public", owner=PUBLIC_OWNER)], lambda n: [],
                              actor="alice", repository="org/repo")
        self.assertEqual(len(result.nodes), 1)

    def test_stale_artifact_filtered_by_default(self):
        result = chain_recall(
            [_n("e1", EVENT, ["old-artifact"])],
            lambda n: [_n("old-artifact", ARTIFACT, stale=True)] if n.id == "e1" else [],
            actor="alice", repository="org/repo",
        )
        self.assertTrue(any(s["reason"] == "stale" for s in result.skipped))
        self.assertNotIn("old-artifact", [n["id"] for n in result.nodes])

    def test_allow_stale_includes_with_flag(self):
        result = chain_recall(
            [_n("old", ARTIFACT, stale=True)], lambda n: [],
            actor="alice", repository="org/repo", allow_stale=True,
        )
        self.assertEqual([n["id"] for n in result.nodes], ["old"])

    def test_cross_repo_filtered(self):
        graph = {"e1": [_n("other", repo="other/repo")]}
        result = chain_recall(
            [_n("e1")], lambda n: graph.get(n.id, []),
            actor="alice", repository="org/repo",
        )
        self.assertTrue(any(s["reason"] == "repo" for s in result.skipped))

    def test_empty_seeds(self):
        result = chain_recall([], lambda n: [], actor="alice", repository="org/repo")
        self.assertEqual(result.nodes, [])
        self.assertFalse(result.truncated)

    def test_broken_neighbors_does_not_abort(self):
        def bad(n):
            raise RuntimeError("graph error")

        result = chain_recall([_n("e1")], bad, actor="alice", repository="org/repo")
        self.assertEqual([n["id"] for n in result.nodes], ["e1"])
        self.assertTrue(any(s["reason"] == "neighbors_error" for s in result.skipped))

    def test_negative_limits_rejected(self):
        with self.assertRaises(ValueError):
            chain_recall([], lambda n: [], actor="a", repository="r", max_depth=-1)

    def test_serialization(self):
        result = chain_recall([_n("e1", REVIEW)], lambda n: [],
                              actor="alice", repository="org/repo")
        data = result.to_dict()
        self.assertIn("nodes", data)
        self.assertIn("truncated", data)
        self.assertIn("tokens", data)
        self.assertEqual(data["depth_reached"], 0)

    def test_mixed_reference_kinds(self):
        seeds = [_n("e1", EVENT, ["t1"]), _n("w1", WORK, ["a1"])]
        graph = {"e1": [_n("t1", THREAD)], "t1": [], "w1": [_n("a1", ARTIFACT)], "a1": []}
        result = chain_recall(seeds, lambda n: graph.get(n.id, []),
                              actor="alice", repository="org/repo")
        self.assertEqual({n["kind"] for n in result.nodes}, {"event", "thread", "work", "artifact"})


class RecallExperimentTests(unittest.TestCase):
    def test_recall_experiment(self):
        from super_agent.evaluation import run_recall_experiment

        exp = run_recall_experiment()
        self.assertEqual(exp.chain_length, 8)
        self.assertEqual(exp.recalled_in_budget, 8)
        self.assertGreaterEqual(exp.loops_skipped, 1)
        self.assertLessEqual(exp.tokens_used, 1200)
        self.assertIn("note", exp.to_dict())


if __name__ == "__main__":
    unittest.main()
