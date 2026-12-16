"""Streamable HTTP entrypoint::

    python -m pulse_mcp

Runs the Streamable HTTP gateway with uvicorn on ``HOST`` and ``PORT``. To pass other uvicorn
options, run uvicorn directly against ``pulse_mcp.server:app``.
"""

from __future__ import annotations

import uvicorn

from pulse_mcp.config import get_settings


def main() -> None:
    settings = get_settings()
    uvicorn.run(
        "pulse_mcp.server:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
