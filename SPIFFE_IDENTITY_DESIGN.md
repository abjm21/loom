# Agent Identity for Loom Agents — Design Summary

**Status:** Design proposal — not yet implemented. Nothing in this document
has landed in code. This is the third major revision:

1. An initial draft (`AGY_implementation_plan.md`) assumed SPIRE agents could
   run as sidecars/DaemonSets on AWS — wrong, since Bedrock AgentCore Runtime
   is a single opaque container per session with no sidecar support.
2. A SPIFFE/SPIRE-based redesign followed, later simplified to
   gateway-mediation (all traffic through a Kong AI Gateway, eliminating the
   in-container SPIRE agent, mTLS mode, IAM Roles Anywhere, and bilateral
   trust-domain federation).
3. **This revision drops SPIFFE/SPIRE entirely**, replacing it with a
   simpler custom-issued-token approach that keeps the same security
   properties Kong actually needs. See "Why we dropped SPIFFE/SPIRE," below,
   for the reasoning — kept in this document deliberately, since the
   decision reverses a substantial amount of prior design work and the
   reasoning is worth preserving alongside the outcome.

## Goal

One consistent workload identity for Loom agents, regardless of whether
they're hosted on AWS Bedrock AgentCore Runtime or the Gemini Enterprise
Agent Platform runtime — so an agent's identity, and how it authenticates to
model providers, MCP servers, and A2A peers, doesn't depend on which cloud
happens to be running it.

## Architecture: gateway-mediated, not peer-to-peer

All outbound agent traffic — model calls, MCP tool calls, and A2A calls —
routes through a single AI Gateway (**Kong AI Gateway**, see below) rather
than agents holding a general-purpose identity usable by any peer directly.
An agent only ever needs to prove its identity to one fixed, known relying
party: the Gateway. This constraint is what makes the simpler identity
approach below sufficient — see the rationale section for why.

## How an agent authenticates to Kong

**AWS-hosted (AgentCore):** AgentCore Runtime has no local identity API
available in-container (single opaque container per session, no sidecar/
DaemonSet/host-volume-mount support). Instead:

1. The agent signs a `GetCallerIdentity` STS request using the IAM execution
   role AgentCore already injects — no new secret to provision.
2. It sends the signed request headers to a Loom-hosted identity-exchange
   endpoint.
3. That endpoint calls STS to verify the caller, matches the returned ARN
   against the registered agent — **matching only the role portion, not the
   full assumed-role-session ARN**, since `GetCallerIdentity` returns a
   per-session suffix that won't match a stored value — then **mints its own
   short-lived JWT** (`sub` = a stable agent identifier, `iss` = the
   identity-exchange endpoint, signed by a key Kong is configured to trust)
   and returns it. No SPIRE Server, no SPIFFE ID format — an ordinary JWT
   from a trusted issuer, which is all Kong's Token Exchange actually needs.
4. **Caching is mandatory, not optional.** Every new AgentCore session runs
   in a fresh microVM, so this exchange recurs at least once per session's
   cold start regardless of caching; without caching for the token's full
   lifetime it would repeat on every call within a session too.

**GCP-hosted (Gemini Enterprise):** agents get a platform-native "Agent
Identity" (confirmed real, GA, SPIFFE-formatted internally), accessed
through a documented "Agent Identity auth manager" — not a directly
readable local identity API. Reaching Kong means registering Kong as a
configured "auth provider" in Gemini Enterprise's identity settings and
letting the SDK's auth manager acquire a credential for it, the same
pattern already used for Slack/Jira/GitHub-style integrations. **The exact
credential shape this yields is unconfirmed** — see "Still open," below —
but critically, it no longer needs to be SPIFFE-shaped specifically. Kong
only needs it to be a JWT from a trusted issuer, which an OAuth-provider
flow satisfies as readily as a SPIFFE one would.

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
  `subject_token_issuers`. Both the AWS-side identity-exchange endpoint and
  whatever issues the GCP-side auth-provider credential are configured here
  as separately trusted issuers — Kong is the only thing that ever needs to
  trust both, and neither needs to be a SPIFFE trust domain. **Confirmed
  single-party only** — see below; it does not do the subject+actor
  combination on its own.
