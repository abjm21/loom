# SPIFFE Identity for Loom Agents — Design Summary

**Status:** Design proposal — not yet implemented. Nothing in this document has
landed in code. Superseded an earlier draft (`AGY_implementation_plan.md`)
whose AWS hosting assumption did not hold against Bedrock AgentCore Runtime's
actual container contract; this document reflects the revised design after
that review.

## Goal

One consistent workload identity for Loom agents, regardless of whether
they're hosted on AWS Bedrock AgentCore Runtime or the Gemini Enterprise
Agent Platform runtime — so an agent's identity, and how it authenticates to
model providers, MCP servers, and A2A peers, doesn't depend on which cloud
happens to be running it.

## Architecture: gateway-mediated, not peer-to-peer

All outbound agent traffic — model calls, MCP tool calls, and A2A calls —
routes through a single AI Gateway (**Kong AI Gateway**, see below) rather
than agents holding a general-purpose local SPIFFE identity usable by any
peer. This is a deliberate simplification: an agent only ever needs to prove
its identity to one fixed, known relying party (the Gateway), not to an
unpredictable set of MCP servers and A2A peers directly. That constraint is
what eliminates the more complex pieces an earlier version of this design
required (see "What this design does not need," below).

## How an agent gets a JWT-SVID

**GCP-hosted (Gemini Enterprise):** native — the platform hands the agent a
JWT-SVID directly. No custom code needed on this side.

**AWS-hosted (AgentCore):** AgentCore Runtime is a single opaque container
per session with no sidecar, DaemonSet, or host-volume-mount support, so no
local SPIFFE Workload API socket is available. Instead:

1. The agent signs a `GetCallerIdentity` STS request using the IAM execution
   role AgentCore already injects — no new secret to provision.
2. It sends the signed request headers to a Loom-hosted identity-exchange
   endpoint.
3. That endpoint calls STS to verify the caller, matches the returned ARN
   against the registered agent — **matching only the role portion, not the
   full assumed-role-session ARN**, since `GetCallerIdentity` returns a
   per-session suffix that won't match a stored value — then requests a
   JWT-SVID from the SPIRE Server on the agent's behalf and returns it.
4. **Caching is mandatory, not optional.** Every new AgentCore session runs
   in a fresh microVM, so this exchange recurs at least once per session's
   cold start regardless of caching; without caching for the SVID's full
   lifetime it would repeat on every call within a session too.

A shared `spiffe_helper.py` module implements both paths: check for a local
Workload API socket (GCP), else do the IAM/STS exchange (AWS). Same helper
shape on both clouds.

## Why Kong AI Gateway

Chosen over LiteLLM Proxy (a completions/embeddings gateway with no concept
of MCP or A2A traffic) and Solo's agentgateway (a strong candidate, but its
Gemini Enterprise/GCP applicability and standalone-vs-mesh deployment model
are unconfirmed). Kong's fit is the most explicitly documented of the three:

- **MCP proxying**: a dedicated, named feature (Enterprise MCP Gateway / MCP
  Traffic Gateway) — authentication, rate limiting, and observability on MCP
  tool traffic specifically, not just LLM completions.
- **A2A proxying**: a dedicated, named feature (AI A2A Proxy plugin / Kong
  Agent Gateway) — auto-detects A2A JSON-RPC traffic, rewrites agent card
  URLs, and deliberately separates A2A routing from authentication, so any
  standard Kong auth plugin layers on top.
- **RFC 8693 Token Exchange**: a real, versioned feature in the OpenID
  Connect plugin (Kong 3.14+), with a configurable allow-list of trusted
  `subject_token_issuers`. This directly satisfies the "trust two
  independent issuers, no bilateral SPIRE↔GCP federation" requirement —
  SPIRE's AWS-side trust domain and Gemini Enterprise's native trust domain
  are each configured as a separate trusted issuer, and Kong is the only
  thing that ever needs to trust both.
