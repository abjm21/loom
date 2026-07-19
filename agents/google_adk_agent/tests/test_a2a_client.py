"""Tests for A2A remote-agent tool construction."""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from a2a.types import AgentCard, AgentInterface, Message, Part, Role, StreamResponse, Task, TaskStatus

from src.config import A2AAgentConfig, AuthConfig
from src.integrations.a2a_client import (
    _build_httpx_client,
    _extract_text,
    create_a2a_clients,
)


class TestExtractText(unittest.TestCase):
    def test_extracts_from_message(self) -> None:
        resp = StreamResponse(message=Message(message_id="1", role=Role.ROLE_AGENT, parts=[Part(text="hi")]))
        self.assertEqual(_extract_text(resp), "hi")

    def test_extracts_from_task_status_message(self) -> None:
        resp = StreamResponse(task=Task(
            id="t1", context_id="c1",
            status=TaskStatus(message=Message(message_id="2", role=Role.ROLE_AGENT, parts=[Part(text="from task")])),
        ))
        self.assertEqual(_extract_text(resp), "from task")

    def test_concatenates_multiple_parts(self) -> None:
        resp = StreamResponse(message=Message(
            message_id="1", role=Role.ROLE_AGENT, parts=[Part(text="a"), Part(text="b")],
        ))
        self.assertEqual(_extract_text(resp), "ab")


class TestBuildHttpxClient(unittest.TestCase):
    def test_no_auth_configured(self) -> None:
        config = A2AAgentConfig(name="a1", enabled=True, endpoint_url="https://example.com")
        client = _build_httpx_client(config)
        self.assertIsNone(client.auth)

    def test_api_key_auth_not_wired_to_a2a(self) -> None:
        # A2A only supports the oauth2/credential_provider_name path in
        # this pass — api_key auth (used by MCP) has no effect here.
        config = A2AAgentConfig(
            name="a1", enabled=True, endpoint_url="https://example.com",
            auth=AuthConfig(type="api_key", credentials_secret_arn="arn:...:secret:k"),
        )
        client = _build_httpx_client(config)
        self.assertIsNone(client.auth)

    def test_oauth2_with_credential_provider_configures_auth(self) -> None:
        config = A2AAgentConfig(
            name="a1", enabled=True, endpoint_url="https://example.com",
            auth=AuthConfig(type="oauth2", credential_provider_name="my-provider"),
        )
        client = _build_httpx_client(config)
        self.assertIsNotNone(client.auth)
        self.assertEqual(client.auth._credential_provider_name, "my-provider")


class TestCreateA2aClients(unittest.TestCase):
    def test_disabled_agent_skipped(self) -> None:
        tools = create_a2a_clients([A2AAgentConfig(name="a1", enabled=False)])
        self.assertEqual(tools, [])

    def test_empty_list(self) -> None:
        self.assertEqual(create_a2a_clients([]), [])

    def test_enabled_agent_builds_tool(self) -> None:
        tools = create_a2a_clients([
            A2AAgentConfig(name="remote", enabled=True, endpoint_url="https://a2a.example.com/agent"),
        ])
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0].__name__, "a2a_remote")
        self.assertIn("remote", tools[0].__doc__)


class TestCallAgent(unittest.TestCase):
    """Tests for the built tool's actual invocation logic, with the SDK client mocked."""

    def _run_async(self, coro):
        return asyncio.run(coro)

    @patch("src.integrations.a2a_client.ClientFactory")
    @patch("src.integrations.a2a_client.A2ACardResolver")
    def test_call_agent_sends_message_and_returns_text(self, mock_resolver_cls, mock_factory_cls) -> None:
        mock_card = AgentCard(name="remote", supported_interfaces=[AgentInterface(url="https://a2a.example.com/agent/", protocol_binding="JSONRPC")])
        mock_resolver = MagicMock()
        mock_resolver.get_agent_card = AsyncMock(return_value=mock_card)
        mock_resolver_cls.return_value = mock_resolver

        mock_client = MagicMock()

        async def fake_send_message(request):
            yield StreamResponse(message=Message(message_id="r1", role=Role.ROLE_AGENT, parts=[Part(text="pong")]))

        mock_client.send_message = fake_send_message
        mock_factory = MagicMock()
        mock_factory.create.return_value = mock_client
        mock_factory_cls.return_value = mock_factory

        tools = create_a2a_clients([
            A2AAgentConfig(name="remote", enabled=True, endpoint_url="https://a2a.example.com/agent"),
        ])
        result = self._run_async(tools[0]("ping"))
        self.assertEqual(result, "pong")
        mock_factory.create.assert_called_once_with(mock_card)

    @patch("src.integrations.a2a_client.ClientFactory")
    @patch("src.integrations.a2a_client.A2ACardResolver")
    def test_call_agent_overrides_internal_agentcore_url(self, mock_resolver_cls, mock_factory_cls) -> None:
        # Agent card reports an internal AgentCore URL that doesn't match
        # the configured endpoint — must be overridden before use.
        mock_card = AgentCard(name="remote", supported_interfaces=[AgentInterface(url="http://localhost:8081/", protocol_binding="JSONRPC")])
        mock_resolver = MagicMock()
        mock_resolver.get_agent_card = AsyncMock(return_value=mock_card)
        mock_resolver_cls.return_value = mock_resolver

        mock_client = MagicMock()

        async def fake_send_message(request):
            yield StreamResponse(message=Message(message_id="r1", role=Role.ROLE_AGENT, parts=[Part(text="ok")]))

        mock_client.send_message = fake_send_message
        mock_factory = MagicMock()
        mock_factory.create.return_value = mock_client
        mock_factory_cls.return_value = mock_factory

        tools = create_a2a_clients([
            A2AAgentConfig(name="remote", enabled=True, endpoint_url="https://public.example.com/agent"),
        ])
        self._run_async(tools[0]("ping"))
        self.assertEqual(mock_card.supported_interfaces[0].url, "https://public.example.com/agent/")

    @patch("src.integrations.a2a_client.ClientFactory")
    @patch("src.integrations.a2a_client.A2ACardResolver")
    def test_call_agent_propagates_errors(self, mock_resolver_cls, mock_factory_cls) -> None:
        mock_resolver = MagicMock()
        mock_resolver.get_agent_card = AsyncMock(side_effect=RuntimeError("card fetch failed"))
        mock_resolver_cls.return_value = mock_resolver

        tools = create_a2a_clients([
            A2AAgentConfig(name="remote", enabled=True, endpoint_url="https://a2a.example.com/agent"),
        ])
        with self.assertRaises(RuntimeError):
            self._run_async(tools[0]("ping"))


if __name__ == "__main__":
    unittest.main()
