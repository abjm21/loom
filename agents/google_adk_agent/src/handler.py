"""AgentCore Runtime entry point for the Google ADK agent.

Mirrors ``agents/strands_agent/src/handler.py``'s use of
``BedrockAgentCoreApp`` (the ``/invocations``/``/ping`` container contract
is identical regardless of agent framework — see the ADK integration
design discussion), but translates ADK's own event/confirmation model
into the exact same Loom SSE wire schema Strands agents emit
(``{"tool_use": ...}``, ``{"interrupt": ...}``), so
``backend/app/routers/invocations.py`` needs no framework-specific
branching.

**Scope of this pass** — ported:
- Simple prompt -> streaming text response
- ADK tool-confirmation (``adk_request_confirmation``) <-> Loom's
  ``interrupt``/``interruptResponse`` schema, including the "trust"
  (auto-approve for the rest of the session) extension
- Dynamic, per-invocation/per-actor MCP server pooling
  (``dynamic_mcp_servers`` payload field) — threaded into session state
  via ``Runner.run_async``'s ``state_delta`` so
  ``DynamicMcpToolset.get_tools()`` (see ``integrations/mcp_client.py``)
  can resolve it fresh each invocation

**Deliberately not ported** (see the strands_agent equivalents for what a
full port would need to match):
- WebSocket bidirectional MCP elicitation (``@app.websocket`` /
  ``ws_invoke``) — no ADK equivalent event flow was verified for this pass.
- On-behalf-of (OBO) token exchange / ``token_info`` events.
- Code Interpreter pre-warming.
"""

import logging
import os
import sys
from typing import Any, AsyncGenerator

from bedrock_agentcore.runtime import BedrockAgentCoreApp
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from src.agent import build_agent
from src.config import AgentConfig, load_config

_log_level = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, _log_level, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    stream=sys.stdout,
    force=True,
)

app = BedrockAgentCoreApp()
logger = app.logger

_APP_NAME = "loom"
_CONFIRMATION_FUNCTION_NAME = "adk_request_confirmation"

# Module-level state, initialized once at cold start
_runner: Runner | None = None
_session_service: InMemorySessionService | None = None
_config: AgentConfig | None = None
_approval_callback = None


def _get_runner() -> Runner:
    """Get or initialize the singleton Runner instance."""
    global _runner, _session_service, _config, _approval_callback
    if _runner is None:
        _config = load_config()
        agent, _approval_callback, _memory_callbacks = build_agent(_config)
        _session_service = InMemorySessionService()
        _runner = Runner(agent=agent, app_name=_APP_NAME, session_service=_session_service)
        logger.info("Agent initialized successfully")
    return _runner


async def _ensure_session(session_id: str, actor_id: str) -> None:
    """Create the ADK session if it doesn't already exist."""
    existing = await _session_service.get_session(
        app_name=_APP_NAME, user_id=actor_id, session_id=session_id
    )
    if existing is None:
        await _session_service.create_session(
            app_name=_APP_NAME, user_id=actor_id, session_id=session_id
        )


def _build_resume_message(interrupt_response_list: list[dict[str, Any]]) -> types.Content:
    """Build a FunctionResponse Content to resume a paused confirmation.

    Loom's backend (``invocations.py``) sends a single-item list shaped
    like ``[{"interruptResponse": {"interruptId": ..., "name": ...,
    "response": "y"|"n"|"t"}}]`` — this schema is shared as-is with Strands
    agents (see strands_agent/src/handler.py's ``interruptResponse``
    handling); only the resume mechanics below are ADK-specific.
    """
    entry = interrupt_response_list[0]["interruptResponse"]
    interrupt_id = entry["interruptId"]
    response_value = (entry.get("response") or "n").lower()
    confirmed = response_value in ("y", "yes", "t", "approved")
    trust = response_value == "t"

    function_response = types.FunctionResponse(
        id=interrupt_id,
        name=_CONFIRMATION_FUNCTION_NAME,
        response={"confirmed": confirmed, "payload": {"trust": trust} if trust else {}},
    )
    return types.Content(role="user", parts=[types.Part(function_response=function_response)])


def _extract_text(content: types.Content | None) -> str:
    if content is None or not content.parts:
        return ""
    texts = [p.text for p in content.parts if p.text]
    return "".join(texts)


