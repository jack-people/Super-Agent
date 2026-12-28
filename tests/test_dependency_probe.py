import json
import subprocess
import unittest
from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory

from super_agent.application.recovery_policy import ACTION_BACKOFF, ACTION_RECOVER
from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.infrastructure.dependency_probe import (
    DOCKER, MODEL_SERVICE, OPENSANDBOX, POSTGRESQL, DependencyProbe, _safe_target,
)

# Placeholder password: the push guard treats explicit placeholders as non-credentials.
PG_DSN = "postgresql://svc:placeholder-password@db.internal:5432/agent"
SBX_DOMAIN = "http://127.0.0.1:8080"
MODEL_ENDPOINT = "https://api.example.test/v1"


def _config(**overrides):
    values = dict(step_delay=0, heartbeat_timeout=5, watchdog_interval=60.0,
                  executor_mode="opensandbox", opensandbox_domain=SBX_DOMAIN,
                  executor_command=("aider", "--version"), workspace_root=".",
                  evaluator_mode="model_gateway", evaluator_endpoint=MODEL_ENDPOINT,
                  dependency_probe_cache_seconds=0)
    values.update(overrides)
    return Config(**values)


class _FakeCursor:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, *_):
        pass

    def fetchone(self):
        return (1,)


class _FakeConnection:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def cursor(self):
        return _FakeCursor()


class _ContextFuture:
    def __init__(self, value):
        self._value = value

    def result(self, timeout=None):
        return self._value


def _by_name(statuses):
    return {s.name: s for s in statuses}