- **Credential injection to the real downstream**: not an MCP/A2A-specific
  feature, but mature base Kong functionality (Upstream OAuth plugin,
  Request-Transformer) — Kong holds and presents its own credential to the
  real MCP server or A2A peer regardless of what the caller presented. This
  is what makes centralizing every downstream credential at the Gateway
  actually implementable.

### Confirmed findings on Kong

**Token Exchange is single-party only — it does not do the subject+actor
combination, and this design needs a custom step because of it.** Verified
by directly fetching the OpenID Connect plugin's configuration reference
three independent ways (the general reference page, its `#token_exchange`
anchor specifically, and a community forum thread) — all three agree the
documented `config.token_exchange` schema contains only `cache.enabled`/
`cache.ttl`, `request.audience`/`empty_audience`/`scopes`/`empty_scopes`,
and `subject_token_issuers`. **No `actor_token` or `actor_token_type` field
exists anywhere in the schema.** (An earlier search result had claimed
specific `actor_token_source`/`actor_token_header` fields; a targeted
follow-up search couldn't corroborate that at all against three independent
direct fetches, so it's being treated as a spurious result, not a real
finding.)

Consequence: Kong's exchange re-scopes/re-audiences/routes by trusted
issuer, but does not combine a user JWT with the agent's own token into one
delegated token on its own. **The identity-exchange endpoint (or another
small custom component) needs to perform that combination first** — e.g.
minting a token carrying the user's identity as `sub` and the agent's
identifier as an `act` claim (RFC 8693's own convention for actor
delegation) — before handing the result to Kong for validation and routing.
This need is unchanged by dropping SPIFFE; it was never actually about the
SVID format, it's about Kong's exchange being single-party regardless of
what the two input tokens look like.

**Token Exchange is a Kong Enterprise-tier feature** (`tier: enterprise` on
both the reference and changelog pages, introduced in 3.14.0.0), not
available in the OSS/community edition — a real licensing cost to budget,
not just an infra decision.

**A hands-on Enterprise trial is confirmed feasible and low-friction.** Kong
Konnect offers a self-service 30-day trial at `cloud.konghq.com` — no credit
card, no sales call to start. Signing up automatically provisions a Kong
Gateway Enterprise license to the organization, and Enterprise plugins
(including the OpenID Connect plugin that hosts Token Exchange) are
license-gated at the org/Gateway level rather than sold à la carte per
plugin — a strong structural signal Token Exchange would be usable under the
trial, though not explicitly stated anywhere, so not ironclad until someone
checks the config actually accepts it. Creating the Konnect account itself
is an action for whoever owns this decision, not something done as part of
this design research. The concrete test: stand up a Kong data plane,
configure `token_exchange` on the OpenID Connect plugin, and send a request
with both `subject_token` and a fabricated `actor_token` to see whether
Kong's admin API accepts or rejects the field.

## Why we dropped SPIFFE/SPIRE

This reverses a substantial amount of earlier design work (an in-container
SPIRE agent, a join-token bootstrap broker, an mTLS mode, IAM Roles
Anywhere, bilateral trust-domain federation), so the reasoning is recorded
here rather than left implicit.

**The one thing SPIFFE actually offers — a portable cryptographic identity
usable directly by any peer via mTLS, with no central broker — stopped being
relevant once the design collapsed to gateway-mediation.** Once every
outbound call routes through Kong, no agent ever needs to prove itself to
more than one fixed relying party. A general-purpose identity solving
"authenticate to anyone" is solving a problem this design no longer has.

**On AWS, SPIRE was re-encoding an identity AWS had already strongly
attested, for no functional gain.** The security-critical event — verifying
"this really is Agent X's execution role" — happens at the STS
`GetCallerIdentity` call, backed by AgentCore's own microVM-scoped,
non-exportable IAM credentials. Everything SPIRE did after that point was
repackaging an already-strong assertion into a differently-shaped token
(a SPIFFE-formatted JWT-SVID instead of an ordinary JWT), purely so Kong
could validate it via a generic "trusted issuer" mechanism it already
supports for ordinary JWTs anyway. That repackaging cost real, ongoing
operational weight: hosting and patching a SPIRE Server, managing its CA
and rotation (including the ACM trust-anchor sync gap identified in an
earlier revision of this design), and maintaining the trust-domain concept
— all to produce a token Kong would have accepted in a simpler shape.

