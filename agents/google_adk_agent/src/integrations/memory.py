"""AgentCore Memory integration using Google ADK agent callbacks.

Ported from ``agents/strands_agent/src/integrations/memory.py``. The boto3
AgentCore Memory calls (``retrieve_memory_records`` / ``create_event``) are
identical — AgentCore Memory is a plain AWS service, not Strands-specific.
Only the hook mechanism differs: ADK has no direct equivalent of Strands'
``BeforeInvocationEvent``/``AfterInvocationEvent``, so this uses
``before_agent_callback``/``after_agent_callback`` on ``LlmAgent`` instead.

Retrieved records are stashed in ``context.state["_loom_retrieved_memory"]``
for the agent's instruction callable to surface to the model (see
``agent.py::_build_instruction``) — ADK has no built-in "inject into this
turn's context" primitive equivalent to Strands' ``invocation_state``.
"""

import asyncio
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any

import boto3
from botocore.exceptions import ClientError
from google.genai import types

logger = logging.getLogger(__name__)

_DEFAULT_NAMESPACE = "loom"
_DEFAULT_ACTOR_ID = "loom-agent"

# AWS actorId constraint: [a-zA-Z0-9][a-zA-Z0-9-_/]*(?::[a-zA-Z0-9-_/]+)*[a-zA-Z0-9-_/]*
_ACTOR_ID_INVALID_CHARS = re.compile(r"[^a-zA-Z0-9\-_/:]")


def _sanitize_actor_id(raw: str) -> str:
    """Sanitize actor_id to comply with AWS actorId constraints as a fallback."""
    sanitized = _ACTOR_ID_INVALID_CHARS.sub("-", raw)
    if not sanitized or not sanitized[0].isalnum():
        sanitized = "u-" + sanitized
    return sanitized


def _content_text(content: types.Content | None) -> str:
    """Extract the first text part from a genai Content object."""
    if content is None or not content.parts:
        return ""
    for part in content.parts:
        if part.text:
            return part.text
    return ""


class MemoryCallbacks:
    """Loads/saves conversation context via AgentCore Memory around a turn.

    Reads the memory store ID from the ``MEMORY_STORE_ID`` environment
    variable. If unset, both callbacks are no-ops so callers can safely
    attach this regardless of whether memory is enabled.

    Attach via::

        memory = MemoryCallbacks(memory_store_id=...)
        LlmAgent(
            before_agent_callback=memory.on_before_agent,
            after_agent_callback=memory.on_after_agent,
            ...
        )
    """

    def __init__(self, memory_store_id: str | None = None) -> None:
        store_id = memory_store_id or os.environ.get("MEMORY_STORE_ID", "")
        self.memory_store_id: str | None = store_id if store_id else None
        self._client: Any = None

        # Per-invocation counters for cost tracking
        self.retrievals: int = 0
        self.events_sent: int = 0
        self._pre_invocation_event_count: int = 0

        if not self.memory_store_id:
            logger.info("MemoryCallbacks: MEMORY_STORE_ID not set; disabled")

    @property
    def client(self) -> Any:
        """Lazy-initialise the bedrock-agentcore client."""
        if self._client is None and self.memory_store_id:
            self._client = boto3.client(
                "bedrock-agentcore",
                region_name=os.environ.get("AWS_REGION", "us-east-1"),
            )
        return self._client

    async def on_before_agent(self, context) -> "types.Content | None":
        """Load conversation history from AgentCore Memory before the turn."""
        self.retrievals = 0
        self.events_sent = 0
        session = context.session
        self._pre_invocation_event_count = len(session.events) if session else 0

        if not self.memory_store_id:
            return None

        query = _content_text(context.user_content)
        if not query:
            logger.info("MemoryCallbacks: no query text found; skipping retrieval")
            return None

        try:
            response = await asyncio.to_thread(
                self.client.retrieve_memory_records,
                memoryId=self.memory_store_id,
                namespace=_DEFAULT_NAMESPACE,
                searchCriteria={"searchQuery": query},
            )
            records = response.get("memoryRecordSummaries", [])
            self.retrievals = len(records)
            logger.info(
                "MemoryCallbacks: retrieved %d memory record(s) from store '%s'",
                len(records), self.memory_store_id,
            )
            if records:
                context.state["_loom_retrieved_memory"] = records
        except ClientError as e:
            if e.response["Error"]["Code"] == "AccessDeniedException":
                logger.warning("Access denied retrieving memory from store '%s': %s", self.memory_store_id, e.response["Error"]["Message"])
            else:
                logger.exception("Failed to retrieve memory from store '%s'", self.memory_store_id)
        except Exception:
            logger.exception("Failed to retrieve memory from store '%s'", self.memory_store_id)
        return None

    async def on_after_agent(self, context) -> "types.Content | None":
        """Save this turn's new messages to AgentCore Memory after the run."""
        if not self.memory_store_id:
            self._emit_telemetry()
            return None

        try:
            session = context.session
            events = session.events if session else []
            new_events = events[self._pre_invocation_event_count:]
            if not new_events:
                logger.info("MemoryCallbacks: no new events to save")
                return None

            now = datetime.now(timezone.utc)
            session_id = session.id if session else ""
            actor_id = _sanitize_actor_id(context.user_id or _DEFAULT_ACTOR_ID)

            for event in new_events:
                text = _content_text(getattr(event, "content", None))
                if not text:
                    continue
                role = "ASSISTANT" if event.author and event.author != "user" else "USER"

                create_kwargs: dict[str, Any] = {
                    "memoryId": self.memory_store_id,
                    "actorId": actor_id,
                    "eventTimestamp": now,
                    "payload": [
                        {"conversational": {"content": {"text": text}, "role": role}}
                    ],
                }
                if session_id:
                    create_kwargs["sessionId"] = session_id

                await asyncio.to_thread(self.client.create_event, **create_kwargs)
                self.events_sent += 1

            logger.info(
                "MemoryCallbacks: created %d event(s) in memory store '%s'",
                self.events_sent, self.memory_store_id,
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "AccessDeniedException":
                logger.warning("Access denied saving memory to store '%s': %s", self.memory_store_id, e.response["Error"]["Message"])
            else:
                logger.exception("Failed to save memory to store '%s'", self.memory_store_id)
        except Exception:
            logger.exception("Failed to save memory to store '%s'", self.memory_store_id)
        finally:
            self._emit_telemetry()
        return None

    def _emit_telemetry(self) -> None:
        """Emit a structured log line with memory usage counters for cost tracking."""
        logger.info(
            "LOOM_MEMORY_TELEMETRY: retrievals=%d, events_sent=%d",
            self.retrievals, self.events_sent,
        )
