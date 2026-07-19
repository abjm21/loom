"""Tests for the ADK approval callback (tool confirmation integration)."""

import unittest
from unittest.mock import MagicMock

from src.integrations.approval import ApprovalCallback


def _make_tool_context(tool_confirmation=None, state=None):
    ctx = MagicMock()
    ctx.tool_confirmation = tool_confirmation
    ctx.state = state if state is not None else {}
    return ctx


class TestApprovalCallback(unittest.TestCase):
    def test_no_matching_policy_allows_tool(self) -> None:
        cb = ApprovalCallback(policies=[])
        tool = MagicMock(name="tool")
        tool.name = "safe_tool"
        ctx = _make_tool_context()
        result = cb(tool, {}, ctx)
        self.assertIsNone(result)
        ctx.request_confirmation.assert_not_called()

    def test_matching_policy_requests_confirmation(self) -> None:
        policies = [{
            "enabled": True,
            "name": "danger-policy",
            "policy_type": "loop_hook",
            "tool_match_rules": ["delete_*"],
            "approval_mode": "require_approval",
        }]
        cb = ApprovalCallback(policies=policies)
        tool = MagicMock()
        tool.name = "delete_file"
        ctx = _make_tool_context()
        result = cb(tool, {"path": "/tmp/a"}, ctx)
        self.assertIsNone(result)
        ctx.request_confirmation.assert_called_once()
        _, kwargs = ctx.request_confirmation.call_args
        self.assertEqual(kwargs["payload"]["tool_name"], "delete_file")
        self.assertEqual(kwargs["payload"]["policy_name"], "danger-policy")

    def test_notify_only_mode_allows_tool(self) -> None:
        policies = [{
            "enabled": True,
            "policy_type": "loop_hook",
            "tool_match_rules": ["*"],
            "approval_mode": "notify_only",
        }]
        cb = ApprovalCallback(policies=policies)
        tool = MagicMock()
        tool.name = "any_tool"
        ctx = _make_tool_context()
        result = cb(tool, {}, ctx)
        self.assertIsNone(result)
        ctx.request_confirmation.assert_not_called()

    def test_resume_denied_blocks_tool(self) -> None:
        confirmation = MagicMock(confirmed=False, payload=None)
        cb = ApprovalCallback(policies=[])
        tool = MagicMock()
        tool.name = "delete_file"
        ctx = _make_tool_context(tool_confirmation=confirmation)
        result = cb(tool, {}, ctx)
        self.assertIsNotNone(result)
        self.assertIn("denied", result["error"])

    def test_resume_approved_allows_tool(self) -> None:
        confirmation = MagicMock(confirmed=True, payload=None)
        cb = ApprovalCallback(policies=[])
        tool = MagicMock()
        tool.name = "delete_file"
        ctx = _make_tool_context(tool_confirmation=confirmation)
        result = cb(tool, {}, ctx)
        self.assertIsNone(result)

    def test_resume_with_trust_sets_session_state(self) -> None:
        confirmation = MagicMock(confirmed=True, payload={"trust": True})
        cb = ApprovalCallback(policies=[])
        tool = MagicMock()
        tool.name = "delete_file"
        state = {}
        ctx = _make_tool_context(tool_confirmation=confirmation, state=state)
        cb(tool, {}, ctx)
        self.assertEqual(state["delete_file-approval"], "t")

    def test_trusted_tool_skips_confirmation_on_next_call(self) -> None:
        policies = [{
            "enabled": True,
            "policy_type": "loop_hook",
            "tool_match_rules": ["delete_*"],
            "approval_mode": "require_approval",
        }]
        cb = ApprovalCallback(policies=policies)
        tool = MagicMock()
        tool.name = "delete_file"
        ctx = _make_tool_context(state={"delete_file-approval": "t"})
        result = cb(tool, {}, ctx)
        self.assertIsNone(result)
        ctx.request_confirmation.assert_not_called()


if __name__ == "__main__":
    unittest.main()