class DependencyProbeTests(unittest.TestCase):
    """Unit behaviour with every transport replaced by an injected fake."""

    def _probe(self, config=None, *, http=None, docker=None, pg=None, database_url=None, env=None):
        return DependencyProbe(
            config or _config(),
            database_url=database_url,
            env=env if env is not None else {"OPEN_SANDBOX_API_KEY": "sandbox-secret-value",
                                             "SUPER_AGENT_LLM_API_KEY": "model-secret-value"},
            http_get=http or (lambda url, headers, timeout: 200),
            docker_runner=docker or (lambda timeout: "27.1.1"),
            postgres_connect=pg or (lambda dsn, timeout: (_ for _ in ()).throw(AssertionError("pg not expected"))),
        )

    def test_docker_probe_requires_a_server_version_within_budget(self):
        with patch("super_agent.infrastructure.dependency_probe.shutil.which", return_value="docker"), \
             patch("super_agent.infrastructure.dependency_probe.subprocess.run") as run:
            for code, stdout, expected in ((0, "27.1.1\n", "27.1.1"), (1, "client", ""),
                                           (0, "<no value>", ""), (0, "", "")):
                run.return_value = subprocess.CompletedProcess([], code, stdout=stdout)
                self.assertEqual(DependencyProbe._run_docker(2.5), expected)
                self.assertEqual(run.call_args.args[0], ["docker", "version", "--format", "{{.Server.Version}}"])
                self.assertEqual(run.call_args.kwargs["timeout"], 2.5)

    def test_all_healthy_when_every_service_answers(self):
        statuses = _by_name(self._probe().statuses(force=True))
        self.assertTrue(statuses[POSTGRESQL].healthy and not statuses[POSTGRESQL].required)
        self.assertEqual(statuses[DOCKER].detail, "server 27.1.1")
        self.assertTrue(statuses[OPENSANDBOX].required and statuses[OPENSANDBOX].healthy)
        self.assertTrue(statuses[MODEL_SERVICE].required and statuses[MODEL_SERVICE].healthy)
        self.assertTrue(self._probe()("connection"))

    def test_only_required_services_are_probed(self):
        simple = DependencyProbe(Config(), env={}, http_get=lambda *a: (_ for _ in ()).throw(AssertionError("no http expected")),
                                 docker_runner=lambda timeout: (_ for _ in ()).throw(AssertionError("no docker expected")))
        statuses = _by_name(simple.statuses(force=True))
        for name in (DOCKER, OPENSANDBOX, MODEL_SERVICE):
            self.assertFalse(statuses[name].required, name)
        self.assertTrue(all(s.healthy for s in statuses.values()))
        self.assertTrue(simple("timeout"))

    def test_postgres_health_uses_a_fresh_connection(self):
        seen = []

        def connect(dsn, timeout):
            seen.append(dsn)
            return _FakeConnection()

        probe = self._probe(pg=connect, database_url=PG_DSN)
        status = _by_name(probe.statuses(force=True))[POSTGRESQL]
        self.assertTrue(status.required and status.healthy)
        self.assertEqual(seen, [PG_DSN])

    def test_postgres_failure_blocks_recovery_and_hides_dsn(self):
        def connect(dsn, timeout):
            raise OSError("connection refused for " + dsn)

        probe = self._probe(pg=connect, database_url=PG_DSN)
        status = _by_name(probe.statuses(force=True))[POSTGRESQL]
        self.assertFalse(status.healthy)
        self.assertFalse(probe("connection"))
        rendered = json.dumps(probe.snapshot(), ensure_ascii=False)
        for private in ("placeholder-password", "db.internal", "svc", "/agent"):
            self.assertNotIn(private, rendered)

    def test_opensandbox_auth_rejection_is_unhealthy(self):
        calls = []

        def http(url, headers, timeout):
            calls.append((url, headers))
            return 401 if url.endswith("/sandboxes") else 200

        probe = self._probe(http=http)
        statuses = _by_name(probe.statuses(force=True))
        self.assertFalse(statuses[OPENSANDBOX].healthy)
        self.assertIn("authentication rejected", statuses[OPENSANDBOX].detail)
        self.assertFalse(probe("connection"))
        self.assertEqual(calls[0][1]["OPEN-SANDBOX-API-KEY"], "sandbox-secret-value")
        self.assertNotIn("sandbox-secret-value", json.dumps(probe.snapshot()))

    def test_model_endpoint_path_and_key_header(self):
        calls = []
        probe = self._probe(http=lambda url, headers, timeout: calls.append((url, headers)) or 200)
        probe.statuses(force=True)
        model_calls = [c for c in calls if "example.test" in c[0]]
        self.assertEqual(model_calls[0][0], "https://api.example.test/v1/models")
        self.assertEqual(model_calls[0][1]["Authorization"], "Bearer model-secret-value")

    def test_model_transport_failure_is_unhealthy(self):
        import urllib.error

        def http(url, headers, timeout):
            if "example.test" in url:
                raise urllib.error.URLError(ConnectionRefusedError())
            return 200

        probe = self._probe(http=http)
        status = _by_name(probe.statuses(force=True))[MODEL_SERVICE]
        self.assertFalse(status.healthy)
        self.assertIn("unreachable", status.detail)

    def test_docker_missing_engine_blocks_opensandbox_recovery(self):
        def slow_docker(timeout):
            raise subprocess.TimeoutExpired("docker", timeout)

        probe = self._probe(docker=slow_docker)
        statuses = _by_name(probe.statuses(force=True))
        self.assertEqual(statuses[DOCKER].detail, "timed out")
        self.assertFalse(probe("connection"))

    def test_remote_opensandbox_does_not_require_local_docker(self):
        probe = self._probe(_config(opensandbox_domain="https://sbx.example.test"),
                            docker=lambda timeout: (_ for _ in ()).throw(AssertionError("docker not expected")))
        self.assertFalse(_by_name(probe.statuses(force=True))[DOCKER].required)

    def test_non_transient_category_skips_network(self):
        probe = self._probe(http=lambda *a: (_ for _ in ()).throw(AssertionError("no network expected")))
        self.assertTrue(probe("zero_change"))
        self.assertTrue(probe("authorization"))

    def test_hanging_probes_are_bounded_by_total_budget(self):
        import threading
        import time

        release = threading.Event()

        def hang(url, headers, timeout):
            release.wait(8)
            return 200

        probe = self._probe(_config(dependency_probe_timeout_seconds=0.5), docker=lambda timeout: "27.1.1")
        probe._http_get = lambda url, headers, timeout: 200 if "example.test" in url else hang(url, headers, timeout)
        started = time.monotonic()
        try:
            statuses = _by_name(probe.statuses(force=True))
            elapsed = time.monotonic() - started
            healthy_during_hang = probe("connection")
        finally:
            release.set()
        self.assertLess(elapsed, 2.5, "probe must respect its total budget even with hung checks")
        self.assertFalse(statuses[OPENSANDBOX].healthy)
        self.assertIn("did not complete", statuses[OPENSANDBOX].detail)
        self.assertFalse(healthy_during_hang)

    def test_results_are_cached_between_calls(self):
        calls = []
        probe = self._probe(_config(dependency_probe_cache_seconds=30),
                            http=lambda url, headers, timeout: calls.append(url) or 200)
        probe.statuses()
        probe.statuses()
        self.assertEqual(len(calls), 2)
        probe.statuses(force=True)
        self.assertEqual(len(calls), 4)

    def test_status_text_never_contains_credentials(self):
        rendered = json.dumps(self._probe().snapshot(), ensure_ascii=False)
        for secret in ("sandbox-secret-value", "model-secret-value", "Bearer"):
            self.assertNotIn(secret, rendered)

    def test_safe_target_strips_path_query_and_userinfo(self):
        self.assertEqual(_safe_target("https://user:pw@api.example.test/v1?x=1"), "https://api.example.test")
        self.assertEqual(_safe_target("http://127.0.0.1:8080/sandboxes"), "http://127.0.0.1:8080")
        self.assertEqual(_safe_target("not a url"), "invalid-url")

    def test_config_validates_probe_settings(self):
        from super_agent.domain.errors import UserError

        with self.assertRaises(UserError):
            Config(dependency_probe_timeout_seconds=0.1)
        with self.assertRaises(UserError):
            Config(dependency_probe_cache_seconds=-1)


