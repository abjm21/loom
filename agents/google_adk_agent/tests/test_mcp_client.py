"""Tests for MCP toolset construction."""

import unittest
from unittest.mock import patch

from src.config import MCPServerConfig, AuthConfig
from src.integrations.mcp_client import build_mcp_toolsets, has_deferred_auth_servers, _header_provider_for


class TestBuildMcpToolsets(unittest.TestCase):
    def test_disabled_server_skipped(self) -> None:
        servers = [MCPServerConfig(name="s1", enabled=False, endpoint_url="https://x")]
        self.assertEqual(build_mcp_toolsets(servers), [])

    def test_non_streamable_http_transport_skipped(self) -> None:
        servers = [MCPServerConfig(name="s1", enabled=True, transport="stdio", endpoint_url="https://x")]
        self.assertEqual(build_mcp_toolsets(servers), [])

    def test_oauth2_without_credential_provider_skipped(self) -> None:
        # oauth2 with no usable credentials is skipped outright, not
        # connected unauthenticated — matches Strands'
        # _attach_dynamic_mcp_servers precedent for the same case.
        servers = [MCPServerConfig(
            name="s1", enabled=True, transport="streamable_http", endpoint_url="https://x",
            auth=AuthConfig(type="oauth2"),
        )]
        self.assertEqual(build_mcp_toolsets(servers), [])

    def test_oauth2_with_credential_provider_builds_toolset(self) -> None:
        servers = [MCPServerConfig(
            name="s1", enabled=True, transport="streamable_http", endpoint_url="https://example.com/mcp",
            auth=AuthConfig(type="oauth2", credential_provider_name="my-provider", scopes="read write"),
        )]
        toolsets = build_mcp_toolsets(servers)
        self.assertEqual(len(toolsets), 1)

    def test_api_key_server_builds_toolset(self) -> None:
        servers = [MCPServerConfig(
            name="s1", enabled=True, transport="streamable_http", endpoint_url="https://example.com/mcp",
            auth=AuthConfig(type="api_key", credentials_secret_arn="arn:aws:secretsmanager:us-east-1:123:secret:k"),
        )]
        toolsets = build_mcp_toolsets(servers)
        self.assertEqual(len(toolsets), 1)

    def test_no_auth_server_builds_toolset(self) -> None:
        servers = [MCPServerConfig(name="s1", enabled=True, transport="streamable_http", endpoint_url="https://example.com/mcp")]
        toolsets = build_mcp_toolsets(servers)
        self.assertEqual(len(toolsets), 1)

    def test_has_deferred_auth_servers_always_false(self) -> None:
        # OAuth2/OBO deferral isn't implemented yet in this pass — see module docstring.
        servers = [MCPServerConfig(name="s1", enabled=True, auth=AuthConfig(type="oauth2"))]
        self.assertFalse(has_deferred_auth_servers(servers))


class TestHeaderProviderForOAuth2(unittest.TestCase):
    def test_no_auth_returns_none(self) -> None:
        server = MCPServerConfig(name="s1", enabled=True, endpoint_url="https://x")
        self.assertIsNone(_header_provider_for(server))

    def test_oauth2_without_credential_provider_returns_none(self) -> None:
        server = MCPServerConfig(
            name="s1", enabled=True, endpoint_url="https://x",
            auth=AuthConfig(type="oauth2"),
        )
        self.assertIsNone(_header_provider_for(server))

    @patch("src.integrations.mcp_client._OAuth2Auth.get_authorization_header")
    def test_oauth2_provider_delegates_to_oauth2auth(self, mock_get_header) -> None:
        mock_get_header.return_value = {"Authorization": "Bearer test-token"}
        server = MCPServerConfig(
            name="s1", enabled=True, endpoint_url="https://x",
            auth=AuthConfig(type="oauth2", credential_provider_name="my-provider", scopes="read write"),
        )
        provider = _header_provider_for(server)
        self.assertIsNotNone(provider)
        result = provider(None)
        self.assertEqual(result, {"Authorization": "Bearer test-token"})
        mock_get_header.assert_called_once()

    def test_oauth2_provider_returns_empty_dict_without_workload_token(self) -> None:
        # No BedrockAgentCoreContext set in this test environment, so no
        # workload token is available — should degrade to {} (connect
        # unauthenticated), not raise.
        server = MCPServerConfig(
            name="s1", enabled=True, endpoint_url="https://x",
            auth=AuthConfig(type="oauth2", credential_provider_name="my-provider"),
        )
        provider = _header_provider_for(server)
        self.assertEqual(provider(None), {})


if __name__ == "__main__":
    unittest.main()
