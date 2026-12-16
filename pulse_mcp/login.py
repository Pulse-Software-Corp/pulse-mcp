"""Interactive browser sign-in for the local MCP command."""

from __future__ import annotations

import os
import sys
import webbrowser

import httpx

from pulse_mcp import __version__
from pulse_mcp._oauth import LoginError, OAuthClient
from pulse_mcp.credentials import save_api_key

DEFAULT_PLATFORM_URL = "https://platform.runpulse.com"


def login() -> None:
    """Save a new API key after browser approval; never start the MCP server."""
    try:
        platform_url = httpx.URL(os.environ.get("PULSE_PLATFORM_URL") or DEFAULT_PLATFORM_URL)
    except httpx.InvalidURL as exc:
        raise LoginError("Invalid PULSE_PLATFORM_URL.") from exc
    if platform_url.scheme not in {"http", "https"} or not platform_url.host:
        raise LoginError("PULSE_PLATFORM_URL must include http:// or https:// and a host.")
    if platform_url.username or platform_url.password:
        raise LoginError("PULSE_PLATFORM_URL must not contain credentials.")
    if platform_url.scheme == "http" and platform_url.host not in {
        "127.0.0.1",
        "localhost",
        "::1",
    }:
        raise LoginError("PULSE_PLATFORM_URL must use https:// except for loopback hosts.")
    client = OAuthClient(
        platform_url=str(platform_url),
        client_id="pulse-mcp",
        user_agent=f"pulse-mcp/{__version__}",
    )

    def open_browser(url: str) -> None:
        print("Opening your browser. If it does not open, visit:", file=sys.stderr)
        print(url, file=sys.stderr)
        try:
            webbrowser.open(url)
        except webbrowser.Error:
            # The printed URL still works in a browser on this machine.
            pass

    tokens = client.browser_login(open_browser)
    save_api_key(client.mint_api_key(tokens["access_token"]))
    print("Signed in. Credentials saved to ~/.pulse/mcp.toml.", file=sys.stderr)
    if (os.environ.get("PULSE_API_KEY") or "").strip():
        print("PULSE_API_KEY is set and will override the saved login.", file=sys.stderr)
