"""Pulse MCP gateway — hosted (Streamable HTTP) server assembly.

Builds the FastMCP instance via ``pulse_mcp.instance.create_mcp`` and exposes the
ASGI ``app`` (API-key capture + credential check + optional OAuth challenge + optional CORS + a
``/healthz`` route) for uvicorn::

    uvicorn pulse_mcp.server:app --host 0.0.0.0 --port 8080

The local stdio entrypoint is ``pulse_mcp.cli``.
"""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

# A deployment's own start-up, from an optional module the published package does not include.
# It runs before the libraries below are imported so that it can instrument them.
try:
    import pulse_mcp._hosted as _hosted
except ModuleNotFoundError as exc:
    if exc.name != "pulse_mcp._hosted":
        raise
    _hosted = None  # type: ignore[assignment]
if _hosted is not None:
    _hosted.start()

from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from pulse_mcp.config import Settings, get_settings
from pulse_mcp.credential_check import CredentialVerifier
from pulse_mcp.instance import create_mcp
from pulse_mcp.middleware import (
    ApiKeyCaptureMiddleware,
    CredentialCheckMiddleware,
    OAuthChallengeMiddleware,
    ResponseHeadersMiddleware,
    oauth_challenge,
)

_settings = get_settings()
logging.basicConfig(level=getattr(logging, _settings.log_level.upper(), logging.INFO))
if _hosted is not None:
    _hosted.configure_logging()

mcp = create_mcp(local_mode=False)


async def _healthz(_request: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


def _openai_apps_challenge(token: str):
    async def _challenge(_request: Request) -> PlainTextResponse:
        return PlainTextResponse(token)

    return _challenge


def _resource_metadata_url(public_url: str) -> str:
    """RFC 9728 well-known URL at the origin of the public MCP URL."""
    parts = urlsplit(public_url)
    return f"{parts.scheme}://{parts.netloc}/.well-known/oauth-protected-resource"


def build_app(
    settings: Settings | None = None,
    *,
    mcp_instance=None,
    verifier: CredentialVerifier | None = None,
):
    """MCP streamable app + /healthz, wrapped with the gateway middleware.

    With ``settings.oauth_enabled`` (MCP_PUBLIC_URL + MCP_AUTH_SERVER_URL set), the
    app additionally serves RFC 9728 protected-resource metadata and 401-challenges
    credential-less or expired-JWT requests on the MCP endpoint, which is how OAuth
    clients (Claude connectors) discover the authorization server and know when to
    refresh. Unset (the default), behavior is identical to the api-key-only gateway.

    Every request to the MCP endpoint must carry a credential the engine accepts
    (``CredentialCheckMiddleware``), whatever the method.

    ``mcp_instance`` replaces the module-level instance: a FastMCP session manager can
    only run once, so each app built here needs its own. ``verifier`` replaces the
    credential check that asks the engine.
    """
    settings = settings or _settings
    asgi = (mcp_instance or mcp).streamable_http_app()
    # Health check.
    asgi.router.routes.append(Route("/healthz", _healthz, methods=["GET"]))
    if settings.openai_apps_challenge_token:
        asgi.router.routes.append(
            Route(
                "/.well-known/openai-apps-challenge",
                _openai_apps_challenge(settings.openai_apps_challenge_token),
                methods=["GET"],
            )
        )

    if settings.oauth_enabled:
        metadata = {
            "resource": settings.public_url,
            "authorization_servers": [settings.auth_server_url],
            "scopes_supported": ["extract"],
        }

        async def _protected_resource(_request: Request) -> JSONResponse:
            return JSONResponse(metadata)

        asgi.router.routes.append(
            Route("/.well-known/oauth-protected-resource", _protected_resource, methods=["GET"])
        )

    challenge = (
        oauth_challenge(_resource_metadata_url(settings.public_url))
        if settings.oauth_enabled
        else None
    )
    asgi = CredentialCheckMiddleware(
        asgi,
        mcp_path=settings.streamable_path,
        verifier=verifier or CredentialVerifier(settings),
        challenge=challenge,
    )
    if settings.oauth_enabled:
        asgi = OAuthChallengeMiddleware(
            asgi,
            mcp_path=settings.streamable_path,
            resource_metadata_url=_resource_metadata_url(settings.public_url),
            resource=settings.public_url,
            enforce_audience=settings.enforce_audience,
        )

    origins = settings.cors_origins_list
    if origins:
        asgi = CORSMiddleware(
            asgi,
            allow_origins=origins,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["*"],
            expose_headers=["Mcp-Session-Id", "MCP-Protocol-Version"],
        )
    # Outermost: capture the caller's API key into the per-request ContextVar, and harden
    # every response (the CORS preflight and 401 challenge included).
    return ResponseHeadersMiddleware(ApiKeyCaptureMiddleware(asgi))


app = build_app()
