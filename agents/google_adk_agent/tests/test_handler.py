"""Tests for the handler entry point."""

import asyncio
import unittest
from unittest.mock import patch, MagicMock, AsyncMock

from google.adk.events.event import Event
from google.genai import types

import src.handler as handler
from src.handler import invoke, _build_resume_message, _extract_text


class TestInvokeHandler(unittest.TestCase):
    """Tests for the async invoke entrypoint."""

    def _run_async(self, coro):
        return asyncio.run(coro)

    async def _collect_events(self, payload: dict) -> list:
        events = []
        async for event in invoke(payload):
            events.append(event)
        return events

    def setUp(self) -> None:
        self._ensure_session_patch = patch("src.handler._ensure_session", new=AsyncMock())
        self._ensure_session_patch.start()
        self.addCleanup(self._ensure_session_patch.stop)

    @patch("src.handler._get_runner")
    def test_invoke_streams_text(self, mock_get_runner: MagicMock) -> None:
        mock_runner = MagicMock()

        async def mock_run_async(*, user_id, session_id, new_message, state_delta=None):
            yield Event(
                invocation_id="i1", author="loom_agent",
                content=types.Content(role="model", parts=[types.Part(text="Hello ")]),
            )
            yield Event(
                invocation_id="i1", author="loom_agent",
                content=types.Content(role="model", parts=[types.Part(text="world")]),
            )

        mock_runner.run_async = mock_run_async
        mock_get_runner.return_value = mock_runner

        events = self._run_async(self._collect_events({"session_id": "s1", "actor_id": "a1", "prompt": "hi"}))
        self.assertEqual(events, ["Hello ", "world"])

    @patch("src.handler._get_runner")
    def test_invoke_emits_tool_use(self, mock_get_runner: MagicMock) -> None:
        mock_runner = MagicMock()

        async def mock_run_async(*, user_id, session_id, new_message, state_delta=None):
            fc = types.FunctionCall(id="call-1", name="search_docs", args={"query": "x"})
            yield Event(
                invocation_id="i1", author="loom_agent",
                content=types.Content(role="model", parts=[types.Part(function_call=fc)]),
            )

        mock_runner.run_async = mock_run_async
        mock_get_runner.return_value = mock_runner

        events = self._run_async(self._collect_events({"session_id": "s1", "actor_id": "a1", "prompt": "hi"}))
        self.assertEqual(events, [{"tool_use": {"name": "search_docs", "id": "call-1"}}])

    @patch("src.handler._get_runner")
    def test_invoke_emits_interrupt_on_confirmation(self, mock_get_runner: MagicMock) -> None:
        mock_runner = MagicMock()

        async def mock_run_async(*, user_id, session_id, new_message, state_delta=None):
            fc = types.FunctionCall(
                id="confirm-xyz", name="adk_request_confirmation",
                args={
                    "originalFunctionCall": {"id": "call-1", "name": "delete_file", "args": {}},
                    "toolConfirmation": {
                        "hint": "Authorize delete_file",
                        "payload": {"tool_name": "delete_file", "policy_name": "p1"},
                    },
                },
            )
            yield Event(
                invocation_id="i1", author="loom_agent",
                content=types.Content(role="model", parts=[types.Part(function_call=fc)]),
            )

        mock_runner.run_async = mock_run_async
        mock_get_runner.return_value = mock_runner

        events = self._run_async(self._collect_events({"session_id": "s1", "actor_id": "a1", "prompt": "delete it"}))
        self.assertEqual(len(events), 1)
        interrupt = events[0]["interrupt"]
        self.assertEqual(interrupt["stopReason"], "interrupt")
        self.assertEqual(interrupt["interrupts"][0]["id"], "confirm-xyz")
        self.assertEqual(interrupt["interrupts"][0]["name"], "delete_file")
        self.assertEqual(interrupt["interrupts"][0]["reason"]["tool_name"], "delete_file")

    @patch("src.handler._get_runner")
    def test_invoke_threads_actor_id_into_state_delta(self, mock_get_runner: MagicMock) -> None:
        mock_runner = MagicMock()
        captured = {}

        async def mock_run_async(*, user_id, session_id, new_message, state_delta=None):
            captured["state_delta"] = state_delta
            yield Event(
                invocation_id="i1", author="loom_agent",
                content=types.Content(role="model", parts=[types.Part(text="hi")]),
            )

        mock_runner.run_async = mock_run_async
        mock_get_runner.return_value = mock_runner

        self._run_async(self._collect_events({"session_id": "s1", "actor_id": "a1", "prompt": "hi"}))
        self.assertEqual(captured["state_delta"], {"actor_id": "a1"})

    @patch("src.handler._get_runner")
    def test_invoke_threads_dynamic_mcp_servers_into_state_delta(self, mock_get_runner: MagicMock) -> None:
        mock_runner = MagicMock()
        captured = {}

        async def mock_run_async(*, user_id, session_id, new_message, state_delta=None):
            captured["state_delta"] = state_delta
            yield Event(
                invocation_id="i1", author="loom_agent",
                content=types.Content(role="model", parts=[types.Part(text="hi")]),
            )

        mock_runner.run_async = mock_run_async
        mock_get_runner.return_value = mock_runner

        dynamic_servers = [{"name": "s1", "enabled": True, "transport": "streamable_http", "url": "https://example.com"}]
        self._run_async(self._collect_events({
            "session_id": "s1", "actor_id": "a1", "prompt": "hi",
            "dynamic_mcp_servers": dynamic_servers,
        }))
        self.assertEqual(captured["state_delta"], {"actor_id": "a1", "dynamic_mcp_servers": dynamic_servers})

    @patch("src.handler._get_runner")
    def test_invoke_streams_error_on_exception(self, mock_get_runner: MagicMock) -> None:
        mock_runner = MagicMock()

        async def mock_run_async(*, user_id, session_id, new_message, state_delta=None):
            raise RuntimeError("boom")
            yield  # pragma: no cover — makes this an async generator

        mock_runner.run_async = mock_run_async
        mock_get_runner.return_value = mock_runner

        events = self._run_async(self._collect_events({"session_id": "s1", "actor_id": "a1", "prompt": "hi"}))
        self.assertEqual(len(events), 1)
        self.assertIn("RuntimeError: boom", events[0])


class TestBuildResumeMessage(unittest.TestCase):
    def test_approved_response(self) -> None:
        content = _build_resume_message([{"interruptResponse": {"interruptId": "id1", "name": "t", "response": "y"}}])
        fr = content.parts[0].function_response
        self.assertEqual(fr.id, "id1")
        self.assertEqual(fr.name, "adk_request_confirmation")
        self.assertTrue(fr.response["confirmed"])
        self.assertEqual(fr.response["payload"], {})

    def test_denied_response(self) -> None:
        content = _build_resume_message([{"interruptResponse": {"interruptId": "id1", "name": "t", "response": "n"}}])
        self.assertFalse(content.parts[0].function_response.response["confirmed"])

    def test_trust_response(self) -> None:
        content = _build_resume_message([{"interruptResponse": {"interruptId": "id1", "name": "t", "response": "t"}}])
        fr = content.parts[0].function_response
        self.assertTrue(fr.response["confirmed"])
        self.assertTrue(fr.response["payload"]["trust"])


class TestExtractText(unittest.TestCase):
    def test_none_content(self) -> None:
        self.assertEqual(_extract_text(None), "")

    def test_concatenates_multiple_text_parts(self) -> None:
        content = types.Content(role="model", parts=[types.Part(text="a"), types.Part(text="b")])
        self.assertEqual(_extract_text(content), "ab")


if __name__ == "__main__":
    unittest.main()
