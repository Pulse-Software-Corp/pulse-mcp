"""ASGI middleware for the gateway.

``CredentialCheckMiddleware`` refuses every request to the MCP endpoint whose credential is
absent or one the engine does not accept, so no MCP method (``initialize`` and the listings
included) is served to it. ``ApiKeyCaptureMiddleware`` pulls the caller's API key from each HTTP request's
headers and stashes it in the per-request ContextVar (:mod:`pulse_mcp.auth`) so
tools can read it via ``get_caller_api_key()``. This is the hosted (Streamable HTTP)
auth path; the local stdio path uses the ``PULSE_API_KEY`` env fallback instead.

Implemented as raw ASGI (not ``BaseHTTPMiddleware``) so it runs cheaply on every
request and sees the request headers without buffering the body.
"""

from __future__ import annotations

from typing import cast

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from pulse_mcp.auth import (
    extract_key_from_headers,
    jwt_audience,
    jwt_is_expired,
    jwt_scope,
    looks_like_jwt,
    reset_caller_api_key,
    set_caller_api_key,
)
from pulse_mcp.credential_check import CredentialVerifier, Verdict


def oauth_challenge(resource_metadata_url: str, scope_value: str = "extract") -> str:
    """The ``WWW-Authenticate`` value that points an OAuth client at the resource metadata."""
    return f'Bearer resource_metadata="{resource_metadata_url}", scope="{scope_value}"'


def _jsonrpc_error(
    status_code: int, code: int, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    body = {"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}}
    return JSONResponse(body, status_code=status_code, headers=headers)


def unauthorized(challenge: str | None) -> JSONResponse:
    """The one 401 the MCP endpoint answers, whichever check refused the credential."""
    return _jsonrpc_error(401, -32001, "Unauthorized", {"WWW-Authenticate": challenge or "Bearer"})


class OAuthChallengeMiddleware:
    """RFC 9728-style 401 challenges on the MCP endpoint (OAuth resource server).

    Active only when constructed (server.py skips it unless ``oauth_enabled``).
    Challenges requests to the MCP path that carry **no credential**, or whose
    Bearer is a JWT that is already expired or was issued to an OAuth client without
    the challenged scope (read without signature verification — see ``jwt_is_expired``;
    trust enforcement stays at the engine, which refuses that token). Everything else
    passes through untouched, so ``x-api-key`` requests are unaffected.

    The 401 must happen at the HTTP layer: an engine auth failure surfaced as an
    MCP *tool error* rides an HTTP 200, which never triggers the client's OAuth
    discovery or token refresh.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        mcp_path: str,
        resource_metadata_url: str,
        scope_value: str = "extract",
        resource: str = "",
        enforce_audience: bool = False,
    ) -> None:
        self.app = app
        self.mcp_path = mcp_path
        self.challenge_header = oauth_challenge(resource_metadata_url, scope_value)
        self.required_scopes = set(scope_value.split())
        # RFC 8707 audience restriction (ChatGPT/Apps SDK requires it). Off by
        # default; only checked for JWT-shaped credentials, so api-key requests are
        # never affected. See Settings.enforce_audience.
        self.resource = resource
        self.enforce_audience = enforce_audience and bool(resource)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope.get("path", "").startswith(self.mcp_path):
            await self.app(scope, receive, send)
            return

        credential = extract_key_from_headers(Headers(scope=scope))
        challenge = credential is None or (
            looks_like_jwt(credential) and jwt_is_expired(credential)
        )
        # Token not minted for this resource => challenge so the client re-auths
        # with the right resource. JWT-shaped only; the engine's signature check
        # makes the unsigned aud read trustworthy (a forged aud fails there).
        # A False ``challenge`` already rules out ``credential is None``.
        credential_str = cast(str, credential)
        if not challenge and self.enforce_audience and looks_like_jwt(credential_str):
            challenge = self.resource not in jwt_audience(credential_str)
        if not challenge and looks_like_jwt(credential_str):
            granted = jwt_scope(credential_str)
            challenge = granted is not None and not self.required_scopes <= set(granted)

        if challenge:
            await unauthorized(self.challenge_header)(scope, receive, send)
            return

        await self.app(scope, receive, send)


class CredentialCheckMiddleware:
    """401 a request to the MCP path whose credential is absent or refused by the engine.

    The verdict comes from ``CredentialVerifier`` (cached per credential). An engine that cannot
    answer gets a 503, so an outage never reads to a client as a revoked credential.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        mcp_path: str,
        verifier: CredentialVerifier,
        challenge: str | None = None,
    ) -> None:
        self.app = app
        self.mcp_path = mcp_path
        self.verifier = verifier
        self.challenge = challenge

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope.get("path", "").startswith(self.mcp_path):
            await self.app(scope, receive, send)
            return

        credential = extract_key_from_headers(Headers(scope=scope))
        verdict = Verdict.INVALID if credential is None else await self.verifier.verdict(credential)
        if verdict is Verdict.INVALID:
            await unauthorized(self.challenge)(scope, receive, send)
        elif verdict is Verdict.UNAVAILABLE:
            refusal = _jsonrpc_error(
                503,
                -32000,
                "Could not check this credential with the Pulse engine. Try again shortly.",
                {"Retry-After": "5"},
            )
            await refusal(scope, receive, send)
        else:
            await self.app(scope, receive, send)


class ApiKeyCaptureMiddleware:
    """Capture ``x-api-key`` / ``Authorization`` into the per-request ContextVar."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        token = set_caller_api_key(extract_key_from_headers(headers))

        try:
            await self.app(scope, receive, send)
        finally:
            reset_caller_api_key(token)


RESPONSE_HEADERS = (
    (b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'"),
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
)


class ResponseHeadersMiddleware:
    """Browser-hardening headers on every gateway response.

    The gateway answers JSON only, so nothing in it may run, be framed or be sniffed as
    another type.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                present = {name.lower() for name, _ in headers}
                headers.extend(pair for pair in RESPONSE_HEADERS if pair[0] not in present)
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)
