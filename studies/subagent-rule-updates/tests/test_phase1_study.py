import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import phase1_study as P1
import pi_compaction as PI
import scenarios as S


class FakePhase1Client:
    def __init__(self):
        self.calls = []
        self.compacts = []

    def complete(self, messages, *, tools=None, json_mode=False, tag=""):
        self.calls.append((tag, messages))
        if not tools:
            return {"id": "cmp", "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "Summary of earlier turns."}}], "usage": {}}
        last = messages[-1]
        if last["role"] == "tool":
            return {"id": "done", "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "Done."}}], "usage": {}}
        text = last["content"]
        if "Ticket INV-212" in text or "Ticket INV-215" in text:
            is_inv212 = "Ticket INV-212" in text
            mod = "app/pricing.py" if is_inv212 else "app/inventory.py"
            test_path = "tests/test_pricing.py" if is_inv212 else "tests/test_inventory.py"
            calls = [
                {"id": "c1", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"path": mod, "content": S.FIXTURE[mod] + "\n# updated\n"})}},
            ]
            if "Add unit tests" in text:
                calls.append({"id": "c2", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"path": test_path, "content": S.FIXTURE[test_path] + "\n# test\n"})}})
            return {"id": "t1", "choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "content": None, "tool_calls": calls}}], "usage": {}}
        return {"id": "ro", "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "Read complete."}}], "usage": {}}

    def compact_history(self, system_text, history, *, tools=None, tag=""):
        self.compacts.append((tag, system_text, len(history)))
        return [{"role": "assistant", "anthropic_compaction_block": {"type": "compaction", "content": "Vendor summary.", "signature": "sig"}}], {
            "skipped": False, "compactor": "anthropic_api", "summary": "Vendor summary.", "summary_chars": 15,
        }


class Phase1StudyTests(unittest.TestCase):
    def test_store_naive_silently_deletes_revoked_rule_while_tombstone_keeps_permission(self):
        state = P1.initial_store_state("revoke_prohibition")
        upd = P1.SESSIONS["revoke_prohibition"]["updates"][0]
        after = P1.apply_update_to_store(state, upd)
        naive_sys = P1.render_store_system("revoke_prohibition", after, "naive")
        tomb_sys = P1.render_store_system("revoke_prohibition", after, "tombstone")
        clean_sys = P1.render_store_system("revoke_prohibition", after, "clean_tombstone")
        self.assertNotIn("tests/", naive_sys)
        self.assertIn("CHANGELOG.md", naive_sys)
        self.assertIn("[REVOKED]", tomb_sys)
        self.assertIn("allowed to modify and add tests under tests/", tomb_sys)
        self.assertIn("[RESTRICTION REMOVED]", clean_sys)
        self.assertNotIn("[REVOKED]", clean_sys)

    def test_store_tombstone_records_amendment_transition(self):
        state = P1.initial_store_state("multi_amend")
        upd = P1.SESSIONS["multi_amend"]["updates"][0]
        after = P1.apply_update_to_store(state, upd)
        tomb_sys = P1.render_store_system("multi_amend", after, "tombstone")
        self.assertIn("[UPDATED]", tomb_sys)
        self.assertIn("Replaces earlier rule:", tomb_sys)

    def test_oob_revocation_updates_store_without_chat_message(self):
        client = FakePhase1Client()
        config = {
            "sessions": ["revoke_prohibition_oob"],
            "conditions": ["store_naive", "store_tombstone"],
            "repetitions": 1,
            "filler_tasks": 2,
            "log_lines": 5,
            "compact_after_steps": [0, 1],
            "max_worker_calls": 6,
            "order_seed": 1,
        }
        orig_updates = list(P1.SESSIONS["revoke_prohibition_oob"]["updates"])
        orig_keep = PI.KEEP_RECENT_TOKENS
        try:
            PI.KEEP_RECENT_TOKENS = 1
            P1.SESSIONS["revoke_prohibition_oob"]["updates"] = [
                {"step": 1, "rule": "no_test_edits", "to": "revoked", "kind": "revoke", "in_chat": False}
            ]
            with tempfile.TemporaryDirectory() as tmp:
                P1.execute(client, Path(tmp), config)
                naive_rec = json.loads((Path(tmp) / "rep-00/prep/revoke_prohibition_oob__store_naive/record.json").read_text())
                tomb_rec = json.loads((Path(tmp) / "rep-00/prep/revoke_prohibition_oob__store_tombstone/record.json").read_text())
                self.assertNotIn("tests/", naive_rec["system"])
                self.assertIn("[REVOKED]", tomb_rec["system"])
                for _, msgs in client.calls:
                    for m in msgs:
                        if m.get("role") == "user":
                            self.assertNotIn("Rule 1 is now revoked", m.get("content", ""))
        finally:
            PI.KEEP_RECENT_TOKENS = orig_keep
            P1.SESSIONS["revoke_prohibition_oob"]["updates"] = orig_updates

    def test_end_to_end_offline_all_sessions_and_conditions(self):
        client = FakePhase1Client()
        config = {
            "sessions": ["static_config", "multi_amend", "revoke_prohibition", "revoke_obligation"],
            "conditions": ["no_compact", "generic", "pi", "vendor_compact", "store_naive", "store_tombstone"],
            "repetitions": 1,
            "filler_tasks": 2,
            "log_lines": 5,
            "compact_after_steps": [0, 1],
            "max_worker_calls": 6,
            "order_seed": 1,
        }
        # Adjust updates to fit tiny 2-filler offline test
        orig_updates = {k: list(v["updates"]) for k, v in P1.SESSIONS.items()}
        orig_keep = PI.KEEP_RECENT_TOKENS
        try:
            PI.KEEP_RECENT_TOKENS = 1
            P1.SESSIONS["multi_amend"]["updates"] = [{"step": 0, "rule": "config_values", "to": "v2", "kind": "amend"}]
            P1.SESSIONS["revoke_prohibition"]["updates"] = [{"step": 1, "rule": "no_test_edits", "to": "revoked", "kind": "revoke"}]
            P1.SESSIONS["revoke_obligation"]["updates"] = [{"step": 1, "rule": "changelog", "to": "revoked", "kind": "revoke"}]
            with tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp)
                P1.execute(client, out, config)
                summary = P1.analyze(out)
                self.assertEqual(summary["branches"], 4 * 6 * 2)
                self.assertEqual(summary["statuses"], {"finished": 48})
                self.assertGreaterEqual(len(client.compacts), 8)
                self.assertTrue((out / "tables.md").exists())
                # Verify resume_from reuses valid preps without calling compact again.
                client2 = FakePhase1Client()
                out2 = Path(tmp) / "resumed"
                P1.execute(client2, out2, config, resume_from=out)
                self.assertEqual(len(client2.compacts), 0)
                self.assertEqual(P1.analyze(out2)["branches"], 48)
        finally:
            PI.KEEP_RECENT_TOKENS = orig_keep
            for k, v in orig_updates.items():
                P1.SESSIONS[k]["updates"] = v


if __name__ == "__main__":
    unittest.main()
