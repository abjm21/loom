"""Tests for MCP toolset construction."""

import asyncio
import unittest
from unittest.mock import patch

from src.config import MCPServerConfig, AuthConfig
from src.integrations.mcp_client import (
    build_mcp_toolsets, has_deferred_auth_servers, _header_provider_for,
    DynamicMcpToolset, _dynamic_toolset_pool, _substitute_actor_id,
)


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


class _FakeReadonlyContext:
    """Minimal stand-in for ADK's ReadonlyContext — only ``.state`` is used."""

    def __init__(self, state: dict | None = None) -> None:
        self.state = state or {}


class _FakeToolset:
    """Stand-in for a built McpToolset, avoiding real network connections."""

    def __init__(self, tools: list | None = None) -> None:
        self._tools = tools if tools is not None else ["tool-a"]
        self.get_tools_calls = 0
        self.closed = False

    async def get_tools(self, readonly_context=None) -> list:
        self.get_tools_calls += 1
        return self._tools

    async def close(self) -> None:
        self.closed = True


def _dynamic_server(name: str = "dyn1", enabled: bool = True, auth: dict | None = None) -> dict:
    entry = {"name": name, "enabled": enabled, "transport": "streamable_http", "endpoint_url": "https://example.com/mcp"}
    if auth is not None:
        entry["auth"] = auth
    return entry


