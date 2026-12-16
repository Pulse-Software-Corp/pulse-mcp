"""Validate SDK isolation before starting the V2 MCP."""

from importlib.metadata import PackageNotFoundError, version


def reject_v1_sdk() -> None:
    """Reject V1 SDK metadata: both distributions install the same pulse module."""
    try:
        version("pulse-python-sdk")
    except PackageNotFoundError:
        return
    raise SystemExit(
        "pulse-mcp: pulse-python-sdk conflicts with this V2 MCP's pulse-ai. "
        "Use an isolated environment for the V2 MCP; uvx provides isolation."
    )
