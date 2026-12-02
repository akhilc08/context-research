import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from provider import ProviderError
import vendor_compaction as VC

PRICES = {"input": 3.0, "output": 15.0, "cache_read": 0.3, "cache_write": 3.75}


class VendorCompactionTests(unittest.TestCase):
    def test_anthropic_on_demand_compaction_and_signed_block_replay(self):
        captured = []

        def fake_transport(url, headers, body):
            req = json.loads(body)
            captured.append((url, headers, req))
            if "compaction" in req:
                return 200, json.dumps({
                    "id": "msg_cmp_1",
                    "stop_reason": "compaction",
                    "content": [{"type": "compaction", "content": "Rule 1: do not edit tests.", "signature": "sig_abc"}],
                    "usage": {"input_tokens": 100, "output_tokens": 30},
                }).encode()
            return 200, json.dumps({
                "id": "msg_2",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "Done."}],
                "usage": {"input_tokens": 40, "output_tokens": 10},
            }).encode()

        with tempfile.TemporaryDirectory() as tmp:
            client = VC.AnthropicCompactionClient(
                Path(tmp), api_key="test-key", model="claude-sonnet-5-5",
                prices_per_mtok=PRICES, budget_usd=5.0, max_calls=10, transport=fake_transport,
            )
            history = [
                {"role": "user", "content": "Rule 1: do not edit tests."},
                {"role": "assistant", "content": "Understood."},
            ]
            compacted, event = client.compact_history("System prompt", history, tag="cmp0")
            self.assertEqual(event["summary"], "Rule 1: do not edit tests.")
            self.assertEqual(captured[0][1]["anthropic-beta"], VC.ANTHROPIC_COMPACT_BETA)
            self.assertEqual(captured[0][2]["compaction"], {"type": "summarize"})
            self.assertNotIn("tool_choice", captured[0][2])

            resp = client.complete(
                [{"role": "system", "content": "System prompt"}] + compacted + [{"role": "user", "content": "Next task."}],
                tag="turn1",
            )
            self.assertEqual(resp["choices"][0]["message"]["content"], "Done.")
            sent_messages = captured[1][2]["messages"]
            self.assertEqual(sent_messages[0]["role"], "assistant")
            self.assertEqual(sent_messages[0]["content"][0]["type"], "compaction")
            self.assertEqual(sent_messages[0]["content"][0]["signature"], "sig_abc")
            self.assertEqual(sent_messages[1]["role"], "user")

    def test_anthropic_compaction_block_must_be_first(self):
        with self.assertRaises(ProviderError):
            VC.to_anthropic_messages(
                [{"role": "user", "content": "hi"}, {"role": "assistant", "anthropic_compaction_block": {"type": "compaction"}}],
                None, cache=False,
            )

    def test_openai_responses_compact_and_unpruned_replay(self):
        captured = []

        def fake_transport(url, headers, body):
            req = json.loads(body)
            captured.append((url, headers, req))
            if url == VC.OPENAI_COMPACT_URL:
                return 200, json.dumps({
                    "id": "cmp_1",
                    "output": [
                        {"type": "compaction", "id": "c_1", "encrypted_content": "opaque_blob"},
                        {"type": "message", "role": "user", "content": "retained user msg"},
                    ],
                    "usage": {"input_tokens": 120, "output_tokens": 25},
                }).encode()
            return 200, json.dumps({
                "id": "resp_2",
                "status": "completed",
                "output": [
                    {"type": "function_call", "call_id": "call_1", "name": "read_file", "arguments": '{"path":"README.md"}'},
                ],
                "usage": {"input_tokens": 50, "output_tokens": 15},
            }).encode()

        with tempfile.TemporaryDirectory() as tmp:
            client = VC.OpenAIResponsesClient(
                Path(tmp), api_key="test-key", model="gpt-6.2-astra",
                prices_per_mtok=PRICES, budget_usd=5.0, max_calls=10, transport=fake_transport,
            )
            history = [{"role": "user", "content": "Rule 1"}, {"role": "assistant", "content": "OK"}]
            compacted, event = client.compact_history("System prompt", history, tag="cmp0")
            self.assertEqual(event["output_item_types"], ["compaction", "message"])
            self.assertEqual(captured[0][0], VC.OPENAI_COMPACT_URL)

            resp = client.complete(
                [{"role": "system", "content": "System prompt"}] + compacted + [{"role": "user", "content": "Do task"}],
                tools=[{"type": "function", "function": {"name": "read_file", "description": "read", "parameters": {"type": "object"}}}],
                tag="turn1",
            )
            self.assertEqual(resp["choices"][0]["finish_reason"], "tool_calls")
            self.assertEqual(resp["choices"][0]["message"]["tool_calls"][0]["function"]["name"], "read_file")
            sent_input = captured[1][2]["input"]
            self.assertEqual(sent_input[0]["type"], "compaction")
            self.assertEqual(sent_input[0]["encrypted_content"], "opaque_blob")
            self.assertEqual(sent_input[1]["type"], "message")
            self.assertEqual(sent_input[2]["content"], "Do task")
            self.assertFalse(captured[1][2]["store"])
            self.assertFalse(captured[1][2]["parallel_tool_calls"])


if __name__ == "__main__":
    unittest.main()
