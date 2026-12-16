"""Pulse MCP — local stdio entrypoint.

Runs the same gateway tools over stdio for local MCP clients (Codex Desktop,
Claude Desktop, Cursor, custom agents)::

    pulse-mcp --login        # browser sign-in, then exit
    uvx pulse-mcp            # installed console script
    python -m pulse_mcp.cli  # the same, as a module

The caller's Pulse API key comes from the ``PULSE_API_KEY`` environment variable
or saved MCP credentials (see ``pulse_mcp.credentials``; env wins). stdout
carries the MCP protocol exclusively; all logging goes to stderr.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

from pulse_mcp import __version__
from pulse_mcp._oauth import LoginError
from pulse_mcp.config import get_settings
from pulse_mcp.credentials import resolve_api_key
from pulse_mcp.instance import create_mcp
from pulse_mcp.login import login
from pulse_mcp.sdk_compat import reject_v1_sdk

_MISSING_KEY_HELP = """\
pulse-mcp: no Pulse API key found.

Run pulse-mcp --login to sign in through your browser.

Set the PULSE_API_KEY environment variable. In an MCP client config:

    "mcpServers": {
      "pulse": {
        "command": "uvx",
        "args": ["pulse-mcp@latest"],
        "env": { "PULSE_API_KEY": "<your-pulse-api-key>" }
      }
    }

Or create ~/.pulse/mcp.toml containing:

    api_key = "<your-pulse-api-key>"

Get a key from the Pulse dashboard: https://runpulse.com
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Pulse MCP local stdio server")
    parser.add_argument("--version", "-V", action="version", version=f"pulse-mcp {__version__}")
    parser.add_argument(
        "--login", action="store_true", help="Sign in through your browser and exit."
    )
    args = parser.parse_args()
    if args.login:
        try:
            login()
        except (LoginError, OSError, ValueError) as exc:
            raise SystemExit(f"pulse-mcp: {exc}") from None
        except KeyboardInterrupt:
            sys.stderr.write("pulse-mcp: Sign-in cancelled.\n")
            raise SystemExit(130) from None
        return

    # Check before credential errors; create_mcp also covers hosted startup.
    reject_v1_sdk()

    # Fail fast on a missing key: Claude Desktop surfaces the process exit (and
    # stderr) in its logs, which beats a per-call error the model has to relay.
    api_key = resolve_api_key()
    if not api_key:
        sys.stderr.write(_MISSING_KEY_HELP)
        raise SystemExit(1)
    # Inject the resolved key so the per-call resolver (pulse_mcp.auth's env
    # fallback) sees it whether it came from the env or the config file.
    os.environ["PULSE_API_KEY"] = api_key

    settings = get_settings()
    # basicConfig writes to stderr by default — stdout belongs to the protocol.
    logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO))

    create_mcp(local_mode=True).run(transport="stdio")


if __name__ == "__main__":
    main()
