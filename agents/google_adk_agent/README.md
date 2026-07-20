# Google ADK Agent

An AgentCore Runtime agent built on [Google's Agent Development Kit
(ADK)](https://google.github.io/adk-docs/), as an alternative to
`agents/strands_agent`. Same platform contract — `AGENT_CONFIG_JSON` /
`AGENT_CONFIG_PATH` in, `/invocations` + `/ping` via `BedrockAgentCoreApp`
out, same Loom SSE wire schema (`tool_use`, `interrupt`) — different agent
framework underneath.

## Model routing

All providers route through LiteLLM (`google.adk.models.lite_llm.LiteLlm`),
including Bedrock — this keeps one consistent model-routing path instead of
mixing native SDKs. `bedrock` needs no secret (the AgentCore execution
role's IAM credentials authenticate automatically); `gemini`, `openai`,
`anthropic`, and `litellm` (custom proxy) require `api_key_secret_arn`.

## What's implemented in this first pass

- Config loading (`src/config.py`) — identical schema to `strands_agent`
- Secrets Manager resolution (`src/integrations/secrets.py`)
- Model routing via LiteLLM for all providers (`src/agent.py`)
- MCP tools via ADK's native `McpToolset`, `streamable_http` transport,
  `api_key` and `oauth2` auth (`src/integrations/mcp_client.py`)
- A2A remote-agent integration, built directly on `a2a-sdk` (ADK itself
  has no client-side "call a remote A2A agent as a tool" primitive —
  see the note below). Supports OAuth2 auth via the same `_OAuth2Auth`
  handler MCP uses, AgentCore Runtime URL override for calling other
  Loom-hosted A2A agents, and streaming responses (`ClientConfig
  (streaming=True)`, auto-negotiated per agent by the SDK) — accumulated
  across the protocol's `TaskStatusUpdateEvent`/`TaskArtifactUpdateEvent`
  events rather than assumed to arrive as one final event
  (`src/integrations/a2a_client.py`)
- AgentCore Memory load/save around each turn, via ADK's
  `before_agent_callback`/`after_agent_callback` (`src/integrations/memory.py`)
- Human-in-the-loop approval, via ADK's native tool-confirmation mechanism
  (`tool_context.request_confirmation`), translated to/from Loom's existing
  `interrupt`/`interruptResponse` wire schema — including the same
  "trust for this session" extension the Strands agent supports
  (`src/integrations/approval.py`, `src/handler.py`)
- Dynamic, per-invocation MCP server pooling (the `dynamic_mcp_servers`
  payload field) — user-selected connectors resolved fresh per invocation
  via a `BaseToolset` (`DynamicMcpToolset`) that reads them back out of
  ADK session state, pooled by `(server_name, actor_id)` so repeated calls
  from the same actor reuse an existing connection
  (`src/integrations/mcp_client.py`, `src/handler.py`)

## What's explicitly NOT implemented yet

- **The Salesforce Agentforce card-path/URL special-casing** Strands'
  A2A client has — not needed unless an agent requires it.
- **Surfacing partial/incremental A2A text to the caller's own stream** —
  ADK tools return one final value to the orchestrating LLM; streaming
  reduces latency-to-full-response and lets us talk to streaming-only
  agents, but token-by-token output doesn't reach the outer conversation.
- **WebSocket bidirectional MCP elicitation** — no ADK equivalent flow was
  verified for this pass.
- **Code Interpreter** — ADK's `BaseCodeExecutor` model differs enough from
  Strands' `AgentCoreCodeInterpreter` tool to need its own design, not a
  mechanical port.

Each gap above raises a clear `NotImplementedError` (or is silently
inert, e.g. code interpreter config isn't parsed at all) rather than
silently degrading — see the relevant module's docstring for the exact
boundary.

## What's next

Roughly in priority order:

1. **Code Interpreter** — the remaining integration Strands has that ADK
   doesn't yet, and the last thing blocking full feature parity between
   the two frameworks in Loom's agent builder. Needs its own design pass
   against `google.adk.code_executors.BaseCodeExecutor` rather than a
   mechanical port of `AgentCoreCodeInterpreter`.
2. **WebSocket bidirectional MCP elicitation** — no ADK-side event flow
   has been verified yet; needs a design spike before implementation,
   same as Code Interpreter.
3. **Surfacing partial/incremental A2A text to the caller's own stream** —
   lower priority since accumulated (non-token-by-token) A2A responses
   already work end-to-end; would need an ADK extension point for a tool
   to emit intermediate output mid-call, which doesn't obviously exist
   today.
4. **Salesforce Agentforce card-path/URL special-casing** — deferred
   until an actual agent requires it; no known consumer yet.

None of these are in progress. `agents/strands_agent/README.md` is the
reference for what a full port of each would need to match.
