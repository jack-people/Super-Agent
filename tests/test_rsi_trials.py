"""Exercise all three outcomes without depending on machine timing."""
import unittest

from super_agent.rsi import bundles, impact, trials


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.protocol = dict(topics={"sample": 4}, seed=403, repeats=3, A=25, B=10, concurrency=2, max_batch=4,
                             max_extra_calls=0, min_gain=0.1, bootstrap=100)
        self.rows = []
        for sample in trials.schedule(self.protocol, "sample"):
            traces = {}
            for side, latency in (("A", 80), ("B", 60)):
                traces[side] = dict(window_ms=self.protocol[side], requests=[{}], events=[
                    dict(id=f"{sample['topic']}-{n}", scheduled_ms=delay, latency_ms=latency,
                         decision="inspect", fallback="") for n, delay in enumerate(sample["arrivals"])])
            self.rows.append(dict(sample=sample, traces=traces, peak=[1, 1], max_batch=4))

    def judge(self):
        return trials.evaluate(self.protocol, "sample", self.rows)

    def test_gain_alone_is_insufficient(self):
        self.assertEqual(self.judge()["verdict"], "passed")
        self.rows[-1]["traces"]["B"]["requests"].append({})
        self.assertEqual(self.judge()["reason"], "extra_calls")
        self.rows[0]["traces"]["B"]["events"][0]["decision"] = "wrong"
        self.assertEqual(self.judge()["reason"], "routing")

    def test_missing_pairs_and_zero_samples(self):
        self.rows.pop()
        self.assertEqual(self.judge()["verdict"], "inconclusive")
        self.rows.clear()
        self.assertEqual(self.judge()["verdict"], "inconclusive")

    def test_candidate_is_strict_data_not_a_program(self):
        for raw in (b'{}', b'[]', b'{"batching_wait_ms":10.0}', b'{"batching_wait_ms":true}',
                    b'{"batching_wait_ms":99, "batching_wait_ms":10}', b'{"batching_wait_ms":10,"grant":true}'):
            with self.assertRaises(ValueError):
                bundles.window(raw)
        self.assertEqual(bundles.window(b'{"batching_wait_ms":10}'), 10)

    def test_risk_floors_and_real_scope(self):
        for n, result in enumerate((impact.assess(), impact.assess([impact.TARGET], isolated=True),
                                    impact.assess(["skills/example.md"], local=True),
                                    impact.assess(keys=["batching_wait_ms"]),
                                    impact.assess(["super_agent/rsi/trials.py"], predicted=1))):
            self.assertEqual(result["level"], n)
        self.assertEqual(impact.assess(["external/dynamic"])["action"], "deny")
        self.assertEqual(impact.assess([impact.TARGET], isolated=True, previous=3)["level"], 3)
        for path in ("../bad", "C:/bad", "dir\\escape", "/abs", "dir/./alias"):
            with self.assertRaises(ValueError):
                impact.assess([path])
        with self.assertRaises(ValueError):
            impact.scope({**bundles.BASE, impact.TARGET: b"{}", ".hidden": b""}, bundles.BASE)
