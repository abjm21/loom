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
- Streaming responses (SSE): ``ClientConfig(streaming=True)`` — the SDK
  auto-negotiates per agent (``BaseClient.send_message`` falls back to
  a single-event non-streaming exchange itself when
  ``agent_card.capabilities.streaming`` is false), so this is safe to
  set unconditionally rather than mirroring Strands' hand-rolled
  streaming-then-fallback-to-send probe. A streaming exchange emits the
  response across multiple ``StreamResponse`` events per the A2A
  protocol (``TaskStatusUpdateEvent``, ``TaskArtifactUpdateEvent`` with
  an ``append`` flag for incremental content) rather than one final
  event, so ``_collect_response_text`` accumulates across the whole
  stream instead of assuming the last event is complete.

**Not ported in this pass** (see strands_agent's version for what a
full port would need to match):
- The Salesforce Agentforce card-path/URL special-casing
- Surfacing partial/incremental text to the *caller's* stream — ADK
  tools return one final value to the orchestrating LLM (there's no
  ADK primitive for a tool call itself to stream token-by-token into
  the outer conversation), so streaming here reduces latency-to-full-
  response and lets us talk to streaming-only agents, but the visible
  behavior to the orchestrating agent is still "call the tool, get a
  string back".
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


def _parts_text(parts) -> str:
    """Concatenate the text of a list of Part objects."""
    return "".join(p.text for p in parts if p.text)


def _status_message_text(status) -> str:
    """Extract text from a TaskStatus's optional message field.

    Protobuf gotcha: accessing an unset singular message-type field
    auto-vivifies an empty (but truthy!) default instance, so presence
    must be checked with ``HasField``, never plain truthiness.
    """
    if status.HasField("message"):
        return _parts_text(status.message.parts)
    return ""


async def _collect_response_text(client, request: SendMessageRequest) -> str:
    """Consume a ``send_message`` stream and return the final response text.

    With streaming enabled the response may arrive across several events
    rather than one final Task/Message — accumulate per the A2A protocol's
    event shapes instead of assuming the last event carries everything:
    - ``message``: a direct message reply (streaming or not) — always wins
    - ``task``: a fully-formed task (e.g. the single event in a
      non-streaming exchange) — text comes from its artifacts, or its
      status message if there are none
    - ``status_update``: state transitions; only useful here if a message
      is attached (some agents put the final answer on the terminal
      status rather than in an artifact)
    - ``artifact_update``: incremental content, keyed by artifact_id;
      ``append=True`` means concatenate onto what's accumulated so far
      for that artifact, matching the protocol's chunking semantics

    ``StreamResponse.payload`` is a protobuf oneof — dispatch with
    ``WhichOneof`` rather than field truthiness, since an unset oneof
    member still auto-vivifies a truthy default instance in Python.
    """
    message_text = ""
    status_message_text = ""
    artifact_texts: dict[str, str] = {}

    async for response in client.send_message(request):
        payload = response.WhichOneof("payload")
        if payload == "message":
            message_text = _parts_text(response.message.parts)
        elif payload == "task":
            status_message_text = _status_message_text(response.task.status) or status_message_text
            for artifact in response.task.artifacts:
                artifact_texts[artifact.artifact_id] = _parts_text(artifact.parts)
        elif payload == "status_update":
            status_message_text = _status_message_text(response.status_update.status) or status_message_text
        elif payload == "artifact_update":
            update = response.artifact_update
            text = _parts_text(update.artifact.parts)
            if update.append:
                artifact_texts[update.artifact.artifact_id] = (
                    artifact_texts.get(update.artifact.artifact_id, "") + text
                )
            else:
                artifact_texts[update.artifact.artifact_id] = text

    if message_text:
        return message_text
    if artifact_texts:
        return "".join(artifact_texts.values())
    return status_message_text


def _build_a2a_tool(config: A2AAgentConfig):
    """Build an async callable that delegates to a remote A2A agent."""
    http_client = _build_httpx_client(config)
    base_url = config.endpoint_url.rstrip("/")
    agent_name = config.name
    # streaming=True is safe unconditionally — BaseClient.send_message
    # itself checks agent_card.capabilities.streaming and falls back to
    # a single-event, non-streaming exchange for agents that don't
    # advertise streaming support.
    client_config = ClientConfig(httpx_client=http_client, streaming=True)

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
            result_text = await _collect_response_text(client, request)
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
