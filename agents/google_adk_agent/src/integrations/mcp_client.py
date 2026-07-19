"""MCP tool client integration for Google ADK agents.

Ported from ``agents/strands_agent/src/integrations/mcp_client.py``, but
much thinner: ADK ships a native ``McpToolset`` that handles the
transport/session/tool-registration plumbing Strands' 522-line version had
to hand-roll. This first pass covers:

- ``streamable_http`` transport (the only transport Loom's UI exposes today)
- ``api_key`` auth, via ``McpToolset``'s ``header_provider``

Deliberately NOT ported in this pass (unlike the Strands version):
- OAuth2 / OBO (on-behalf-of) token exchange servers — ``McpToolset``
  supports ``auth_scheme``/``auth_credential`` for this, but wiring it to
  Loom's ``AuthConfig.credential_provider_name`` / workload-identity flow
  needs its own design pass, not a mechanical port.
- Dynamic per-invocation MCP server pooling keyed by (server, actor_id).
  Only the static, deploy-time-configured servers are attached.
"""

import logging
from typing import Any

from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams

from src.config import MCPServerConfig
from src.integrations.secrets import resolve_secret

logger = logging.getLogger(__name__)


def has_deferred_auth_servers(servers: list[MCPServerConfig]) -> bool:
    """True if any enabled server needs invocation-time auth context.

    Kept for interface parity with the Strands module. Since OAuth2/OBO
    servers are not yet supported here (see module docstring), this always
    returns False for now — auth resolution below only handles api_key,
    which is available at cold start.
    """
    return False


def _header_provider_for(server: MCPServerConfig):
    """Build a ``header_provider`` callable for api_key-authenticated servers."""
    auth = server.auth
    if auth is None or auth.type != "api_key" or not auth.credentials_secret_arn:
        return None

    header_name = auth.api_key_header_name or "x-api-key"

    def _provider(_readonly_context) -> dict[str, str]:
        api_key = resolve_secret(auth.credentials_secret_arn)
        return {header_name: api_key}

    return _provider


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
        if server.auth and server.auth.type == "oauth2":
            logger.warning(
                "MCP server '%s': OAuth2 auth not supported in this pass, skipping",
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
