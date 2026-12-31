"""R0: preserve the legacy API and ordinary V2 probe generation."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from super_agent.rsi.engine import RSIEngine
from super_agent.runtime.step_verifier import replay_legacy_cases, verify_step_cases


class Compatibility(unittest.TestCase):
    def test_manual_metrics_are_advisory(self):
        store = Mock()
        engine = RSIEngine(store)
        result = engine.evaluate("old", {"cost": 5}, {"cost": 2})
        self.assertEqual(result["status"], "needs_human_review")
        self.assertFalse(result["automatic_rollout"])
        store.evaluate_experiment.assert_called_once_with("old", {"cost": 5}, {"cost": 2}, "")

    def test_historical_v2_missing_probe_still_uses_generator(self):
        case = {"id": "T", "profile": "python_unittest", "criterion": "A"}
        with patch("super_agent.runtime.step_verifier._case_code", side_effect=ValueError) as generate:
            records = replay_legacy_cases(SimpleNamespace(verifier_permissions=["checks.run"]), None, None,
                                        files={}, baseline={}, plan={"cases": [case], "allow_checks": True},
                                        step={"case_ids": ["T"]}, permissions=["checks.run"], cancelled=lambda: False)
        generate.assert_called_once()
        self.assertEqual(records[0]["status"], "unsupported")

    def test_frozen_case_never_generates_or_repairs_missing_script(self):
        case = {"id": "T", "profile": "python_unittest", "criterion": "A"}
        with patch("super_agent.runtime.step_verifier._case_code") as generate:
            records = verify_step_cases(SimpleNamespace(verifier_permissions=["checks.run"]), None, None,
                                        files={}, baseline={}, plan={"cases": [case], "allow_checks": True},
                                        step={"case_ids": ["T"]}, permissions=["checks.run"], cancelled=lambda: False,
                                        frozen={"scripts": {}})
        generate.assert_not_called()
        self.assertEqual(records[0]["status"], "unsupported")
