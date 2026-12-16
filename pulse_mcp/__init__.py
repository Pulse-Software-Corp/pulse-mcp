"""Pulse MCP gateway.

A thin, stateless Model Context Protocol (MCP) server that exposes Pulse's
document-extraction capabilities as MCP tools for agentic workflows.

Each tool uses the V2 SDK with the caller's credential. Auth, credits,
rate limits, and processing stay in the engine.

The tool implementations in ``pulse_mcp.tools`` are transport-agnostic: the same
tools are served over Streamable HTTP (hosted, ``pulse_mcp.server``) and stdio
(local, ``pulse_mcp.cli``); only the entrypoint and credential source differ.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("pulse-mcp")
except PackageNotFoundError:
    # Run from source without being installed: there is no distribution version.
    __version__ = "0.0.0.dev0"
