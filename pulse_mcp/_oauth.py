"""Authorization code + PKCE on an IPv4 loopback redirect (RFC 8252)."""

from __future__ import annotations

import base64
import hashlib
import secrets
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib import resources
from string import Template
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

BROWSER_LOGIN_TIMEOUT_SECONDS = 300
_CALLBACK_PATH = "/callback"
_CALLBACK_PAGE = Template(
    resources.files("pulse_mcp").joinpath("login_callback.html").read_text(encoding="utf-8")
)
_CALLBACK_TEXT = {
    "success": ("You're signed in", "Return to your terminal. You can close this tab."),
    "cancelled": ("Sign-in cancelled", "Nothing was connected. You can close this tab."),
    "failed": ("Sign-in failed", "Check your terminal for details."),
}


class LoginError(Exception):
    """A sign-in failure safe to display without credentials or response bodies."""


def _callback_page(params: dict[str, str]) -> bytes:
    if "code" in params:
        outcome = "success"
    elif params.get("error") == "access_denied":
        outcome = "cancelled"
    else:
        outcome = "failed"
    title, message = _CALLBACK_TEXT[outcome]
    return _CALLBACK_PAGE.substitute(outcome=outcome, title=title, message=message).encode()


class _CallbackServer(HTTPServer):
    params: dict[str, str] | None = None
    expected_state = ""


class _CallbackHandler(BaseHTTPRequestHandler):
    server: _CallbackServer
    # A browser preconnect must not hold the single-threaded listener indefinitely.
    timeout = 5

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        params = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path != _CALLBACK_PATH or params.get("state") != self.server.expected_state:
            self.send_error(404)
            return
        self.server.params = params
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(_callback_page(params))

    def log_message(self, *args: Any) -> None:
        pass


@dataclass(frozen=True)
class OAuthClient:
    platform_url: str
    client_id: str
    user_agent: str
    scope: str = "keys:create"

    def _post(self, url: str, data: dict[str, str]) -> httpx.Response:
        try:
            return httpx.post(url, data=data, headers={"user-agent": self.user_agent}, timeout=30.0)
        except httpx.RequestError as exc:
            raise LoginError("Could not reach the Pulse sign-in service.") from exc

    def browser_login(
        self,
        open_browser: Callable[[str], object],
        *,
        timeout: float = BROWSER_LOGIN_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Approve in the browser and exchange its code with a fresh PKCE verifier."""
        base = self.platform_url.rstrip("/")
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        try:
            server = _CallbackServer(("127.0.0.1", 0), _CallbackHandler)
        except OSError as exc:
            raise LoginError("Could not listen on 127.0.0.1 for browser sign-in.") from exc
        with server:
            server.expected_state = secrets.token_urlsafe(32)
            server.timeout = 1
            redirect_uri = f"http://127.0.0.1:{server.server_port}{_CALLBACK_PATH}"
            query = urlencode(
                {
                    "response_type": "code",
                    "client_id": self.client_id,
                    "redirect_uri": redirect_uri,
                    "scope": self.scope,
                    "state": server.expected_state,
                    "code_challenge": challenge.decode().rstrip("="),
                    "code_challenge_method": "S256",
                }
            )
            open_browser(f"{base}/api/v1/oauth/authorize?{query}")
            deadline = time.monotonic() + timeout
            while server.params is None and time.monotonic() < deadline:
                server.handle_request()
            params = server.params

        if params is None:
            raise LoginError("Sign-in timed out waiting for the browser.")
        if params.get("error") == "access_denied":
            raise LoginError("Sign-in request was denied in the browser.")
        if not params.get("code"):
            raise LoginError("Sign-in failed: no authorization code returned.")
        resp = self._post(
            f"{base}/api/v1/oauth/token",
            {
                "grant_type": "authorization_code",
                "code": params["code"],
                "code_verifier": verifier,
                "client_id": self.client_id,
                "redirect_uri": redirect_uri,
            },
        )
        if not resp.is_success:
            raise LoginError(f"Token request failed (HTTP {resp.status_code}).")
        try:
            tokens = resp.json()
        except ValueError as exc:
            raise LoginError("Pulse returned an invalid token response.") from exc
        if not isinstance(tokens, dict) or not isinstance(tokens.get("access_token"), str):
            raise LoginError("Pulse returned no access token.")
        if not tokens["access_token"].strip():
            raise LoginError("Pulse returned an empty access token.")
        return tokens

    def mint_api_key(self, access_token: str) -> str:
        """Create this machine's own API key; the create response is the one place it appears."""
        try:
            resp = httpx.post(
                f"{self.platform_url.rstrip('/')}/api/v1/keys",
                json={"key_name": f"pulse-mcp {socket.gethostname()}"[:100]},
                headers={"user-agent": self.user_agent, "authorization": f"Bearer {access_token}"},
                timeout=30.0,
            )
        except httpx.RequestError as exc:
            raise LoginError("Could not create a Pulse API key.") from exc
        if not resp.is_success:
            raise LoginError(f"Could not create a Pulse API key (HTTP {resp.status_code}).")
        try:
            key = resp.json()
        except ValueError as exc:
            raise LoginError("Pulse returned an invalid API-key response.") from exc
        value = key.get("api_key") if isinstance(key, dict) else None
        if not isinstance(value, str) or not value.strip():
            raise LoginError("Pulse returned an invalid API-key response.")
        return value.strip()
