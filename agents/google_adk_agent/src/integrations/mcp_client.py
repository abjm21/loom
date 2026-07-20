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

Deliberately NOT ported in this pass (unlike the Strands version):
- Surfacing acquired-token telemetry as stream events (Strands' handler
  drains a ``_token_info_events`` queue into the SSE response; ADK's
  handler doesn't have an equivalent event type yet). Token exchange
  and caching still work — only the "tell the frontend what token was
  used" telemetry is omitted.
- Dynamic per-invocation MCP server pooling keyed by (server, actor_id).
  Only the static, deploy-time-configured servers are attached.
"""

import logging
import os
import time
from typing import Any

import httpx
from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams

from bedrock_agentcore.runtime.context import BedrockAgentCoreContext
from bedrock_agentcore.services.identity import IdentityClient

from src.config import MCPServerConfig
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


def build_mcp_toolsets(servers: list[MCPServerConfig]) -> list[McpToolset]:
    """Build ``McpToolset`` instances for enabled, statically-configured servers."""
    toolsets: list[McpToolset] = []
    for server in servers:
        if not server.enabled:
            continue
        if server.transport != "streamable_http":
            logger.warning(
                "MCP server '%s': transport '%s' not supported in this pass, skipping",
                server.name, server.transport,
            )
            continue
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
            continue

        connection_params = StreamableHTTPConnectionParams(url=server.endpoint_url)
        header_provider = _header_provider_for(server)

        try:
            toolset = McpToolset(
                connection_params=connection_params,
                tool_name_prefix=server.name,
                header_provider=header_provider,
            )
            toolsets.append(toolset)
            logger.info("Configured MCP toolset for server '%s'", server.name)
        except Exception as e:
            logger.warning("Failed to configure MCP toolset for '%s': %s", server.name, e)

    return toolsets
