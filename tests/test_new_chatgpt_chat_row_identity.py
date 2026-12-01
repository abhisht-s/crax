"""One shared chat-row identity rule for the navigator and the destination gate.

Regression for run 724c6d38 (2026-12-01): the navigator matched the open row by
AXTitle ("already open") while the gate read it by AXDescription-first and saw
another chat ("chat_not_active"), so every handoff was blocked before paste.
"""

from __future__ import annotations

import unittest

from agent.chatgpt_destination_gate import DestinationLeaseContext, verify_chatgpt_destination_snapshot
from agent.new_chatgpt_app import PreflightResult
from agent.new_chatgpt_destination import NewChatGPTDestinationSnapshotAdapter
from agent.new_chatgpt_navigation import (
    OUTCOME_ALREADY_OPEN,
    REASON_CHAT_NOT_FOUND,
    chat_row_matches,
    chat_row_title,
    open_project_chat,
)
from agent.new_chatgpt_reader import AXNodeData
from agent.run_services import RunDestinationBinding
from tests.new_chatgpt_ax_fixtures import FakeBackend, FakeProject, SidebarModel, build_app_tree

RUN_ID = "run-1"
LEASE = DestinationLeaseContext(owning_run_id=RUN_ID, lease_token="token", owner_pid=1, acquired_at="2026-12-01T00:00:00Z")


def node(title: str = "", description: str = "") -> AXNodeData:
    return AXNodeData(role="AXButton", title=title, description=description)


class ChatRowTitleTests(unittest.TestCase):
    def test_title_and_description_equal(self) -> None:
        self.assertEqual(chat_row_title(node("A", "A")), "A")

    def test_title_with_empty_description(self) -> None:
        self.assertEqual(chat_row_title(node("A", "")), "A")

    def test_title_and_description_disagree_has_no_identity(self) -> None:
        self.assertEqual(chat_row_title(node("A", "B")), "")

    def test_description_only_has_no_identity(self) -> None:
        self.assertEqual(chat_row_title(node("", "A")), "")

    def test_surrounding_whitespace_is_ignored(self) -> None:
        self.assertEqual(chat_row_title(node(" A ", "A")), "A")
        self.assertTrue(chat_row_matches(node("A", "A"), " A "))

    def test_blank_chat_never_matches(self) -> None:
        self.assertFalse(chat_row_matches(node("", ""), ""))


class NavigatorAndGateAgreeTests(unittest.TestCase):
    """The navigator's "already open" and the gate's verdict must come from the same rule."""

    def setUp(self) -> None:
        model = SidebarModel(
            [FakeProject("<project>", ["<chat 0>", "<chat 1>", "<chat 2>"])],
            current=("<project>", "<chat 1>"),
            recents=["<chat 1>"],
        )
        self.tree = build_app_tree(sidebar_model=model)
        self.backend = self.tree.wire(FakeBackend(self.tree.app))

    def project_row(self, chat: str):
        chat_list = next(
            n for n in self.tree.app.walk() if n.attrs.get("AXRole") == "AXList" and n.attrs.get("AXDescription") == "Chats in <project>"
        )
        return next(n for n in chat_list.walk() if n.attrs.get("AXRole") == "AXButton" and n.attrs.get("AXTitle") == chat)

    def navigate(self, chat: str = "<chat 1>"):
        now = [0.0]

        def sleep(seconds: float) -> None:
            now[0] += seconds

        return open_project_chat(
            "<project>",
            chat,
            backend=self.backend,
            sleep=sleep,
            clock=lambda: now[0],
            preflight=lambda **_kw: PreflightResult(ok=True, pid=4242),
        )

    def gate(self, chat: str = "<chat 1>"):
        adapter = NewChatGPTDestinationSnapshotAdapter(
            backend=self.backend,
            preflight=lambda **_kw: PreflightResult(ok=True, pid=4242),
            sleep=lambda _s: None,
        )
        return verify_chatgpt_destination_snapshot(
            run_id=RUN_ID,
            binding=RunDestinationBinding(project_title="<project>", chat_title=chat),
            lease_context=LEASE,
            adapter=adapter,
        )

    def test_open_chat_passes_both(self) -> None:
        nav = self.navigate()
        gate = self.gate()

        self.assertEqual(nav.outcome, OUTCOME_ALREADY_OPEN)
        self.assertTrue(gate.ok, gate.reason_code)

    def test_open_chat_with_empty_description_passes_both(self) -> None:
        self.project_row("<chat 1>").attrs["AXDescription"] = ""

        nav = self.navigate()
        gate = self.gate()

        self.assertEqual(nav.outcome, OUTCOME_ALREADY_OPEN)
        self.assertEqual(self.backend.actions, [])
        self.assertTrue(gate.ok, gate.reason_code)

    def test_disagreeing_description_fails_both_instead_of_already_open(self) -> None:
        # Before the fix: navigator said "already_open" (title match) while the
        # gate said "chat_not_active" (description match), forever.
        self.project_row("<chat 1>").attrs["AXDescription"] = "<something else>"

        nav = self.navigate()
        gate = self.gate()

        self.assertFalse(nav.ok)
        self.assertEqual(nav.reason_code, REASON_CHAT_NOT_FOUND)
        self.assertEqual(self.backend.actions, [])
        self.assertFalse(gate.ok)
        self.assertEqual(gate.reason_code, "chat_not_active")

    def test_other_row_described_as_bound_chat_is_not_a_match(self) -> None:
        # A non-current row whose description (not title) equals the bound chat
        # must not count as a second copy of it for either side.
        self.project_row("<chat 2>").attrs["AXDescription"] = "<chat 1>"

        nav = self.navigate()
        gate = self.gate()

        self.assertEqual(nav.outcome, OUTCOME_ALREADY_OPEN)
        self.assertTrue(gate.ok, gate.reason_code)
        self.assertEqual(gate.evidence_summary.matching_selected_chat_row_candidate_count, 1)


if __name__ == "__main__":
    unittest.main()
