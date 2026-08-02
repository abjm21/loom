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

**GCP-hosted (Gemini Enterprise):** confirmed real and GA — "Agent Identity"
auto-provisions a SPIFFE-formatted identity (`spiffe://TRUST_DOMAIN/resources/
SERVICE/RESOURCE_PATH`) with an auto-rotated X.509 certificate, no long-lived
keys. **Not accessed as a raw, portable SPIFFE Workload API socket, though —
this was assumed and is now confirmed wrong.** It's mediated by a documented
"Agent Identity auth manager" in the Agent Platform SDK: Google Cloud API
access is automatic (access tokens bound to the agent's cert), but access to
external/non-Google services goes through a config-driven "auth provider"
registration system (API keys, OAuth client credentials, or 3-legged OAuth
for delegated end-user tokens) — the same shape already used for Slack/
Jira/GitHub-style integrations. No SDK reference, sample, or doc found shows
a method for extracting the raw SVID for use with an arbitrary relying
party. The practical implication: reaching Kong from a GCP-hosted agent
likely means **registering Kong as a configured auth provider in Gemini
Enterprise's own identity settings**, not a symmetric "read the SVID from a
socket" code path — and whether that registered-provider flow actually
produces a SPIFFE-shaped credential or just an ordinary OAuth token is
unconfirmed (see "Still open," below).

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

**The two paths are not symmetric, which revises an earlier claim in this
doc.** `spiffe_helper.py` was originally planned as one shared module
branching on "does a local socket exist" — that assumed a portable Workload
API on both clouds. AWS genuinely has a code-driven path (sign STS request,
exchange, cache). GCP's confirmed mechanism is platform-configuration-driven
(register an auth provider, let the SDK's auth manager handle acquisition)
rather than a generic socket read. `spiffe_helper.py` likely still makes
sense as the AWS-side implementation; the GCP side is more likely to be "use
the Agent Platform SDK's auth-manager-issued credential for the registered
Kong provider" than a portable SPIFFE client call — this needs to be
reflected in "Code changes implied" once the auth-provider mechanics are
confirmed.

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
  thing that ever needs to trust both. **Confirmed single-party only** —
  see below; it does not do the subject+actor combination on its own.
- **Credential injection to the real downstream**: not an MCP/A2A-specific
  feature, but mature base Kong functionality (Upstream OAuth plugin,
  Request-Transformer) — Kong holds and presents its own credential to the
  real MCP server or A2A peer regardless of what the caller presented. This
  is what makes centralizing every downstream credential at the Gateway
  actually implementable.

### Confirmed since initial draft

**Kong's Token Exchange is single-party only — it does not do the
subject+actor combination, and this design needs a custom step because of
it.** Verified by directly fetching the OpenID Connect plugin's
configuration reference three independent ways (the general reference page,
its `#token_exchange` anchor specifically, and a community forum thread) —
all three agree the documented `config.token_exchange` schema contains only
`cache.enabled`/`cache.ttl`, `request.audience`/`empty_audience`/`scopes`/
`empty_scopes`, and `subject_token_issuers`. **No `actor_token` or
`actor_token_type` field exists anywhere in the schema.** (An earlier search
result had claimed specific `actor_token_source`/`actor_token_header`
fields; a targeted follow-up search couldn't corroborate that at all against
three independent direct fetches, so it's being treated as a spurious
result, not a real finding.)

Consequence for the design: Kong's exchange re-scopes/re-audiences/routes by
trusted issuer, but does not combine a user JWT with the agent's JWT-SVID
into one delegated token on its own. **The identity-exchange endpoint (or
another small custom component) needs to perform that combination first** —
e.g. minting a token carrying the user's identity as `sub` and the agent's
SPIFFE ID as an `act` claim (RFC 8693's own convention for actor
delegation) — before handing the result to Kong for validation and routing.

**Also confirmed: Token Exchange is a Kong Enterprise-tier feature**
(`tier: enterprise` on both the reference and changelog pages, introduced in
3.14.0.0), not available in the OSS/community edition. Two consequences:
this needs to be budgeted as a licensing cost, not just an infra decision;
and a hands-on test of the exchange behavior (rather than reasoning from
docs) requires an Enterprise trial, not just `docker run kong` — attempting
to verify via the plugin's source code isn't possible either, since
Enterprise plugin code isn't published in Kong's public GitHub repo.

**A hands-on Enterprise trial is confirmed feasible and low-friction.** Kong
Konnect offers a self-service 30-day trial at `cloud.konghq.com` — no credit
card, no sales call to start. Signing up automatically provisions a Kong
Gateway Enterprise license to the organization, and Enterprise plugins
(including the OpenID Connect plugin that hosts Token Exchange) are
license-gated at the org/Gateway level rather than sold à la carte per
plugin, which is a strong structural signal Token Exchange would be usable
under the trial — though no page states that explicitly, so it isn't
ironclad until someone actually checks the config accepts it. Creating the
Konnect account itself is an action for whoever owns this decision, not
something done as part of this design research. Once an org exists, the
concrete test is straightforward and mirrors the Docker-based log-capture
test run earlier in this design process: stand up a Kong data plane,
configure `token_exchange` on the OpenID Connect plugin, and send a request
with both `subject_token` and a fabricated `actor_token` to see whether
Kong's admin API accepts or rejects the field — which would settle the
open question below definitively.

### Still open — verify before implementation

1. Whether SPIFFE is a first-class input, or works only incidentally because
   a JWT-SVID is structurally an ordinary JWT satisfying "trusted issuer,
   valid signature." Likely fine either way, but not confirmed.
2. **(Refined, not resolved)** Whether registering Kong as an "auth
   provider" in Gemini Enterprise's Agent Identity settings actually yields
   a SPIFFE-shaped credential (something bound to the agent's
   `spiffe://...` identity, verifiable the same way as the AWS-side
   JWT-SVID) or just an ordinary OAuth access/API-key token indistinguishable
   from any other third-party integration. This determines whether Kong can
   validate GCP-hosted agents via the same `subject_token_issuers` trust
   mechanism as AWS-hosted ones, or needs separate handling. No SDK
   reference, sample, or doc found answers this — needs either deeper SDK
   source inspection or a hands-on trial.
3. Packaging `spiffe_helper.py` as genuinely shared across Strands' and
   ADK's independently-managed `uv` venvs (this repo's convention is one
   venv per agent — see root `CLAUDE.md`) — and now, given the finding
   above, whether a shared module even makes sense given the AWS and GCP
   paths are structurally different rather than symmetric.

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
