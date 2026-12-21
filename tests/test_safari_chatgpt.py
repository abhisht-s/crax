"""Safari adapter contract tests using the shared handoff services."""

from __future__ import annotations

import copy
import json
import subprocess
import unittest
from unittest import mock

from agent.chatgpt_destination_gate import DestinationLeaseContext, verify_chatgpt_destination_snapshot
from agent.chatgpt_services import (
    capture_chatgpt_response_service,
    extract_next_codex_prompt_service,
    submit_feedback_to_chatgpt_service,
)
from agent.chatgpt_target import resolve_chatgpt_target, services_for_target
from agent.run_services import RunDestinationBinding
from agent.safari_chatgpt import SafariDestinationAdapter, SafariOperations, SafariTab, _finished_capture
from tests.test_new_chatgpt_loop import Ledger, feedback_builder, RUN_ID

BINDING = RunDestinationBinding("Project Alpha", "Main Chat")
REPLY = "BEGIN_NEXT_CODEX_PROMPT\nPrint SAFARI_OK.\n\n  keep indent\nEND_NEXT_CODEX_PROMPT"


class FakeTab:
    def __init__(self):
        self.window = "123"
        self.tab = "1"
        self.state = {
            "identity": ["g-p-abc", "def"], "project": BINDING.project_title,
            "chat": BINDING.chat_title, "composer_count": 1, "main_count": 1,
            "value": "", "send": False, "busy": False, "blocked": False, "turns": [],
        }
        self.calls = []

    def read(self):
        return copy.deepcopy(self.state)

    def call(self, expression):
        self.calls.append(expression)
        if "document.execCommand('insertText',false," in expression:
            payload = expression.split("document.execCommand('insertText',false,", 1)[1]
            message, _ = json.JSONDecoder().raw_decode(payload)
            self.state.update(value=message, send=True)
        elif "send.click()" in expression:
            self.state["turns"].append({
                "id": "sent-turn", "user": self.state["value"], "reply": REPLY,
                "state": "complete", "footer": True,
            })
            self.state.update(value="", send=False)
        else:
            raise AssertionError(expression)
        return True


