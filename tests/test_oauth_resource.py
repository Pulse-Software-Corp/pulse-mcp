"""OAuth resource-server surface: JWT-shape helpers, 401 challenges, RFC 9728
metadata, and credential forwarding.

The gateway never validates tokens (no signing secret) — these tests cover shape
detection, the env-gated challenge/metadata surface, and which header each
credential shape is forwarded on. Trust enforcement stays at the engine.
"""

import base64
import json
import time
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from pulse_mcp.auth import jwt_audience, jwt_is_expired, jwt_scope, looks_like_jwt
from pulse_mcp.config import Settings
from pulse_mcp.credential_check import CredentialVerifier
from pulse_mcp.instance import create_mcp
from pulse_mcp.pulse_client import PulseClient
from pulse_mcp.server import build_app


def _b64url(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")


def make_jwt(exp: float | None, aud=None, alg: str = "RS256", **claims: str) -> str:
    """Unsigned-but-JWT-shaped token; the gateway never checks signatures.

    The header ``alg`` is cosmetic here: the gateway reads only the shape and
    the payload's exp/aud.
    """
    payload: dict[str, Any] = {"sub": "1", "org_id": "org-1"}
    if exp is not None:
        payload["exp"] = exp
    if aud is not None:
        payload["aud"] = aud
    payload.update(claims)
    return f"{_b64url({'alg': alg, 'typ': 'JWT'})}.{_b64url(payload)}.signature"


def _oauth_settings(**overrides) -> Settings:
    kwargs: dict[str, Any] = dict(
        MCP_PUBLIC_URL="https://mcp.example.com/mcp",
        MCP_AUTH_SERVER_URL="https://platform.example.com",
    )
    kwargs.update(overrides)
    # _env_file / env-var aliases are runtime BaseSettings kwargs the pydantic
    # mypy plugin leaves out of the synthesized __init__.
    return Settings(_env_file=None, **kwargs)  # type: ignore[call-arg]


# --- credential shape helpers --------------------------------------------------


def test_jwts_are_detected():
    assert looks_like_jwt(make_jwt(exp=time.time() + 600))


@pytest.mark.parametrize(
    "credential",
    ["sk-pulse-abc123", "key_0123456789", "a.b", "a.b.c.d", "not..jwt", ""],
)
def test_api_key_shapes_are_not_jwts(credential):
    assert not looks_like_jwt(credential)


def test_expired_jwt_detected():
    assert jwt_is_expired(make_jwt(exp=time.time() - 60))


def test_fresh_jwt_not_expired():
    assert not jwt_is_expired(make_jwt(exp=time.time() + 600))


def test_jwt_without_exp_or_garbage_counts_as_not_expired():
    # Fail open here by design: the engine (which holds the secret) is the
    # authority; this check only decides whether to short-circuit with a 401.
    assert not jwt_is_expired(make_jwt(exp=None))
    assert not jwt_is_expired("garbage.garbage.garbage")


# --- env-gated challenge + metadata surface -------------------------------------
# Sync TestClient (not httpx.ASGITransport): the streamable app's session manager
# starts in the ASGI lifespan, which TestClient runs and ASGITransport does not.


def _accepting_engine(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        404,
        json={
            "type": "urn:test:error",
            "title": "Not found",
            "status": 404,
            "code": "RESOURCE_NOT_FOUND",
            "retryable": False,
        },
    )


def _client(settings: Settings) -> TestClient:
    # Fresh FastMCP per app: a streamable session manager can only run once. The engine
    # accepts every credential here, so these tests see the OAuth layer alone.
    verifier = CredentialVerifier(settings, transport=httpx.MockTransport(_accepting_engine))
    return TestClient(
        build_app(settings, mcp_instance=create_mcp(local_mode=False), verifier=verifier)
    )


def test_oauth_disabled_refuses_without_pointing_at_an_authorization_server():
    # _env_file is a runtime BaseSettings kwarg the pydantic mypy plugin omits
    # from the synthesized __init__, hence the scoped ignore below.
    with _client(Settings(_env_file=None)) as client:  # type: ignore[call-arg]
        resp = client.post("/mcp", json={})
        assert resp.status_code == 401
        assert resp.headers["www-authenticate"] == "Bearer"
        assert client.get("/.well-known/oauth-protected-resource").status_code == 404


def test_credentialless_mcp_request_gets_challenge():
    with _client(_oauth_settings()) as client:
        resp = client.post("/mcp", json={})
    assert resp.status_code == 401
    challenge = resp.headers["www-authenticate"]
    assert challenge.startswith("Bearer ")
    assert (
        'resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource"'
        in challenge
    )
    assert 'scope="extract"' in challenge


def test_expired_bearer_jwt_gets_challenge():
    with _client(_oauth_settings()) as client:
        resp = client.post(
            "/mcp", json={}, headers={"Authorization": f"Bearer {make_jwt(time.time() - 60)}"}
        )
    assert resp.status_code == 401
    assert "www-authenticate" in resp.headers


def test_fresh_bearer_jwt_passes_the_challenge():
    with _client(_oauth_settings()) as client:
        resp = client.post(
            "/mcp", json={}, headers={"Authorization": f"Bearer {make_jwt(time.time() + 600)}"}
        )
    assert resp.status_code != 401


def test_api_key_traffic_is_never_challenged():
    with _client(_oauth_settings()) as client:
        resp = client.post("/mcp", json={}, headers={"x-api-key": "sk-pulse-abc"})
    assert resp.status_code != 401


@pytest.mark.parametrize(
    "claims,challenged",
    [
        ({}, False),
        ({"client_id": "claude", "scope": "extract offline_access"}, False),
        ({"client_id": "claude"}, True),
        ({"client_id": "pulse-cli", "scope": "keys:create"}, True),
    ],
)
def test_an_oauth_client_jwt_without_the_extract_scope_gets_challenge(claims, challenged):
    token = make_jwt(time.time() + 600, **claims)
    with _client(_oauth_settings()) as client:
        resp = client.post("/mcp", json={}, headers={"Authorization": f"Bearer {token}"})
    assert (resp.status_code == 401) is challenged


def test_jwt_scope_reader():
    assert jwt_scope(make_jwt(None)) is None
    assert jwt_scope(make_jwt(None, client_id="c")) == []
    assert jwt_scope(make_jwt(None, scope="extract usage:read")) == ["extract", "usage:read"]
    assert jwt_scope("garbage") is None


# --- RFC 8707 audience enforcement (MCP_ENFORCE_AUDIENCE, default off) -----------

_RESOURCE = "https://mcp.example.com/mcp"


def test_jwt_audience_reader():
    assert jwt_audience(make_jwt(time.time() + 600, aud="x")) == ["x"]
    assert jwt_audience(make_jwt(time.time() + 600, aud=["a", "b"])) == ["a", "b"]
    assert jwt_audience(make_jwt(time.time() + 600)) == []  # no aud
    assert jwt_audience("garbage") == []


def test_audience_not_enforced_by_default_passes_mismatched_aud():
    """Default (enforce off): a token without the resource aud still passes."""
    with _client(_oauth_settings()) as client:
        resp = client.post(
            "/mcp",
            json={},
            headers={
                "Authorization": f"Bearer {make_jwt(time.time() + 600, aud='another-app')}"
            },
        )
    assert resp.status_code != 401


def test_audience_enforced_rejects_token_without_resource():
    with _client(_oauth_settings(MCP_ENFORCE_AUDIENCE=True)) as client:
        resp = client.post(
            "/mcp",
            json={},
            headers={
                "Authorization": f"Bearer {make_jwt(time.time() + 600, aud='another-app')}"
            },
        )
    assert resp.status_code == 401
    assert "www-authenticate" in resp.headers


def test_audience_enforced_allows_token_carrying_resource():
    with _client(_oauth_settings(MCP_ENFORCE_AUDIENCE=True)) as client:
        resp = client.post(
            "/mcp",
            json={},
            headers={
                "Authorization": f"Bearer {make_jwt(time.time() + 600, aud=['another-app', _RESOURCE])}"
            },
        )
    assert resp.status_code != 401


def test_audience_enforcement_never_affects_api_keys():
    with _client(_oauth_settings(MCP_ENFORCE_AUDIENCE=True)) as client:
        resp = client.post("/mcp", json={}, headers={"x-api-key": "sk-pulse-abc"})
    assert resp.status_code != 401


def test_healthz_and_metadata_are_not_challenged():
    with _client(_oauth_settings()) as client:
        health = client.get("/healthz")
        meta = client.get("/.well-known/oauth-protected-resource")
    assert health.status_code == 200
    assert meta.status_code == 200
    assert meta.json() == {
        "resource": "https://mcp.example.com/mcp",
        "authorization_servers": ["https://platform.example.com"],
        "scopes_supported": ["extract"],
    }


# --- credential forwarding (PulseClient) ----------------------------------------


async def _captured_request_headers(credential: str) -> httpx.Headers:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["headers"] = request.headers
        return httpx.Response(
            200,
            json={
                "parse_id": "parse-1",
                "created_at": "2026-10-19T00:00:00Z",
                "status": "processing",
            },
        )

    client = PulseClient(
        credential,
        # _env_file: runtime BaseSettings kwarg missing from the plugin's __init__.
        settings=Settings(_env_file=None),  # type: ignore[call-arg]
        transport=httpx.MockTransport(handler),
    )
    async with client:
        await client.get_job("parse-1")
    return captured["headers"]


@pytest.mark.asyncio
async def test_api_key_forwards_as_x_api_key():
    headers = await _captured_request_headers("sk-pulse-abc123")
    assert headers["x-api-key"] == "sk-pulse-abc123"
    assert "authorization" not in headers


@pytest.mark.asyncio
async def test_jwt_forwards_as_bearer():
    token = make_jwt(exp=time.time() + 600)
    headers = await _captured_request_headers(token)
    assert headers["authorization"] == f"Bearer {token}"
    assert not headers.get("x-api-key")
