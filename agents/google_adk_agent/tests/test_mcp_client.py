"""Tests for MCP toolset construction."""

import unittest

from src.config import MCPServerConfig, AuthConfig
from src.integrations.mcp_client import build_mcp_toolsets, has_deferred_auth_servers


class TestBuildMcpToolsets(unittest.TestCase):
    def test_disabled_server_skipped(self) -> None:
        servers = [MCPServerConfig(name="s1", enabled=False, endpoint_url="https://x")]
        self.assertEqual(build_mcp_toolsets(servers), [])

    def test_non_streamable_http_transport_skipped(self) -> None:
        servers = [MCPServerConfig(name="s1", enabled=True, transport="stdio", endpoint_url="https://x")]
        self.assertEqual(build_mcp_toolsets(servers), [])

    def test_oauth2_server_skipped(self) -> None:
        servers = [MCPServerConfig(
            name="s1", enabled=True, transport="streamable_http", endpoint_url="https://x",
            auth=AuthConfig(type="oauth2"),
        )]
        self.assertEqual(build_mcp_toolsets(servers), [])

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


if __name__ == "__main__":
    unittest.main()