**On GCP, it turned out not to be a real choice in the first place.**
Gemini Enterprise's Agent Identity is not exposed to application code as a
raw, portable credential — it's mediated by a platform-specific auth-manager/
auth-provider system whose output format for a registered third-party
provider is unconfirmed. Designing around "the agent presents its
JWT-SVID" was designing around access the platform may never have actually
granted.

**What's preserved by dropping it:** short-lived, non-static credentials on
both sides; strong attestation rooted in each platform's own strongest
native identity signal (AWS IAM/STS, Google's Agent Identity); Kong
validating against explicitly configured trusted issuers exactly as before.
**What's given up:** the standardized `spiffe://...` identity format and any
future interoperability with other SPIFFE-aware systems or a broader
zero-trust mesh. That's a real trade, but currently theoretical rather than
a stated requirement — if a genuine cross-system SPIFFE interop need
surfaces later (a company-wide identity strategy this needs to plug into,
or a future move away from single-gateway mediation back toward direct
peer-to-peer calls), this decision should be revisited, not treated as
permanent.

## What this design does not need

- **In-container SPIRE agent, join-token bootstrap broker, SPIRE Server
  hosting** — replaced by the identity-exchange endpoint minting its own
  tokens directly off STS verification.
- **mTLS / X.509 identity mode** — only mattered for direct peer-to-peer
  calls; everything routes through Kong now.
- **IAM Roles Anywhere** — existed to give agents scoped AWS credentials for
  direct AWS-resource calls; if Bedrock model calls also route through the
  Gateway, the agent needs nothing beyond the bare IAM identity used once
  for the STS proof. (Native AgentCore SDK calls — Memory, the agent's own
  Secrets Manager config — are unaffected; they never went through this
  identity path.)
- **Bilateral SPIFFE trust-domain federation** — Kong just trusts two
  configured issuers independently; no bundle exchange between clouds.
- **SPIFFE ID format / trust domains generally** — not needed once neither
  side is required to produce a SPIFFE-shaped credential specifically.

## Code changes implied

- **Backend**: `platform` column on `Agent` (`aws` / `gcp`), `gcp_project_id`
  / `gcp_location` columns, a new `gemini_platform.py` service (GCP runtime
  CRUD + stream-response normalization to Loom's SSE schema), a new identity
  -exchange endpoint (STS verification → self-issued JWT, signed with a key
  Kong trusts), `deployment.py` / `agents.py` / `invocations.py` branching
  on `platform`.
- **Agent runtime**: a shared identity-helper module implementing both
  paths (AWS: sign STS request, call the identity-exchange endpoint, cache
  the result; GCP: use the Agent Platform SDK's auth manager for the
  registered Kong provider) — the two paths are structurally different, not
  symmetric, so this is two implementations behind one interface rather than
  one shared code path. `_build_model` in both
  `agents/strands_agent/src/agent.py` and `agents/google_adk_agent/src/agent.py`
  routes through Kong instead of calling providers directly; `_OAuth2Auth` /
  `_header_provider_for` in `mcp_client.py` and the equivalent in
  `a2a_client.py` collapse to one shape — fetch a token, attach as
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
- **Standardization given up**: no `spiffe://...` identity format, no
  interop headroom with other SPIFFE-aware systems. See "Why we dropped
  SPIFFE/SPIRE" for the reasoning.

## Still open — verify before implementation

1. What credential format Gemini Enterprise's auth-provider flow actually
   returns when Kong is registered as a provider — a JWT usable directly as
   a `subject_token_issuers` entry, or something needing translation first.
   No SDK reference, sample, or doc found answers this; needs deeper SDK
   inspection or a hands-on trial.
2. Whether Kong's Token Exchange performs the subject+actor combination
   through some undocumented mechanism, or a custom component genuinely
   needs to build the combined token before Kong ever sees it (current
   read of the evidence: the latter).
3. Packaging the AWS-side identity-issuance client as genuinely shared
   across Strands' and ADK's independently-managed `uv` venvs (this repo's
   convention is one venv per agent — see root `CLAUDE.md`).