- **Credential injection to the real downstream**: not an MCP/A2A-specific
  feature, but mature base Kong functionality (Upstream OAuth plugin,
  Request-Transformer) — Kong holds and presents its own credential to the
  real MCP server or A2A peer regardless of what the caller presented. This
  is what makes centralizing every downstream credential at the Gateway
  actually implementable.

### Not yet confirmed — verify before implementation

1. Whether Kong's Token Exchange performs the actual two-actor OBO
   combination (user JWT + agent JWT-SVID → one delegated token, per RFC
   8693 §3's `subject_token`/`actor_token` shape) or only a simpler
   single-token swap. If the latter, a small custom step to combine the two
   tokens before Kong's exchange takes over would still be needed.
2. Whether SPIFFE is a first-class input, or works only incidentally because
   a JWT-SVID is structurally an ordinary JWT satisfying "trusted issuer,
   valid signature." Likely fine either way, but not confirmed.
3. Whether Gemini Enterprise's native SVID issuance is reachable as a
   standard Workload API at a known socket path.
4. Packaging `spiffe_helper.py` as genuinely shared across Strands' and
   ADK's independently-managed `uv` venvs (this repo's convention is one
   venv per agent — see root `CLAUDE.md`).

## What this design does not need

Compared to a from-scratch, fully general SPIFFE rollout, gateway-mediation
eliminates:

- **In-container spire-agent + per-boot join-token broker** — no agent needs
  a general-purpose local identity; it only needs a bearer token scoped to
  one relying party (the Gateway).
- **mTLS / X.509-SVID mode** — only mattered for direct peer-to-peer calls;
  A2A now routes through the Gateway too, so agents never talk to each other
  directly.
- **IAM Roles Anywhere** — existed to give agents scoped AWS credentials for
  direct AWS-resource calls; if Bedrock model calls also route through the
  Gateway, the agent needs nothing beyond the bare IAM identity used once
  for the STS proof. (Native AgentCore SDK calls — Memory, the agent's own
  Secrets Manager config — are unaffected; they never went through SPIFFE.)
- **Bilateral SPIFFE trust-domain federation** — only needed when two
  workloads must validate each other's SVIDs directly. Here the Gateway is
  the only verifier, and just trusts two issuers independently.

## Code changes implied

- **Backend**: `platform` column on `Agent` (`aws` / `gcp`), `gcp_project_id`
  / `gcp_location` columns, a new `gemini_platform.py` service (GCP runtime
  CRUD + stream-response normalization to Loom's SSE schema), a new identity
  -exchange endpoint (STS verification → SPIRE JWT-SVID), `deployment.py` /
  `agents.py` / `invocations.py` branching on `platform`.
- **Agent runtime**: new shared `spiffe_helper.py`; `_build_model` in both
  `agents/strands_agent/src/agent.py` and `agents/google_adk_agent/src/agent.py`
  routes through Kong instead of calling providers directly; `_OAuth2Auth` /
  `_header_provider_for` in `mcp_client.py` and the equivalent in
  `a2a_client.py` collapse to one shape — fetch a JWT-SVID, attach as
  `Authorization: Bearer`, call Kong's proxied route for the target (not the
  MCP server's or A2A peer's real endpoint directly). Per-target credentials
  move from agent-side `AuthConfig`/Secrets Manager references to Kong's own
  route configuration.
- **Frontend**: platform selector on `AgentRegistrationForm.tsx` (AWS
  Bedrock AgentCore vs. Google Cloud Gemini Enterprise, with conditional
  platform-specific fields), platform badges on `AgentCard.tsx`.

## Tradeoffs accepted

- **Credential centralization**: every MCP/A2A downstream credential now
  lives in Kong's configuration instead of per-agent Secrets Manager
  references — operationally simpler to rotate, but makes Kong a
  meaningfully higher-blast-radius component.
- **Latency**: every tool call and A2A call gains an extra hop through the
  Gateway. Not evaluated against real workloads yet.
