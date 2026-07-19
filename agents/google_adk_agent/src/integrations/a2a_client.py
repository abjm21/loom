"""A2A remote-agent integration for Google ADK agents.

Wraps remote A2A agents as plain async callables added directly to
``LlmAgent(tools=[...])`` — ADK has no A2A-client-as-tool primitive, so
this is built directly on ``a2a-sdk`` (the same package
``agents/strands_agent/src/integrations/a2a_client.py`` uses under the
hood, just a newer major version — verified against the actually
installed ``a2a-sdk`` release rather than assumed from Strands' pin).

Ported behavior, using the SDK's own client instead of hand-rolled
JSON-RPC/SSE parsing:
- Agent card resolution + message sending via ``a2a.client.create_client``
- OAuth2 auth via the same ``_OAuth2Auth`` httpx.Auth handler MCP uses
  (pure httpx code, framework-agnostic) — the SDK's client uses this
  same authenticated httpx client for both the card fetch and the
  message call, so no custom card-fetch override is needed here
- AgentCore Runtime URL override: agents hosted on AgentCore Runtime
  report an internal, externally-unreachable URL in their agent card
  (e.g. ``http://localhost:8081``); the configured endpoint is used
  instead — this matters when a Loom A2A agent calls another
  Loom-hosted agent, the primary use case for this integration

**Not ported in this pass** (see strands_agent's version for what a
full port would need to match):
- Streaming responses (SSE) from the remote agent — every call blocks
  until the remote agent's final response (``streaming=False``)
- The Salesforce Agentforce card-path/URL special-casing
"""

import logging
from typing import Any
from uuid import uuid4

import httpx
from a2a.client import ClientConfig, ClientFactory, A2ACardResolver
from a2a.types import Message, Part, Role, SendMessageRequest

from src.config import A2AAgentConfig
from src.integrations.mcp_client import _OAuth2Auth

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = 300.0


def _build_httpx_client(config: A2AAgentConfig) -> httpx.AsyncClient:
    """Build an httpx client, authenticated if the agent requires OAuth2."""
    auth = None
    if config.auth and config.auth.type == "oauth2" and config.auth.credential_provider_name:
        scope_list = config.auth.scopes.split() if config.auth.scopes else []
        auth = _OAuth2Auth(
            credential_provider_name=config.auth.credential_provider_name,
            scopes=scope_list,
            delegation_mode=(config.auth.delegation_mode or "m2m").lower(),
            obo_grant_type=config.auth.obo_grant_type or None,
            audience=config.auth.audience or "",
        )
        logger.info(
            "A2A agent '%s' configured with OAuth2 auth (credential_provider=%s, scopes=%s)",
            config.name, config.auth.credential_provider_name, scope_list,
        )
    return httpx.AsyncClient(auth=auth, timeout=_DEFAULT_TIMEOUT)


def _extract_text(result) -> str:
    """Extract response text from a StreamResponse's message or task field."""
    if result.message and result.message.parts:
        return "".join(p.text for p in result.message.parts if p.text)
    if result.task and result.task.status and result.task.status.message:
        return "".join(p.text for p in result.task.status.message.parts if p.text)
    return str(result)


def _build_a2a_tool(config: A2AAgentConfig):
    """Build an async callable that delegates to a remote A2A agent."""
    http_client = _build_httpx_client(config)
    base_url = config.endpoint_url.rstrip("/")
    agent_name = config.name
    client_config = ClientConfig(httpx_client=http_client, streaming=False)

    async def call_agent(message: str) -> str:
        """Send a message to the remote agent and return its text response."""
        logger.info("Invoking A2A agent '%s' at %s", agent_name, base_url)
        try:
            resolver = A2ACardResolver(http_client, base_url)
            card = await resolver.get_agent_card()

            # AgentCore-hosted agents report an internal URL (e.g.
            # http://localhost:8081) in each supported_interfaces entry
            # that is not reachable externally — override with the
            # configured endpoint, matching what the Strands equivalent
            # does for the same reason (there it's a single card.url;
            # this SDK version moved the URL into supported_interfaces).
            external_url = base_url + "/"
            for interface in card.supported_interfaces:
                if interface.url != external_url:
                    logger.info(
                        "Overriding agent interface url '%s' -> '%s'", interface.url, external_url,
                    )
                    interface.url = external_url

            factory = ClientFactory(client_config)
            client = factory.create(card)

            request = SendMessageRequest(
                message=Message(
                    message_id=str(uuid4()),
                    role=Role.ROLE_USER,
                    parts=[Part(text=message)],
                ),
            )
            result_text = ""
            async for response in client.send_message(request):
                result_text = _extract_text(response)
            logger.info("A2A agent '%s' returned successfully", agent_name)
            return result_text
        except Exception as e:
            logger.error(
                "A2A agent '%s' invocation failed: %s: %s",
                agent_name, type(e).__name__, e,
            )
            raise

    call_agent.__name__ = f"a2a_{agent_name}"
    call_agent.__doc__ = f"Send a message to the '{agent_name}' A2A agent."
    return call_agent


def create_a2a_clients(agents: list[A2AAgentConfig]) -> list[Any]:
    """Build tool callables for enabled remote A2A agents."""
    tools: list[Any] = []
    for agent_cfg in agents:
        if not agent_cfg.enabled:
            logger.debug("Skipping disabled A2A agent '%s'", agent_cfg.name)
            continue
        tools.append(_build_a2a_tool(agent_cfg))
    logger.info("Initialised %d A2A tool(s)", len(tools))
    return tools
