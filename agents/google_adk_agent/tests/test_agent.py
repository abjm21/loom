"""Tests for ADK agent/model construction."""

import unittest
from unittest.mock import patch

from src.agent import _build_model, build_agent
from src.config import AgentConfig


class TestBuildModel(unittest.TestCase):
    def test_bedrock_needs_no_secret(self) -> None:
        config = AgentConfig(system_prompt="test", model_id="anthropic.claude-3-sonnet", provider="bedrock")
        model = _build_model(config)
        self.assertEqual(model.model, "bedrock/anthropic.claude-3-sonnet")

    def test_unsupported_provider_raises(self) -> None:
        config = AgentConfig(system_prompt="test", model_id="m", provider="made-up")
        with self.assertRaises(ValueError):
            _build_model(config)

    def test_gemini_requires_secret_arn(self) -> None:
        config = AgentConfig(system_prompt="test", model_id="gemini-2.0-flash", provider="gemini")
        with self.assertRaises(ValueError) as ctx:
            _build_model(config)
        self.assertIn("api_key_secret_arn", str(ctx.exception))

    @patch("src.agent.resolve_secret", return_value="fake-api-key")
    def test_gemini_model_string(self, mock_resolve) -> None:
        config = AgentConfig(
            system_prompt="test", model_id="gemini-2.0-flash", provider="gemini",
            api_key_secret_arn="arn:aws:secretsmanager:us-east-1:123:secret:gemini-key",
        )
        model = _build_model(config)
        self.assertEqual(model.model, "gemini/gemini-2.0-flash")
        mock_resolve.assert_called_once_with(config.api_key_secret_arn)

    @patch("src.agent.resolve_secret", return_value="fake-api-key")
    def test_litellm_custom_proxy_uses_bare_model_id(self, mock_resolve) -> None:
        config = AgentConfig(
            system_prompt="test", model_id="my-proxy-model", provider="litellm",
            base_url="https://proxy.example.com", api_key_secret_arn="arn:...:secret:key",
        )
        model = _build_model(config)
        self.assertEqual(model.model, "my-proxy-model")


class TestBuildAgent(unittest.TestCase):
    def test_build_agent_with_no_integrations(self) -> None:
        config = AgentConfig(system_prompt="You are helpful.", model_id="anthropic.claude-3-sonnet", provider="bedrock")
        agent, approval, memory = build_agent(config)
        self.assertEqual(agent.name, "loom_agent")
        # DynamicMcpToolset is always present, regardless of static config
        # (see agent.py's build_agent — it resolves per-invocation
        # dynamic_mcp_servers independent of deploy-time MCP servers).
        self.assertEqual(len(agent.tools), 1)
        from src.integrations.mcp_client import DynamicMcpToolset
        self.assertIsInstance(agent.tools[0], DynamicMcpToolset)
        self.assertIsNone(memory.memory_store_id)

    def test_build_agent_with_memory_enabled(self) -> None:
        from src.config import IntegrationsConfig, MemoryConfig, MemoryResourceConfig
        config = AgentConfig(
            system_prompt="You are helpful.", model_id="anthropic.claude-3-sonnet", provider="bedrock",
            integrations=IntegrationsConfig(
                memory=MemoryConfig(enabled=True, resources=[MemoryResourceConfig(name="m1", memory_id="mem-123")])
            ),
        )
        agent, approval, memory = build_agent(config)
        self.assertEqual(memory.memory_store_id, "mem-123")


if __name__ == "__main__":
    unittest.main()
