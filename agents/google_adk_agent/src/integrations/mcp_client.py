"""MCP tool client integration for Google ADK agents.

Ported from ``agents/strands_agent/src/integrations/mcp_client.py``, but
much thinner: ADK ships a native ``McpToolset`` that handles the
transport/session/tool-registration plumbing Strands' 522-line version had
to hand-roll. This first pass covers:

- ``streamable_http`` transport (the only transport Loom's UI exposes today)
- ``api_key`` and ``oauth2`` auth, both via ``McpToolset``'s
  ``header_provider`` — oauth2 through ``_OAuth2Auth`` (also reused by
  ``a2a_client.py`` — this class is framework-agnostic httpx code, not
  ADK- or Strands-specific). ``McpToolset`` also has native
  ``auth_scheme``/``auth_credential`` support for this; reusing
  ``_OAuth2Auth`` was chosen to match Strands' credential-provider
  model exactly rather than remap it onto ADK's own auth abstraction.

- Dynamic, per-invocation MCP servers (``dynamic_mcp_servers`` in the
  invocation payload — user-selected connectors, not part of the deploy-time
  config), pooled by ``(server_name, actor_id)`` so repeated calls from the
  same actor reuse an existing connection. Built on ``BaseToolset.get_tools()``
  being called fresh per invocation (verified via ``LlmAgent.canonical_tools()``)
  rather than Strands' approach of mutating an already-built agent's tool
  registry after the fact — ADK has a cleaner extension point for this than
  Strands does. ``handler.py`` threads the payload's ``dynamic_mcp_servers``/
  ``actor_id`` in via ``Runner.run_async``'s ``state_delta`` (confirmed by
  tracing ``Runner._run_node_async``: state_delta is committed to session
  state in "Step 2", strictly before "Step 3" starts the agent/tool
  resolution for that same invocation, so it's visible in
  ``readonly_context.state`` when ``get_tools()`` runs).

Deliberately NOT ported in this pass (unlike the Strands version):
- Surfacing acquired-token telemetry as stream events (Strands' handler
  drains a ``_token_info_events`` queue into the SSE response; ADK's
  handler doesn't have an equivalent event type yet). Token exchange
  and caching still work — only the "tell the frontend what token was
  used" telemetry is omitted.
- Elicitation-aware dynamic attachment (Strands re-attaches static
  servers with an elicitation callback, and pools a separate ``:elicit``
  keyed client) — no MCP elicitation support exists in this ADK package
  yet at all (a separate documented gap), so there's nothing to key by.
"""

import logging
import os
import time
from typing import Any

import httpx
from google.adk.tools.base_toolset import BaseToolset
from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams

from bedrock_agentcore.runtime.context import BedrockAgentCoreContext
from bedrock_agentcore.services.identity import IdentityClient

from src.config import MCPServerConfig, parse_mcp_servers
from src.integrations.secrets import resolve_secret

logger = logging.getLogger(__name__)

# Process-wide cache for downstream OAuth2 tokens, keyed by
# (credential_provider_name, oauth2_flow, workload_token_prefix).
_TOKEN_CACHE: dict[tuple[str, str, str], tuple[str, float]] = {}
_TOKEN_EXPIRY_SKEW_SECS = 30