class TestDynamicMcpToolset(unittest.TestCase):
    def _run(self, coro):
        return asyncio.run(coro)

    def setUp(self) -> None:
        _dynamic_toolset_pool.clear()
        self.addCleanup(_dynamic_toolset_pool.clear)

    def test_no_readonly_context_returns_empty(self) -> None:
        toolset = DynamicMcpToolset()
        self.assertEqual(self._run(toolset.get_tools(None)), [])

    def test_no_dynamic_servers_in_state_returns_empty(self) -> None:
        toolset = DynamicMcpToolset()
        ctx = _FakeReadonlyContext(state={})
        self.assertEqual(self._run(toolset.get_tools(ctx)), [])

    def test_disabled_dynamic_server_skipped(self) -> None:
        toolset = DynamicMcpToolset()
        ctx = _FakeReadonlyContext(state={
            "actor_id": "actor-1", "dynamic_mcp_servers": [_dynamic_server(enabled=False)],
        })
        self.assertEqual(self._run(toolset.get_tools(ctx)), [])

    @patch("src.integrations.mcp_client._build_single_toolset")
    def test_builds_and_returns_tools_for_actor(self, mock_build) -> None:
        fake = _FakeToolset(tools=["t1"])
        mock_build.return_value = fake
        toolset = DynamicMcpToolset()
        ctx = _FakeReadonlyContext(state={
            "actor_id": "actor-1", "dynamic_mcp_servers": [_dynamic_server()],
        })
        result = self._run(toolset.get_tools(ctx))
        self.assertEqual(result, ["t1"])
        mock_build.assert_called_once()
        self.assertEqual(fake.get_tools_calls, 1)
        self.assertIn(("dyn1", "actor-1"), _dynamic_toolset_pool)

    @patch("src.integrations.mcp_client._build_single_toolset")
    def test_reuses_pooled_toolset_for_same_actor_and_server(self, mock_build) -> None:
        mock_build.return_value = _FakeToolset()
        toolset = DynamicMcpToolset()
        ctx = _FakeReadonlyContext(state={
            "actor_id": "actor-1", "dynamic_mcp_servers": [_dynamic_server()],
        })
        self._run(toolset.get_tools(ctx))
        self._run(toolset.get_tools(ctx))
        # Built once; the second call reuses the pooled instance.
        mock_build.assert_called_once()
        pooled = _dynamic_toolset_pool[("dyn1", "actor-1")]
        self.assertEqual(pooled.get_tools_calls, 2)

    @patch("src.integrations.mcp_client._build_single_toolset")
    def test_different_actors_get_isolated_toolsets(self, mock_build) -> None:
        mock_build.side_effect = lambda server: _FakeToolset()
        toolset = DynamicMcpToolset()
        ctx1 = _FakeReadonlyContext(state={"actor_id": "actor-1", "dynamic_mcp_servers": [_dynamic_server()]})
        ctx2 = _FakeReadonlyContext(state={"actor_id": "actor-2", "dynamic_mcp_servers": [_dynamic_server()]})
        self._run(toolset.get_tools(ctx1))
        self._run(toolset.get_tools(ctx2))
        self.assertEqual(mock_build.call_count, 2)
        self.assertEqual(set(_dynamic_toolset_pool.keys()), {("dyn1", "actor-1"), ("dyn1", "actor-2")})

    def test_name_colliding_with_static_server_skipped(self) -> None:
        toolset = DynamicMcpToolset(static_server_names={"dyn1"})
        ctx = _FakeReadonlyContext(state={
            "actor_id": "actor-1", "dynamic_mcp_servers": [_dynamic_server(name="dyn1")],
        })
        with patch("src.integrations.mcp_client._build_single_toolset") as mock_build:
            result = self._run(toolset.get_tools(ctx))
        self.assertEqual(result, [])
        mock_build.assert_not_called()

    @patch("src.integrations.mcp_client._build_single_toolset")
    def test_unsupported_server_build_returns_none_skipped(self, mock_build) -> None:
        mock_build.return_value = None
        toolset = DynamicMcpToolset()
        ctx = _FakeReadonlyContext(state={
            "actor_id": "actor-1", "dynamic_mcp_servers": [_dynamic_server()],
        })
        result = self._run(toolset.get_tools(ctx))
        self.assertEqual(result, [])
        self.assertNotIn(("dyn1", "actor-1"), _dynamic_toolset_pool)

    @patch("src.integrations.mcp_client._build_single_toolset")
    def test_get_tools_error_from_pooled_toolset_is_swallowed(self, mock_build) -> None:
        class _FailingToolset(_FakeToolset):
            async def get_tools(self, readonly_context=None) -> list:
                raise RuntimeError("connection refused")

        mock_build.return_value = _FailingToolset()
        toolset = DynamicMcpToolset()
        ctx = _FakeReadonlyContext(state={
            "actor_id": "actor-1", "dynamic_mcp_servers": [_dynamic_server()],
        })
        result = self._run(toolset.get_tools(ctx))
        self.assertEqual(result, [])

    @patch("src.integrations.mcp_client._build_single_toolset")
    def test_missing_actor_id_defaults_to_loom_agent(self, mock_build) -> None:
        mock_build.return_value = _FakeToolset()
        toolset = DynamicMcpToolset()
        ctx = _FakeReadonlyContext(state={"dynamic_mcp_servers": [_dynamic_server()]})
        self._run(toolset.get_tools(ctx))
        self.assertIn(("dyn1", "loom-agent"), _dynamic_toolset_pool)

    @patch("src.integrations.mcp_client._build_single_toolset")
    def test_substitutes_actor_id_in_credentials_secret_arn(self, mock_build) -> None:
        mock_build.return_value = _FakeToolset()
        toolset = DynamicMcpToolset()
        server = _dynamic_server(auth={
            "type": "api_key", "credentials_secret_arn": "arn:aws:secretsmanager:us-east-1:123:secret:{actor_id}-key",
        })
        ctx = _FakeReadonlyContext(state={"actor_id": "user-42", "dynamic_mcp_servers": [server]})
        self._run(toolset.get_tools(ctx))
        called_server = mock_build.call_args[0][0]
        self.assertEqual(
            called_server.auth.credentials_secret_arn,
            "arn:aws:secretsmanager:us-east-1:123:secret:user-42-key",
        )

    @patch("src.integrations.mcp_client._build_single_toolset")
    def test_close_closes_pooled_toolsets_and_clears_pool(self, mock_build) -> None:
        fake = _FakeToolset()
        mock_build.return_value = fake
        toolset = DynamicMcpToolset()
        ctx = _FakeReadonlyContext(state={
            "actor_id": "actor-1", "dynamic_mcp_servers": [_dynamic_server()],
        })
        self._run(toolset.get_tools(ctx))
        self._run(toolset.close())
        self.assertTrue(fake.closed)
        self.assertEqual(_dynamic_toolset_pool, {})


class TestSubstituteActorId(unittest.TestCase):
    def test_substitutes_placeholder(self) -> None:
        self.assertEqual(
            _substitute_actor_id("arn:aws:secretsmanager:us-east-1:123:secret:{actor_id}-key", "user-1"),
            "arn:aws:secretsmanager:us-east-1:123:secret:user-1-key",
        )

    def test_no_placeholder_returns_unchanged(self) -> None:
        arn = "arn:aws:secretsmanager:us-east-1:123:secret:key"
        self.assertEqual(_substitute_actor_id(arn, "user-1"), arn)

    def test_empty_arn_returns_unchanged(self) -> None:
        self.assertEqual(_substitute_actor_id("", "user-1"), "")


if __name__ == "__main__":
    unittest.main()
