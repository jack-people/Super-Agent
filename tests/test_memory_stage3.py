import unittest

from super_agent.runtime.model_worker import OpenAICompatibleChatClient


class MemoryStage3UsageTests(unittest.TestCase):
    def _worker(self):
        return OpenAICompatibleChatClient(endpoint="https://example.invalid", model="test-model", api_key="")

    def test_cached_prompt_tokens_from_nested_provider_usage(self):
        result = self._worker()._parse_message({
            "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 5,
                      "prompt_tokens_details": {"cached_tokens": 70}},
        })
        self.assertEqual(result["cached_prompt_tokens"], 70)
        self.assertTrue(result["cache_tokens_known"])

    def test_missing_cache_usage_is_unknown_not_zero(self):
        result = self._worker()._parse_message({
            "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 5},
        })
        self.assertIsNone(result["cached_prompt_tokens"])
        self.assertFalse(result["cache_tokens_known"])


if __name__ == "__main__":
    unittest.main()