class _OAuth2Auth(httpx.Auth):
    """httpx Auth that injects a Bearer token from the AgentCore Identity service.

    On each outbound HTTP request:
      1. Uses the workload access token (captured at construction time from
         ``BedrockAgentCoreContext``).
      2. Exchanges it for a downstream OAuth2 access token via the
         AgentCore ``get_resource_oauth2_token`` API (cached until near
         expiry).
      3. Sets the ``Authorization: Bearer <token>`` header.

    The delegation_mode determines the oauth2Flow parameter:
      - "m2m" -> M2M (machine-to-machine)
      - "obo" -> USER_FEDERATION (on-behalf-of user)
    """

    def __init__(
        self,
        credential_provider_name: str,
        scopes: list[str],
        delegation_mode: str = "m2m",
        obo_grant_type: str | None = None,
        audience: str = "",
    ) -> None:
        self._credential_provider_name = credential_provider_name
        self._scopes = scopes
        self._region = os.environ.get("AWS_REGION", "us-east-1")
        self._delegation_mode = (delegation_mode or "m2m").lower()
        self._oauth2_flow = "ON_BEHALF_OF_TOKEN_EXCHANGE" if self._delegation_mode == "obo" else "M2M"
        self._obo_grant_type = obo_grant_type
        self._audience = audience
        self._workload_token = BedrockAgentCoreContext.get_workload_access_token()

    def auth_flow(self, request: httpx.Request):
        request.headers.update(self.get_authorization_header())
        yield request

    def get_authorization_header(self) -> dict[str, str]:
        """Resolve the current bearer token as a header dict, or {} if unavailable.

        Shared by ``auth_flow`` (for httpx.Auth use, e.g. A2A) and MCP's
        ``header_provider`` adapter below — both need the same
        workload-token-lookup + exchange logic, just delivered through
        different plumbing.
        """
        workload_token = self._workload_token or BedrockAgentCoreContext.get_workload_access_token()
        if not workload_token:
            logger.warning(
                "No workload access token available for '%s'; connecting unauthenticated",
                self._credential_provider_name,
            )
            return {}

        token = self._fetch_resource_token(workload_token)
        if not token:
            logger.warning(
                "No accessToken available for credential provider '%s' (flow=%s); connecting unauthenticated",
                self._credential_provider_name, self._oauth2_flow,
            )
            return {}
        return {"Authorization": f"Bearer {token}"}

    def _fetch_resource_token(self, workload_token: str) -> str | None:
        cache_key = (self._credential_provider_name, self._oauth2_flow, workload_token[:32])
        now = time.time()
        cached = _TOKEN_CACHE.get(cache_key)
        if cached and cached[1] > now + _TOKEN_EXPIRY_SKEW_SECS:
            return cached[0]

        try:
            identity_client = IdentityClient(self._region)
            token_kwargs: dict[str, Any] = {
                "workloadIdentityToken": workload_token,
                "resourceCredentialProviderName": self._credential_provider_name,
                "scopes": self._scopes,
                "oauth2Flow": self._oauth2_flow,
            }
            if self._obo_grant_type == "JWT_AUTHORIZATION_GRANT":
                token_kwargs["customParameters"] = {"requested_token_use": "on_behalf_of"}
            if self._obo_grant_type == "TOKEN_EXCHANGE":
                if self._audience:
                    token_kwargs["audiences"] = [self._audience]
                token_kwargs["customParameters"] = {
                    "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
                }
            resp = identity_client.dp_client.get_resource_oauth2_token(**token_kwargs)
            token = resp.get("accessToken")
            if not token:
                logger.warning(
                    "No accessToken returned for '%s' (flow=%s)",
                    self._credential_provider_name, self._oauth2_flow,
                )
                return None

            expires_in = int(resp.get("expiresIn") or 300)
            _TOKEN_CACHE[cache_key] = (token, now + expires_in)
            logger.info(
                "OAuth2 token acquired: credential_provider=%s flow=%s expires_in=%ds",
                self._credential_provider_name, self._oauth2_flow, expires_in,
            )
            return token
        except Exception as e:
            logger.warning(
                "OAuth2 token exchange failed: credential_provider=%s flow=%s error=%s",
                self._credential_provider_name, self._oauth2_flow, e,
            )
            return None


def has_deferred_auth_servers(servers: list[MCPServerConfig]) -> bool:
    """True if any enabled server needs invocation-time auth context.

    Kept for interface parity with the Strands module. OAuth2 servers now
    resolve their token from the AgentCore workload identity context
    directly (see ``_OAuth2Auth``), which is available at cold start, so
    this still always returns False.
    """
    return False


def _header_provider_for(server: MCPServerConfig):
    """Build a ``header_provider`` callable for api_key- or oauth2-authenticated servers."""
    auth = server.auth
    if auth is None:
        return None

    if auth.type == "api_key" and auth.credentials_secret_arn:
        header_name = auth.api_key_header_name or "x-api-key"

        def _api_key_provider(_readonly_context) -> dict[str, str]:
            api_key = resolve_secret(auth.credentials_secret_arn)
            return {header_name: api_key}

        return _api_key_provider

    if auth.type == "oauth2" and auth.credential_provider_name:
        scope_list = auth.scopes.split() if auth.scopes else []
        # Instantiated once per toolset build (not per-request/per-call) —
        # the workload token must be captured while still in the context
        # BedrockAgentCoreContext propagates in, matching _OAuth2Auth's
        # own eager-capture-at-construction-time design.
        oauth2_auth = _OAuth2Auth(
            credential_provider_name=auth.credential_provider_name,
            scopes=scope_list,
            delegation_mode=(auth.delegation_mode or "m2m").lower(),
            obo_grant_type=auth.obo_grant_type or None,
            audience=auth.audience or "",
        )

        def _oauth2_provider(_readonly_context) -> dict[str, str]:
            return oauth2_auth.get_authorization_header()

        return _oauth2_provider

    return None