@app.entrypoint
async def invoke(payload: dict[str, Any]) -> AsyncGenerator[Any, None]:
    """Handle an AgentCore Runtime invocation with streaming response.

    Supports two invocation modes, matching Loom's existing wire schema:
    1. Normal prompt -> stream text back
    2. interruptResponse -> resume a paused tool confirmation
    """
    runner = _get_runner()

    session_id = payload.get("session_id", "")
    actor_id = payload.get("actor_id") or "loom-agent"
    await _ensure_session(session_id, actor_id)

    invocation_policies = payload.get("approval_policies")
    if invocation_policies and isinstance(invocation_policies, list) and _approval_callback:
        _approval_callback.policies = invocation_policies
        logger.info("Injected %d approval policy(ies) from payload", len(invocation_policies))

    interrupt_response = payload.get("interruptResponse")
    if interrupt_response and isinstance(interrupt_response, list):
        logger.info("Resuming from confirmation session_id=%s", session_id)
        new_message = _build_resume_message(interrupt_response)
    else:
        prompt = payload.get("prompt", "")
        logger.info("Processing invocation session_id=%s actor_id=%s", session_id, actor_id)
        new_message = types.Content(role="user", parts=[types.Part(text=prompt)])

    # Threaded into session state (plain/unprefixed keys land in the
    # session-scoped bucket, not app- or user-scoped) so
    # DynamicMcpToolset.get_tools() can read it back during this same
    # invocation's tool resolution — state_delta is committed before the
    # agent/tool resolution for this invocation starts (see
    # integrations/mcp_client.py's module docstring for how this was
    # verified against Runner._run_node_async).
    state_delta = {"actor_id": actor_id}
    dynamic_mcp_servers = payload.get("dynamic_mcp_servers")
    if dynamic_mcp_servers:
        state_delta["dynamic_mcp_servers"] = dynamic_mcp_servers

    try:
        async for event in runner.run_async(
            user_id=actor_id, session_id=session_id, new_message=new_message,
            state_delta=state_delta,
        ):
            for fc in event.get_function_calls():
                if fc.name == _CONFIRMATION_FUNCTION_NAME:
                    tool_confirmation = (fc.args or {}).get("toolConfirmation", {})
                    original_fc = (fc.args or {}).get("originalFunctionCall", {})
                    payload_data = tool_confirmation.get("payload") or {}
                    logger.info(
                        "Agent paused for confirmation: tool=%s id=%s",
                        original_fc.get("name", ""), fc.id,
                    )
                    yield {
                        "interrupt": {
                            "stopReason": "interrupt",
                            "interrupts": [{
                                "id": fc.id,
                                "name": original_fc.get("name", ""),
                                "reason": {
                                    "reason": tool_confirmation.get("hint", ""),
                                    "tool_name": payload_data.get("tool_name", original_fc.get("name", "")),
                                    "tool_input_summary": payload_data.get("tool_input_summary", ""),
                                    "policy_name": payload_data.get("policy_name", ""),
                                    "policy_type": payload_data.get("policy_type", "loop_hook"),
                                    "approval_mode": payload_data.get("approval_mode", "require_approval"),
                                    "timeout_seconds": payload_data.get("timeout_seconds", 300),
                                },
                            }],
                        }
                    }
                    continue
                logger.info("Tool call detected: %s", fc.name)
                yield {"tool_use": {"name": fc.name, "id": fc.id or ""}}

            text = _extract_text(event.content)
            if text:
                yield text
    except Exception as e:
        logger.exception("Agent stream error session_id=%s (%s): %s", session_id, type(e).__name__, e)
        detail = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        yield f"\n\nError: {detail}"


def main() -> None:
    """Local development entry point for running the agent interactively."""
    import asyncio

    async def _run() -> None:
        runner = _get_runner()
        session_id = "local-dev"
        actor_id = "local-dev"
        await _ensure_session(session_id, actor_id)
        print("Agent ready. Type your prompt (Ctrl+C to exit):")
        while True:
            try:
                prompt = input("\n> ")
                if not prompt.strip():
                    continue
                new_message = types.Content(role="user", parts=[types.Part(text=prompt)])
                async for event in runner.run_async(
                    user_id=actor_id, session_id=session_id, new_message=new_message
                ):
                    text = _extract_text(event.content)
                    if text:
                        print(text, end="", flush=True)
                print()
            except KeyboardInterrupt:
                print("\nExiting.")
                break
            except Exception as e:
                print(f"Error: {e}")

    asyncio.run(_run())


if __name__ == "__main__":
    app.run()
