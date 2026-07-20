"""Google ADK Agent initialization and configuration.

Mirrors ``agents/strands_agent/src/agent.py``'s shape (``_build_model`` /
``build_agent``), but every provider — including Bedrock — routes through
LiteLLM (``google.adk.models.lite_llm.LiteLlm``) rather than mixing native
Bedrock/Gemini SDKs with LiteLLM only for third-party providers. This was a
deliberate platform decision (see the ADK integration design discussion):
one consistent model-routing path, one place to add providers.
"""

import logging
import os
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.models.lite_llm import LiteLlm

from src.config import AgentConfig
from src.integrations.approval import ApprovalCallback
from src.integrations.mcp_client import build_mcp_toolsets, DynamicMcpToolset
from src.integrations.a2a_client import create_a2a_clients
from src.integrations.memory import MemoryCallbacks
from src.integrations.secrets import resolve_secret

logger = logging.getLogger(__name__)

# LiteLLM provider prefixes per Loom provider id. "litellm" means "custom
# OpenAI-compatible proxy" in Loom's existing terminology (see the Strands
# agent.py comment on LOOM_LITELLM_PROXY_BASE_URL) — LiteLLM auto-detects
# proxy routing from api_base/use_litellm_proxy rather than a prefix.
_PROVIDER_PREFIXES = {
    "bedrock": "bedrock",
    "gemini": "gemini",
    "openai": "openai",
    "anthropic": "anthropic",
}


def _build_model(config: AgentConfig) -> LiteLlm:
    """Instantiate the LiteLLM-wrapped model selected by ``config.provider``.

    ``bedrock`` needs no API key — LiteLLM's Bedrock provider authenticates
    via the AgentCore Runtime execution role's IAM credentials (boto3
    picks these up automatically), exactly like the Strands ``BedrockModel``
    path. All other providers (``gemini``, ``openai``, ``anthropic``, and
    ``litellm`` for a custom proxy) require ``api_key_secret_arn``.
    """
    provider = config.provider or "bedrock"
    request_timeout = float(os.environ.get("LOOM_MODEL_REQUEST_TIMEOUT_SECONDS", "30"))

    if provider == "bedrock":
        return LiteLlm(model=f"bedrock/{config.model_id}", timeout=request_timeout)

    if provider not in ("gemini", "openai", "anthropic", "litellm"):
        raise ValueError(f"Unsupported model provider: '{provider}'")

    if not config.api_key_secret_arn:
        raise ValueError(f"Provider '{provider}' requires 'api_key_secret_arn' to be configured")
    api_key = resolve_secret(config.api_key_secret_arn)

    client_kwargs: dict[str, Any] = {"api_key": api_key, "timeout": request_timeout}
    if config.base_url:
        client_kwargs["api_base"] = config.base_url

    if provider == "litellm":
        # Custom/private LiteLLM proxy — model_id is passed through as-is
        # (matches the Strands provider's "litellm" semantics).
        model_str = config.model_id
    else:
        model_str = f"{_PROVIDER_PREFIXES[provider]}/{config.model_id}"

    logger.info(
        "LiteLLM model configured: provider=%s model=%s base_url=%s timeout=%s",
        provider, model_str, config.base_url or "<unset>", request_timeout,
    )
    return LiteLlm(model=model_str, **client_kwargs)


def build_agent(config: AgentConfig) -> tuple[LlmAgent, ApprovalCallback, MemoryCallbacks]:
    """Build an ADK ``LlmAgent`` from the provided configuration.

    Returns the agent plus the approval and memory callback instances (the
    handler needs direct references to inject invocation-time approval
    policies and read memory/approval telemetry, mirroring the Strands
    ``build_agent``'s ``(agent, approval_hook, code_interpreter)`` return).

    Note: Code Interpreter is not wired here in this pass — see
    ``config.py``'s ``IntegrationsConfig`` docstring.
    """
    model = _build_model(config)
    logger.info("Initialized LiteLlm model for provider=%s model_id=%s", config.provider, config.model_id)

    tools: list = []

    if config.integrations.mcp_servers:
        toolsets = build_mcp_toolsets(config.integrations.mcp_servers)
        tools.extend(toolsets)
        logger.info("Loaded %d MCP toolset(s)", len(toolsets))

    # Always present, regardless of whether static MCP servers are
    # configured — resolves user-selected connectors passed per-invocation
    # (see handler.py's dynamic_mcp_servers handling), independent of
    # deploy-time config.
    static_server_names = {s.name for s in config.integrations.mcp_servers}
    tools.append(DynamicMcpToolset(static_server_names=static_server_names))

    if config.integrations.a2a_agents:
        a2a_tools = create_a2a_clients(config.integrations.a2a_agents)
        tools.extend(a2a_tools)
        logger.info("Loaded %d A2A client(s)", len(a2a_tools))

    approval_callback = ApprovalCallback()

    memory_callbacks = MemoryCallbacks(
        memory_store_id=(
            config.integrations.memory.resources[0].memory_id
            if config.integrations.memory.enabled and config.integrations.memory.resources
            else None
        )
    )

    agent = LlmAgent(
        name="loom_agent",
        model=model,
        instruction=config.system_prompt,
        tools=tools,
        before_tool_callback=approval_callback,
        before_agent_callback=memory_callbacks.on_before_agent,
        after_agent_callback=memory_callbacks.on_after_agent,
    )
    logger.info("Agent initialized with %d tool(s)", len(tools))
    return agent, approval_callback, memory_callbacks
