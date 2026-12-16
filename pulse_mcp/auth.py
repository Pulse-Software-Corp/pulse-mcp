"""Caller API-key resolution for the gateway.

Hosted (Streamable HTTP) path: the ASGI middleware (``pulse_mcp.middleware``)
extracts the key from request headers and stores it in a ContextVar per request.
Tools call ``get_caller_api_key`` to read it. The local (stdio) path has no HTTP
request, so we fall back to the ``PULSE_API_KEY`` environment variable.

The key is **not** validated here — it is forwarded to the engine, which authenticates
it. This module only resolves *which* key to forward.
"""

from __future__ import annotations

import base64
import json
import os
import time
from contextvars import ContextVar, Token

from starlette.datastructures import Headers

from pulse_mcp.errors import MissingApiKeyError

# Per-request caller API key, set by the ASGI middleware on the hosted path.
_caller_api_key: ContextVar[str | None] = ContextVar("pulse_caller_api_key", default=None)


def set_caller_api_key(api_key: str | None) -> Token:
    """Store the caller's API key in the current context. Returns a reset token."""
    return _caller_api_key.set(api_key)


def reset_caller_api_key(token: Token) -> None:
    """Restore the previous context value (call from the middleware's ``finally``)."""
    _caller_api_key.reset(token)


def extract_key_from_headers(headers: Headers) -> str | None:
    """Pull an API key from request headers.

    Accepts ``x-api-key`` or ``Authorization: Bearer <key>``
    """
    key = headers.get("x-api-key")
    if key:
        return key.strip() or None

    auth = headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None

    return None


def get_caller_api_key() -> str:
    """Return the caller's Pulse API key, or raise ``MissingApiKeyError``.

    Resolution order: per-request ContextVar (hosted) -> ``PULSE_API_KEY`` env (local).
    """
    key = _caller_api_key.get() or os.getenv("PULSE_API_KEY") or None
    if not key:
        raise MissingApiKeyError()
    return key


# --- OAuth credential shape helpers ----------------------------------------------
# The gateway never validates tokens (it has no signing secret); these only
# distinguish credential *shapes* so the right forwarding header / challenge is
# chosen. Trust enforcement stays at the engine.


def _b64url_decode(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def looks_like_jwt(credential: str) -> bool:
    """True if the credential is JWT-shaped: three b64url segments, JSON header with alg."""
    parts = credential.split(".")
    if len(parts) != 3:
        return False
    try:
        header = json.loads(_b64url_decode(parts[0]))
    except Exception:
        return False
    return isinstance(header, dict) and "alg" in header


def jwt_is_expired(credential: str, *, leeway_seconds: float = 0.0) -> bool:
    """Read a JWT's ``exp`` WITHOUT verifying the signature.

    Safe in this position only: the result chooses between proceeding and returning
    the OAuth 401 challenge (which prompts the client to refresh). A forged or
    tampered token that "passes" here is still rejected by the engine, which holds
    the signing secret. Unparseable claims count as not-expired for the same reason.
    """
    try:
        payload = json.loads(_b64url_decode(credential.split(".")[1]))
        exp = payload.get("exp")
        return exp is not None and float(exp) <= time.time() + leeway_seconds
    except Exception:
        return False


def jwt_scope(credential: str) -> list[str] | None:
    """Read the scope of a JWT issued to an OAuth client, WITHOUT verifying the signature.

    None when the token carries neither a ``scope`` nor a ``client_id`` claim, so no scope
    limits it. Same trust model as ``jwt_is_expired``: the value only decides whether to
    proceed or return the 401 challenge.
    """
    try:
        claims = json.loads(_b64url_decode(credential.split(".")[1]))
    except Exception:
        return None
    if not isinstance(claims, dict) or not ({"scope", "client_id"} & claims.keys()):
        return None
    scope = claims.get("scope")
    return scope.split() if isinstance(scope, str) else []


def jwt_audience(credential: str) -> list[str]:
    """Read a JWT's ``aud`` WITHOUT verifying the signature, normalized to a list.

    Same trust model as ``jwt_is_expired``: the value only decides whether to
    proceed or return the 401 challenge — a forged ``aud`` still fails the engine's
    signature check. Unparseable claims => empty list.
    """
    try:
        aud = json.loads(_b64url_decode(credential.split(".")[1])).get("aud")
    except Exception:
        return []
    if isinstance(aud, str):
        return [aud]
    if isinstance(aud, list):
        return [a for a in aud if isinstance(a, str)]
    return []
