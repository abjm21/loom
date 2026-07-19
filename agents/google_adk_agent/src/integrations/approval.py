"""Human-in-the-loop approval integration for Google ADK agents.

Implements the same policy model as the Strands ``ApprovalHook``
(``agents/strands_agent/src/integrations/approval.py``) — tool-name glob
matching against ``LOOM_APPROVAL_POLICIES`` policies, with per-session
"trust" caching — but on top of ADK's native tool-confirmation mechanism
instead of Strands' ``event.interrupt()``.

ADK's confirmation flow re-invokes ``before_tool_callback`` for the same
tool call on resume: ``tool_context.tool_confirmation`` is ``None`` on the
first pass, and populated with the human's response after
``tool_context.request_confirmation(...)`` unblocks. This mirrors Strands'
``event.interrupt()`` / re-invocation contract closely enough that the
policy-matching logic below is a straight port; only the pause/resume
mechanics differ.
"""

import fnmatch
import json
import logging
import os
from typing import Any

from google.adk.agents.context import Context
from google.adk.tools.base_tool import BaseTool

logger = logging.getLogger(__name__)


def _load_policies() -> list[dict[str, Any]]:
    raw = os.environ.get("LOOM_APPROVAL_POLICIES", "[]")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Failed to parse LOOM_APPROVAL_POLICIES")
        return []


def _matches_tool(tool_name: str, rules: list[str]) -> bool:
    if not rules:
        return True
    return any(fnmatch.fnmatch(tool_name, pattern) for pattern in rules)


def _matches_agent(policy: dict[str, Any], agent_tags: dict[str, str] | None = None) -> bool:
    scope = policy.get("agent_scope", {"type": "all"})
    scope_type = scope.get("type", "all")
    if scope_type == "all":
        return True
    if scope_type == "tag_filter" and agent_tags:
        key = scope.get("tag_key", "")
        value = scope.get("tag_value", "")
        return agent_tags.get(key) == value
    return True


class ApprovalCallback:
    """ADK ``before_tool_callback`` that intercepts tool calls requiring approval.

    Attach via ``LlmAgent(before_tool_callback=ApprovalCallback())``. When a
    tool call matches an approval policy, calls
    ``tool_context.request_confirmation()`` to pause the tool. ADK re-invokes
    this callback for the same call once the human responds;
    ``tool_context.tool_confirmation.confirmed`` carries the answer.

    Supports the same per-session "trust" caching as the Strands hook: if
    the human's ``payload`` includes ``{"trust": true}``, subsequent calls
    to the same tool in that session are auto-approved via session state.
    """

    def __init__(
        self,
        policies: list[dict[str, Any]] | None = None,
        agent_tags: dict[str, str] | None = None,
    ):
        self.policies = policies if policies is not None else _load_policies()
        self.agent_tags = agent_tags or {}

    def __call__(self, tool: BaseTool, args: dict[str, Any], tool_context: Context) -> dict | None:
        tool_name = tool.name

        # Resume path: ADK is re-invoking us with the human's answer.
        if tool_context.tool_confirmation is not None:
            confirmation = tool_context.tool_confirmation
            if not confirmation.confirmed:
                return {"error": f"User denied permission to run {tool_name}"}
            if isinstance(confirmation.payload, dict) and confirmation.payload.get("trust"):
                approval_key = f"{tool_name}-approval"
                tool_context.state[approval_key] = "t"
            return None

        policy = self._find_matching_policy(tool_name)
        if policy is None:
            return None

        approval_mode = policy.get("approval_mode", "require_approval")
        if approval_mode == "notify_only":
            return None

        approval_key = f"{tool_name}-approval"
        if tool_context.state.get(approval_key) == "t":
            return None

        input_summary = str(args)[:500] if args else ""
        tool_context.request_confirmation(
            hint=f"Authorize {tool_name}",
            payload={
                "reason": f"Authorize {tool_name}",
                "tool_name": tool_name,
                "tool_input_summary": input_summary,
                "policy_name": policy.get("name", ""),
                "policy_type": policy.get("policy_type", "loop_hook"),
                "approval_mode": approval_mode,
                "timeout_seconds": policy.get("timeout_seconds", 300),
            },
        )
        # request_confirmation() pauses this invocation; the return value
        # here is discarded once ADK resumes with the confirmation.
        return None

    def _find_matching_policy(self, tool_name: str) -> dict[str, Any] | None:
        for policy in self.policies:
            if not policy.get("enabled", True):
                continue
            if policy.get("policy_type") not in ("loop_hook", None):
                continue
            if not _matches_agent(policy, self.agent_tags):
                continue
            if _matches_tool(tool_name, policy.get("tool_match_rules", [])):
                return policy
        return None