def _build_single_toolset(server: MCPServerConfig) -> McpToolset | None:
    """Build one ``McpToolset`` for an enabled server, or None if unsupported/misconfigured.

    Shared by ``build_mcp_toolsets`` (static, deploy-time servers) and
    ``DynamicMcpToolset`` (per-invocation servers) — the validation and
    construction logic is identical either way.
    """
    if server.transport != "streamable_http":
        logger.warning(
            "MCP server '%s': transport '%s' not supported in this pass, skipping",
            server.name, server.transport,
        )
        return None
    if server.auth and server.auth.type == "oauth2" and not server.auth.credential_provider_name:
        # Matches the same skip Strands applies for OAuth2 servers with
        # no usable credentials (see handler.py's
        # _attach_dynamic_mcp_servers: "they would connect
        # unauthenticated and fail") — silently connecting
        # unauthenticated when oauth2 was requested would expose data
        # the user meant to gate, and would likely fail server-side too.
        logger.warning(
            "MCP server '%s': OAuth2 auth requires credential_provider_name, skipping",
            server.name,
        )
        return None

    connection_params = StreamableHTTPConnectionParams(url=server.endpoint_url)
    header_provider = _header_provider_for(server)

    try:
        return McpToolset(
            connection_params=connection_params,
            tool_name_prefix=server.name,
            header_provider=header_provider,
        )
    except Exception as e:
        logger.warning("Failed to configure MCP toolset for '%s': %s", server.name, e)
        return None


def build_mcp_toolsets(servers: list[MCPServerConfig]) -> list[McpToolset]:
    """Build ``McpToolset`` instances for enabled, statically-configured servers."""
    toolsets: list[McpToolset] = []
    for server in servers:
        if not server.enabled:
            continue
        toolset = _build_single_toolset(server)
        if toolset is not None:
            toolsets.append(toolset)
            logger.info("Configured MCP toolset for server '%s'", server.name)

    return toolsets


def _substitute_actor_id(secret_arn: str, actor_id: str) -> str:
    """Replace a ``{actor_id}`` placeholder some dynamic connector secret ARNs use."""
    if secret_arn and "{actor_id}" in secret_arn:
        return secret_arn.replace("{actor_id}", actor_id)
    return secret_arn


# Process-wide pool of dynamic (per-invocation) MCP toolsets, keyed by
# (server_name, actor_id). Persists across invocations within the same
# warm container — repeated calls from the same actor to the same
# connector reuse an existing connection rather than reconnecting every
# time. Mirrors strands_agent/src/handler.py's _dynamic_mcp_clients.
_dynamic_toolset_pool: dict[tuple[str, str], McpToolset] = {}


class DynamicMcpToolset(BaseToolset):
    """Resolves per-invocation MCP servers from session state, with connection pooling.

    Unlike ``build_mcp_toolsets`` (deploy-time config, resolved once at
    cold start), this reads the invocation payload's ``dynamic_mcp_servers``
    list back out of session state on every call — ``LlmAgent.canonical_tools()``
    calls ``get_tools()`` on every ``BaseToolset`` in ``tools`` fresh each
    turn, so this naturally re-resolves per invocation without needing to
    mutate an already-built agent's tool list.

    ``handler.py`` is responsible for putting ``dynamic_mcp_servers`` and
    ``actor_id`` into session state via ``Runner.run_async``'s
    ``state_delta`` before each invocation.
    """

    def __init__(self, static_server_names: set[str] | None = None) -> None:
        super().__init__()
        self._static_server_names = static_server_names or set()

    async def get_tools(self, readonly_context=None) -> list:
        if readonly_context is None:
            return []

        raw_servers = readonly_context.state.get("dynamic_mcp_servers")
        if not raw_servers:
            return []
        actor_id = readonly_context.state.get("actor_id") or "loom-agent"

        tools: list = []
        for server in parse_mcp_servers(raw_servers):
            if not server.enabled:
                continue
            if server.name in self._static_server_names:
                logger.warning(
                    "Dynamic MCP server '%s' collides with a statically configured "
                    "server name, skipping",
                    server.name,
                )
                continue
            if server.auth and server.auth.credentials_secret_arn:
                server.auth.credentials_secret_arn = _substitute_actor_id(
                    server.auth.credentials_secret_arn, actor_id,
                )

            pool_key = (server.name, actor_id)
            toolset = _dynamic_toolset_pool.get(pool_key)
            if toolset is None:
                toolset = _build_single_toolset(server)
                if toolset is None:
                    continue
                _dynamic_toolset_pool[pool_key] = toolset
                logger.info(
                    "Pooled new dynamic MCP toolset for server '%s' actor '%s'",
                    server.name, actor_id,
                )
            else:
                logger.debug(
                    "Reusing pooled dynamic MCP toolset for server '%s' actor '%s'",
                    server.name, actor_id,
                )

            try:
                tools.extend(await toolset.get_tools(readonly_context))
            except Exception as e:
                logger.warning(
                    "Failed to get tools from dynamic MCP server '%s': %s",
                    server.name, e,
                )

        return tools

    async def close(self) -> None:
        """Close all pooled connections — called at agent/container teardown, not per-invocation."""
        for toolset in _dynamic_toolset_pool.values():
            try:
                await toolset.close()
            except Exception as e:
                logger.warning("Error closing pooled MCP toolset: %s", e)
        _dynamic_toolset_pool.clear()
