import json
import os
import unittest
from unittest.mock import patch

import httpx
from crewai.llms.providers.openai.completion import OpenAICompletion
from openai import OpenAI

from studyquiz.agents import llm_settings, provider_issue
from studyquiz.models import Notes


class ProviderTests(unittest.TestCase):
    def test_missing_sarvam_key_keeps_generation_paused(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIn("Set LLM_API_KEY", provider_issue())

    def test_sarvam_openai_request_uses_structured_output_and_turns_reasoning_off(self):
        def reply(request):
            body = json.loads(request.content)
            self.assertEqual(str(request.url), "https://api.sarvam.ai/v2/chat/completions")
            self.assertEqual(request.headers["Authorization"], "Bearer fixture-key")
            self.assertEqual(body["model"], "sarvam-105b")
            self.assertIn("reasoning_effort", body)
            self.assertIsNone(body["reasoning_effort"])
            self.assertEqual(body["response_format"]["type"], "json_schema")
            content = json.dumps({"notes": [{"text": "The sample is supported.", "citations": ["P1"]}]})
            return httpx.Response(200, json={
                "id": "fixture", "object": "chat.completion", "created": 1, "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            })

        with patch.dict(os.environ, {"LLM_API_KEY": "fixture-key"}, clear=True):
            self.assertIsNone(provider_issue())
            llm = OpenAICompletion(**llm_settings())
            with OpenAI(api_key="fixture-key", base_url="https://api.sarvam.ai/v2",
                        http_client=httpx.Client(transport=httpx.MockTransport(reply))) as client:
                with patch.object(OpenAICompletion, "_get_sync_client", return_value=client):
                    result = llm.call([{"role": "user", "content": "Return fixture notes."}],
                                      response_model=Notes)
            self.assertIsInstance(result, Notes)
            self.assertEqual(result.notes[0].citations, ["P1"])
