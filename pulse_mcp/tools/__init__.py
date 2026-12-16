"""MCP tool registration.

``register_all(mcp)`` wires every gateway tool onto the FastMCP instance. Each
``tools/<name>.py`` exposes a ``register(mcp)`` that defines its tools — keeping tool
logic transport-agnostic and out of the entrypoints (the same tools are served over
Streamable HTTP hosted and stdio locally).
"""

from __future__ import annotations

from pulse_mcp.tools import batch, charts, evals, extract, jobs, parse, split, tables

# Order here is the order tools are registered (and roughly how they appear to
# clients). parse registers first, outside this list — it's the one module
# whose registration branches on local_mode.
_MODULES = (jobs, extract, split, tables, charts, batch, evals)


def register_all(mcp, local_mode: bool = False) -> None:
    """Register all gateway tools on the given FastMCP instance.

    ``local_mode`` enables local-only affordances (parse's ``file_path``) at
    registration time — the hosted tool schema is unchanged by construction.
    """
    parse.register(mcp, local_mode=local_mode)
    for module in _MODULES:
        module.register(mcp)