class SafariHandoffTests(unittest.TestCase):
    def test_safari_is_an_isolated_target(self):
        self.assertEqual(resolve_chatgpt_target("safari").bundle_id, "com.apple.Safari")
        services = services_for_target("safari").as_step_kwargs()
        self.assertIs(services["destination_adapter_factory"].func, SafariDestinationAdapter)
        tabs = [service.keywords["tab"] for service in services.values()]
        self.assertTrue(all(tab is tabs[0] for tab in tabs))

    def test_destination_requires_matching_project_and_chat(self):
        tab = FakeTab()
        lease = DestinationLeaseContext(RUN_ID, "token", 123, "now")

        def verify():
            return verify_chatgpt_destination_snapshot(
                run_id=RUN_ID, binding=BINDING, lease_context=lease,
                adapter=SafariDestinationAdapter(tab),
            )

        self.assertTrue(verify().ok)
        tab.state["identity"] = None
        self.assertFalse(verify().ok)
        tab.state["identity"] = ["g-p-abc", "def"]
        tab.state["chat"] = "Wrong Chat"
        self.assertFalse(verify().ok)

    def test_shared_submit_capture_and_extract(self):
        tab = FakeTab()
        ledger = Ledger()
        ops = SafariOperations(BINDING, tab)
        submitted = submit_feedback_to_chatgpt_service(
            RUN_ID, {"id": RUN_ID, "status": "completed"}, app_name="ChatGPT",
            approval_mode="auto", ledger=ledger, feedback_builder=feedback_builder,
            sleep_function=lambda _: None, **ops.submit_kwargs(),
        )
        self.assertTrue(submitted.ok, submitted.reason_code)
        self.assertEqual(len(tab.state["turns"]), 1)
        self.assertEqual(tab.state["turns"][0]["user"], feedback_builder({}, [])["message"])
        ops = SafariOperations(BINDING, tab)
        with mock.patch("agent.safari_chatgpt.time.sleep"):
            captured = capture_chatgpt_response_service(
                RUN_ID, stable_seconds=0, require_sentinel_response=True, ledger=ledger,
                activation_function=ops.activate, capture_function=ops.capture,
            )
        self.assertTrue(captured.ok, captured.reason_code)
        self.assertEqual(captured.captured_response_text, REPLY)
        extracted = extract_next_codex_prompt_service(RUN_ID, require_sentinel=True, ledger=ledger)
        self.assertTrue(extracted.ok, extracted.reason_code)
        self.assertEqual(extracted.extraction.prompt_text, "Print SAFARI_OK.\n\n  keep indent")
        self.assertEqual(ledger.types().count("gpt_feedback_submission_verified"), 1)

    def test_paste_timeout_after_text_landed_recovers_by_readback(self):
        tab = FakeTab()
        original_call = tab.call
        def timeout_after_insert(expression):
            original_call(expression)
            if "insertText" in expression:
                raise subprocess.TimeoutExpired("osascript", 20)
            return True
        tab.call = timeout_after_insert
        ops = SafariOperations(BINDING, tab)
        self.assertTrue(ops.activate("ChatGPT")["is_frontmost"])
        ops.stage("feedback")
        result = ops.paste()
        self.assertTrue(result["pasted"], result)
        self.assertTrue(result["recovered_after_input_error"])
        self.assertEqual(tab.state["value"], "feedback")
        self.assertEqual(len(tab.calls), 1)

    def test_retry_replaces_existing_draft_as_mac_app_does(self):
        tab = FakeTab()
        tab.state.update(value="Previous feedback draft", send=True)
        ops = SafariOperations(BINDING, tab)
        self.assertTrue(ops.activate("ChatGPT")["is_frontmost"])
        ops.stage("New feedback")
        result = ops.paste()
        self.assertTrue(result["pasted"], result)
        self.assertTrue(result["draft_overwritten"])
        self.assertEqual(result["draft_length"], len("Previous feedback draft"))
        self.assertEqual(tab.state["value"], "New feedback")

    def test_composer_mismatch_retries_once(self):
        tab = FakeTab()
        original_call = tab.call
        operations = 0

        def first_insert_ignored(expression):
            nonlocal operations
            operations += 1
            if operations == 1:
                return False
            return original_call(expression)

        tab.call = first_insert_ignored
        ops = SafariOperations(BINDING, tab)
        self.assertTrue(ops.activate("ChatGPT")["is_frontmost"])
        ops.stage("feedback")
        with mock.patch("agent.safari_chatgpt._wait", side_effect=lambda t, *args, **kwargs: t.read()):
            result = ops.paste()
        self.assertTrue(result["pasted"], result)
        self.assertEqual(operations, 2)

    def test_send_observation_error_does_not_invalidate_verified_paste(self):
        tab = FakeTab()
        ops = SafariOperations(BINDING, tab)
        self.assertTrue(ops.activate("ChatGPT")["is_frontmost"])
        ops.stage("feedback")
        calls = 0

        def readback_then_error(t, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("Temporary Safari read error")
            return t.read()

        with mock.patch("agent.safari_chatgpt._wait", side_effect=readback_then_error):
            result = ops.paste()
        self.assertTrue(result["pasted"], result)
        self.assertTrue(result["readback_matches"])
        self.assertEqual(result["send_observation_error"], "Temporary Safari read error")

    def test_applescript_has_no_custom_execution_timeout(self):
        with mock.patch("agent.safari_chatgpt.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, '123\n1\n{}\n', '')
            tab = SafariTab()
            self.assertEqual(tab.read(), {})
            self.assertNotIn("timeout", run.call_args.kwargs)

    def test_wrong_destination_blocks_operations(self):
        tab = FakeTab()
        ops = SafariOperations(BINDING, tab)
        self.assertTrue(ops.activate("ChatGPT")["is_frontmost"])
        tab.state["identity"] = ["g-p-abc", "other"]
        self.assertFalse(ops.inspect("ChatGPT")["ok"])
        ops.stage("feedback")
        self.assertFalse(ops.press_send("ChatGPT", "safari:send")["pressed"])
        self.assertEqual(tab.calls, [])

    def test_completion_without_valid_prompt_is_not_success(self):
        result = _finished_capture({}, "Finished.", True)
        self.assertFalse(result["ok"])
        self.assertTrue(result["stable"])
        self.assertEqual(result["reason_code"], "chatgpt_completed_without_valid_prompt")
        malformed = _finished_capture({}, "BEGIN_NEXT_CODEX_PROMPT\nunfinished", True)
        self.assertFalse(malformed["ok"])
        self.assertEqual(malformed["reason_code"], "sentinel_malformed_stable")

    def test_ambiguous_marker_fails_without_reading_latest_reply(self):
        tab = FakeTab()
        tab.state["turns"] = [
            {"id": "a", "user": "marker", "reply": REPLY, "state": "complete", "footer": True},
            {"id": "b", "user": "marker", "reply": REPLY, "state": "complete", "footer": True},
        ]
        ops = SafariOperations(BINDING, tab)
        self.assertTrue(ops.activate("ChatGPT")["is_frontmost"])
        result = ops.capture("", submission_marker_text="marker", require_sentinel_response=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason_code"], "multiple_submission_marker_candidates")


if __name__ == "__main__":
    unittest.main()
