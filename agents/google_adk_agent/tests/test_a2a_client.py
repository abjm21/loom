"""Tests for the (unimplemented) A2A client integration."""

import unittest

from src.config import A2AAgentConfig
from src.integrations.a2a_client import create_a2a_clients


class TestCreateA2aClients(unittest.TestCase):
    def test_no_enabled_agents_returns_empty(self) -> None:
        agents = [A2AAgentConfig(name="a1", enabled=False)]
        self.assertEqual(create_a2a_clients(agents), [])

    def test_empty_list_returns_empty(self) -> None:
        self.assertEqual(create_a2a_clients([]), [])

    def test_enabled_agent_raises_not_implemented(self) -> None:
        agents = [A2AAgentConfig(name="summarizer", enabled=True, endpoint_url="https://a2a.example.com")]
        with self.assertRaises(NotImplementedError) as ctx:
            create_a2a_clients(agents)
        self.assertIn("summarizer", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
