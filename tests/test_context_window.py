"""Offline checks for worker model discovery, safe budgets and the exact 80% boundary."""
from dataclasses import replace
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.runtime.context.config import ContextSettings, settings_from_config
from super_agent.runtime.context.manager import JITContextManager
from super_agent.runtime.context.model_window import _window_from_list
from super_agent.runtime.context.pressure import encode
from super_agent.runtime.context.storage import ContextStore
from super_agent.runtime.context.working_set import ContextBudgetError
from super_agent.runtime.model_worker import OpenAICompatibleChatClient


class WindowTests(unittest.TestCase):
    def setUp(self):
        self.config = Config(context_management_enabled=True, executor_model="worker",
                             evaluator_model="other", evaluator_endpoint="https://other.example/v1")
        self.client = OpenAICompatibleChatClient(
            endpoint="https://host.example/prefix/v1/chat/completions",
            api_key="", model="worker", max_tokens=16384)
        opener = patch("super_agent.runtime.context.model_window.build_opener")
        self.get = opener.start().return_value.open
        self.addCleanup(opener.stop)

    def settings(self, payload, **options):
        self.get.return_value = BytesIO(json.dumps(payload).encode())
        return settings_from_config(replace(self.config, **options), client=self.client)

    def manager(self, settings):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = ContextStore.sqlite(Path(tmp.name) / "test.sqlite")
        self.addCleanup(store.close)
        manager = JITContextManager(store, settings, task_id="job", owner="local")
        manager.start_task(task_id="job", goal="read", constraints=[], acceptance=[],
                           user_prompt="read", instruction_event_id="init",
                           first_step={"id": "S1", "objective": "read"})
        manager.sync_instructions()
        return manager

    def test_worker_endpoint_and_model_change(self):
        catalog = {"data": [{"id": "other", "max_model_len": 40960},
                            {"id": "worker", "context_window": 1048576, "max_output_tokens": 393216}]}
        settings = self.settings(catalog)
        request = self.get.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.full_url, "https://host.example/prefix/v1/models")
        self.assertIsNone(request.data)
        self.assertFalse(request.has_header("Authorization"))
        self.assertEqual(settings.window_source, "provider_metadata")
        self.assertEqual(settings.effective_target(), 1031936)
        self.client.model = "other"
        self.assertEqual(self.settings(catalog).effective_target(), 24320)

    def test_live_value_beats_spec_and_respects_configured_limits(self):
        self.client.endpoint = "https://api.deepseek.com"
        self.client.model = "deepseek-v4-flash"
        catalog = {"data": [{"id": "deepseek-flash", "context_window": 65536}]}
        settings = self.settings(catalog, context_provider_window_tokens=1048576)
        self.assertEqual(self.get.call_args.args[0].full_url, "https://api.deepseek.com/models")
        self.assertEqual(settings.effective_target(), 48896)
        limited = self.settings(catalog, context_provider_window_tokens=32768,
                                context_reserve_tokens=20480)
        self.assertEqual(limited.effective_target(), 12032)
        self.assertEqual(limited.window_source, "configured")
        self.assertEqual(self.settings(catalog, context_target_tokens=16000).effective_target(), 16000)
        self.assertEqual(self.settings(catalog, context_target_tokens=8192).effective_target(), 8192)
        with self.assertRaises(UserError):
            replace(self.config, context_target_tokens=1)

    def test_unavailable_catalog_fallback_is_scoped_to_deployment(self):
        self.client.endpoint = "https://api.deepseek.com/v1"
        self.client.model = "deepseek-flash"
        self.get.side_effect = TimeoutError()
        settings = settings_from_config(self.config, client=self.client)
        self.assertEqual((settings.window_source, settings.provider_window_tokens),
                         ("model_spec", 1048576))
        self.client.endpoint = "https://api.deepseek.com.example/v1"
        fallback = settings_from_config(self.config, client=self.client)
        self.assertEqual((fallback.window_source, fallback.provider_window_tokens), ("fallback", 32768))
        self.assertEqual(fallback.effective_target(), 16128)
        self.assertEqual(self.settings({}, context_provider_window_tokens=90000).effective_target(), 73360)

    def test_no_network_offline_or_when_disabled(self):
        settings_from_config(self.config)
        settings_from_config(replace(self.config, context_management_enabled=False), client=self.client)
        self.get.assert_not_called()

    def test_invalid_metadata_and_unrelated_models_are_ignored(self):
        for bad in (None, True, "128K", 0, -1, 9.7, 2**64):
            payload = {"data": [None, {"id": "wrong", "context_window": 65536},
                                {"id": "worker", "max_output_tokens": 8192, "context_length": bad}]}
            self.assertEqual(self.settings(payload).window_source, "fallback")
        self.get.return_value = BytesIO(b"not json")
        self.assertEqual(settings_from_config(self.config, client=self.client).window_source, "fallback")

    def test_local_loaded_context_takes_priority(self):
        self.client.endpoint = "http://localhost:1234/v1"
        loaded = {"models": [{"key": "worker", "max_context_length": 131072, "loaded_instances": [
            {"id": "a", "config": {"context_length": 65536}},
            {"id": "b", "config": {"context_length": 24576}}]}]}
        self.assertEqual(self.settings(loaded).provider_window_tokens, 24576)
        self.assertEqual(self.get.call_args.args[0].full_url, "http://localhost:1234/api/v1/models")
        self.assertEqual(_window_from_list(loaded, "a"), 65536)
        self.client.endpoint = "http://localhost:11434/v1"
        self.assertEqual(self.settings({"models": [{"model": "worker:latest", "context_length": 8192}]})
                         .provider_window_tokens, 8192)
        self.assertEqual(self.get.call_args.args[0].full_url, "http://localhost:11434/api/ps")

    def test_loaded_limit_beats_theoretical_maximum_and_legacy_input_ceiling(self):
        payload = {"data": [{"id": "worker", "max_context_length": 131072,
                             "loaded_context_length": 24576}]}
        settings = self.settings(payload, context_target_tokens=16000)
        self.assertEqual(settings.effective_target(), 7936)

    def test_small_window_never_gets_an_artificial_input_floor(self):
        settings = self.settings({"data": [{"id": "worker", "context_window": 16384}]})
        self.assertEqual(settings.effective_target(), 0)
        self.assertEqual(ContextSettings(provider_window_tokens=4400).effective_target(), 48)
        with self.assertRaises(ContextBudgetError) as caught:
            self.manager(settings).before_request([{"role": "system", "content": "rules"},
                                                   {"role": "user", "content": "read"}], [], 1)
        self.assertEqual(caught.exception.metrics["context_window_tokens"], 16384)
        self.assertEqual(caught.exception.metrics["reserve_tokens"], 16384)

    def test_trigger_only_at_rounded_up_80_percent_and_recalibrates(self):
        settings = self.settings({"data": [{"id": "worker", "context_window": 1048576}]})
        manager = self.manager(settings)
        hook = manager.builder.pressure
        ref = manager.record_tool(call_id="a", name="read_file", args={},
                                  result="test material", step_id="S1")["info_id"]
        messages = [{"role": "tool", "content": encode({"context_ref": ref, "preview": "test material"})}]
        metrics, reviews = {}, []
        hook.prepare(messages, manager.state, set(), lambda _: 825548, self.fail, metrics)
        self.assertEqual(metrics["pressure_threshold"], 825549)
        hook.prepare(messages, manager.state, set(), lambda _: 825549, reviews.append, metrics)
        self.assertEqual(len(reviews), 1)
        hook.calibrate(1024, 512)
        request = manager.before_request([{"role": "system", "content": "rules"},
                                          {"role": "user", "content": "read"}], [], 2, review=self.fail)
        self.assertEqual(request.metrics["target_tokens"], 515968)
        self.assertEqual(request.metrics["pressure_threshold"], 412775)
        self.get.assert_called_once()
