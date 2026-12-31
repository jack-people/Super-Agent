"""Cross-task resources without shared projects, browsers, tests or verdicts."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Lock
import unittest
from unittest.mock import Mock, patch

from super_agent.config import Config
from super_agent.runtime import verification_environment as environments
from super_agent.runtime import verification_kit as kit
from super_agent.runtime.dashboard_dom import BROWSER_IMAGE
from super_agent.runtime.delivery_review import _PROBE_ARGV
from super_agent.runtime.review_loop import _batch_evidence


class BlankClient:
    def __init__(self):
        self.lock = Lock()
        self.images = []
        self.contents = {}
        self.verification_environments = environments.VerificationEnvironments(self)

    def create_sandbox(self, *, image, timeout_seconds, network_policy, env):
        assert network_policy == "deny_all" and env == {}
        with self.lock:
            self.images.append((image, timeout_seconds))
            key = str(len(self.images))
            self.contents[key] = {}
            return key

    def delete_sandbox(self, key):
        self.verification_environments.release(key)
        with self.lock:
            del self.contents[key]


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.client = BlankClient()
        self.pool = self.client.verification_environments
        self.addCleanup(self.pool.close)

    def test_checkout_transfers_once_even_when_another_task_is_still_running(self):
        first = environments.acquire(Config(), self.client)
        self.client.contents[first]["private"] = b"one"
        spare = self.pool._spare[1].result(timeout=5)
        second = environments.acquire(Config(), self.client)
        self.assertEqual(second, spare)
        self.assertNotEqual(first, second)
        self.assertEqual(self.client.contents[second], {})
        self.pool.close()
        self.assertEqual(set(self.client.contents), {first, second})
        self.assertEqual(self.client.contents[first]["private"], b"one")
        with self.assertRaises(RuntimeError):
            environments.acquire(Config(), self.client)

    def test_concurrent_owners_and_image_or_lease_mismatch(self):
        def checkout(i):
            image = "image-" + str(i % 3)
            seconds = 200 + i % 2
            sid = self.pool.acquire(image, seconds)
            self.assertEqual(self.client.images[int(sid)-1], (image, seconds))
            return sid
        with ThreadPoolExecutor(max_workers=6) as workers:
            ids = set(workers.map(checkout, range(24)))
        self.assertEqual(len(ids), 24)
        self.pool.close()
        self.assertEqual(set(self.client.contents), ids)

    def test_unlimited_tasks_use_renewable_not_permanent_spares(self):
        self.client.renew_sandbox = Mock()
        config = Config(opensandbox_timeout_seconds=None)
        first = environments.acquire(config, self.client)
        spare = self.pool._spare[1].result(timeout=5)
        self.client.delete_sandbox(first)
        second = environments.acquire(config, self.client)
        self.assertEqual(second, spare)
        self.assertTrue(all(seconds for _, seconds in self.client.images))
        self.assertNotIn(first, self.pool._renewals)
        self.pool._renewals[second].cancel()
        self.pool._renew(second)
        self.client.renew_sandbox.assert_called_once_with(second, environments._RENEWABLE_SECONDS)
        self.client.delete_sandbox(second)
        self.pool._renew(second)
        self.assertEqual(self.client.renew_sandbox.call_count, 1)

    def test_disable_short_and_custom_transport(self):
        for config in (Config(verifier_prewarm=False), Config(opensandbox_timeout_seconds=90),
                       Config(verifier_prewarm=False, opensandbox_timeout_seconds=None)):
            environments.acquire(config, self.client)
            self.assertIsNone(self.pool._spare)
        other = Mock()
        environments.acquire(Config(), other)
        other.create_sandbox.assert_called_once_with(image=Config().opensandbox_image, timeout_seconds=300,
                                                    network_policy="deny_all", env={})

    def test_expired_or_failed_spare_never_becomes_a_verdict(self):
        self.pool.acquire("a", 300)
        spare = self.pool._spare[1]
        sid = spare.result(timeout=5)
        self.pool._expire(spare)
        self.pool._worker.submit(lambda: None).result(timeout=5)
        self.assertNotIn(sid, self.client.contents)
        with patch.object(self.client, "create_sandbox", side_effect=RuntimeError("unavailable")):
            self.pool._prime(("a", 300))
            self.assertIsInstance(self.pool._spare[1].exception(timeout=5), RuntimeError)
        self.assertNotEqual(self.pool.acquire("a", 300), sid)

    def test_final_judgement_gets_outcomes_and_never_a_method_review(self):
        proof = dict(trials=[dict(actual=[1], observations=dict(preparation=dict(
            driver="hidden", executed=2)))], attempts=[dict(reason="irrelevant")])
        evidence = dict(independent_checks=[dict(profile="functional_AC01", output="real",
                        test_code="private", method_review={"decision": "reject"}, contract_evidence=proof)],
                        evidence_ids=["functional_AC01"])
        before = deepcopy(evidence)
        result = _batch_evidence(evidence, [dict(id="AC01")])
        self.assertEqual(evidence, before)
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn("hidden", json.dumps(result))
        self.assertNotIn("method_review", json.dumps(result))
        self.assertEqual(result["independent_checks"][0]["contract_evidence"]["trials"],
                         [dict(actual=[1], observations=dict(preparation=dict(executed=2)))])

    def test_offline_tools_loaded_without_project_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "data.json").write_bytes(b'{"value":7}')
            (root / "_sa_independent_case.py").write_text(
                "from sa_testkit import read_json, measure, observe\n"
                "def verify():\n"
                "    v, elapsed = measure(read_json, 'data.json')\n"
                "    assert elapsed >= 0 and observe('actual', v['value']) == 7\n", encoding="utf8")
            run = subprocess.run([sys.executable, *_PROBE_ARGV[1:]], cwd=root,
                                 capture_output=True, text=True, timeout=20)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(json.loads(run.stdout)["value"], 7)
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["_sa_independent_case.py", "data.json"])

    def test_request_uses_wsgi_without_a_listener(self):
        def app(env, start):
            self.assertEqual((env["PATH_INFO"], env["QUERY_STRING"]), ("/count", "id=3"))
            self.assertEqual(env["HTTP_ACCEPT"], "text/plain")
            start("201 Created", [("Content-Type", "text/plain")])
            return [env["wsgi.input"].read()]
        code, _, data = kit.request(app, "/count?id=3", "POST", b"ok", {"Accept": "text/plain"})
        self.assertEqual((code, data), (201, b"ok"))

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_node_bridge(self):
        js = "console.log(JSON.stringify(JSON.parse(require('fs').readFileSync(0,'utf8')).value+1))"
        self.assertEqual(kit.node(js, {"value": 8}), 9)

    @unittest.skipUnless(os.environ.get("SA_TEST_DASHBOARD_DOM") == "1", "needs offline browser image")
    def test_separate_tasks_cannot_read_each_others_files_in_the_real_pool(self):
        from super_agent.runtime.opensandbox_executor import OpenSandboxSdkClient
        sdk = OpenSandboxSdkClient(domain=os.environ["SA_TEST_DOM_DOMAIN"],
                                   api_key=os.environ.get("SA_TEST_DOM_KEY", ""))
        self.addCleanup(sdk.close)
        cfg = Config(opensandbox_image=BROWSER_IMAGE, opensandbox_timeout_seconds=None)
        first = environments.acquire(cfg, sdk)
        try:
            sdk.upload_files(first, {"only-first.txt": b"sentinel"})
            spare = sdk.verification_environments._spare[1].result(timeout=50)
            second = environments.acquire(cfg, sdk)
            try:
                self.assertEqual(second, spare)
                self.assertNotEqual(first, second)
                sdk.renew_sandbox(second, 300)
                source = ("import sa_testkit as k\nfrom pathlib import Path\n"
                          "assert not Path('only-first.txt').exists()\n"
                          "assert k.node('console.log(17)') == 17\n")
                answer = sdk.run_command(second, ["python", "-I", "-B", "-c", environments.toolkit() + source],
                                         "/workspace", 30)
                self.assertEqual(answer["exit_code"], 0, answer.get("stderr"))
            finally:
                sdk.delete_sandbox(second)
        finally:
            sdk.delete_sandbox(first)
