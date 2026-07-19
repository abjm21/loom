"""A2A remote-agent integration for Google ADK agents.

**Not implemented in this pass.** Verified against ``google-adk==2.5.0``:
the ``google.adk.a2a`` package in this version provides the *server* side
only (``google.adk.a2a.executor`` — exposing an ADK agent as an A2A
endpoint), not a client-side "wrap a remote A2A agent as a local tool"
primitive equivalent to Strands' ``A2AAgent``
(``agents/strands_agent/src/integrations/a2a_client.py``).

A remote-A2A-as-tool wrapper is buildable directly on the A2A protocol
(the same one Strands' client speaks under the hood) without waiting on a
future ADK release, but that's real protocol-client work, not a mechanical
port — deliberately scoped out here rather than guessed at.

This module keeps the same function signature as the Strands version so
``agent.py`` can wire it in once implemented, without further interface
changes.
"""

import logging

from src.config import A2AAgentConfig

logger = logging.getLogger(__name__)


def create_a2a_clients(agents: list[A2AAgentConfig]) -> list:
    """Build tool wrappers for enabled remote A2A agents.

    Raises NotImplementedError if any agent is enabled — see module
    docstring. Returns an empty list if none are enabled, so agents that
    don't use A2A integration are unaffected by this gap.
    """
    enabled = [a for a in agents if a.enabled]
    if not enabled:
        return []
    names = ", ".join(a.name for a in enabled)
    raise NotImplementedError(
        f"A2A agent integration ({names}) is not yet implemented for the "
        "google_adk_agent framework — see module docstring in "
        "src/integrations/a2a_client.py."
    )