class WatchdogIntegrationTests(unittest.TestCase):
    """The probe is wired into Application and drives the recovery decision."""

    def _event(self, external_id):
        from datetime import datetime, timezone
        return {"source": "manual", "external_id": external_id, "repository": "example/demo",
                "actor": "local-user", "kind": "issue", "thread_key": f"web:{external_id}",
                "text": "@super-agent fix export", "addressed": True}

    def _stall(self, app, external_id):
        from datetime import datetime, timedelta, timezone
        from super_agent.application.progress_evidence import FAILURE_CONNECTION
        task_id = app.engine.receive(self._event(external_id))["task_id"]
        aid = app.engine.claim(worker_id="w")["assignment_id"]
        old = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat(timespec="milliseconds")
        with app.store.tx() as db:
            db.execute("UPDATE assignments SET heartbeat_at=?, progress_evidence=? WHERE id=?",
                       (old, json.dumps({"failure_category": FAILURE_CONNECTION}), aid))
        return task_id

    def test_unhealthy_dependency_forces_backoff(self):
        with TemporaryDirectory(prefix="sa-dep-") as tmp:
            app = Application(Path(tmp) / "state", Config(step_delay=0, heartbeat_timeout=5,
                                                          watchdog_interval=60.0, auto_accept=True))
            try:
                self.assertIs(app.watchdog.dependency_probe, app.dependency_probe)
                app.dependency_probe._check_postgres = lambda timeout: self._status(False)
                task_id = self._stall(app, "dep-down")
                actions = app.watchdog.inspect_once()
                self.assertEqual(actions[0]["action"], ACTION_BACKOFF)
                with app.store.tx(write=False) as db:
                    self.assertIsNotNone(db.execute("SELECT next_retry_at FROM tasks WHERE id=?", (task_id,)).fetchone()[0])
            finally:
                app.close()

    def test_healthy_dependencies_allow_immediate_recovery(self):
        with TemporaryDirectory(prefix="sa-dep-") as tmp:
            app = Application(Path(tmp) / "state", Config(step_delay=0, heartbeat_timeout=5,
                                                          watchdog_interval=60.0, auto_accept=True))
            try:
                self._stall(app, "dep-up")
                actions = app.watchdog.inspect_once()
                self.assertEqual(actions[0]["action"], ACTION_RECOVER)
                snapshot = app.dependency_probe.snapshot()
                self.assertTrue(snapshot["healthy"])
            finally:
                app.close()

    def _status(self, healthy):
        from super_agent.infrastructure.dependency_probe import DependencyStatus
        return DependencyStatus(POSTGRESQL, True, healthy, "injected", 0.0)


if __name__ == "__main__":
    unittest.main()
