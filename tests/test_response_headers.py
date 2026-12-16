"""Every HTTP response from the server carries the security headers Pulse's API sends."""

from __future__ import annotations

import httpx
import pytest
from starlette.testclient import TestClient

from pulse_mcp.config import Settings
from pulse_mcp.credential_check import CredentialVerifier
from pulse_mcp.instance import create_mcp
from pulse_mcp.server import build_app

EXPECTED = {
    "content-security-policy": "default-src 'none'; frame-ancestors 'none'",
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
}


def _refusing_engine(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        401,
        json={
            "type": "urn:test:error",
            "title": "No valid credentials",
            "status": 401,
            "code": "CREDENTIALS_INVALID",
            "retryable": False,
        },
    )


def _client() -> TestClient:
    # _env_file / env-var aliases are runtime BaseSettings kwargs the pydantic
    # mypy plugin leaves out of the synthesized __init__.
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        MCP_PUBLIC_URL="https://mcp.example.com/mcp",
        MCP_AUTH_SERVER_URL="https://platform.example.com",
        MCP_CORS_ALLOW_ORIGINS="https://claude.ai",
    )
    verifier = CredentialVerifier(settings, transport=httpx.MockTransport(_refusing_engine))
    return TestClient(
        build_app(settings, mcp_instance=create_mcp(local_mode=False), verifier=verifier)
    )


@pytest.mark.parametrize(
    ("method", "path", "headers"),
    [
        ("POST", "/mcp", {}),
        ("POST", "/mcp", {"x-api-key": "refused-key"}),
        ("GET", "/healthz", {}),
        ("GET", "/.well-known/oauth-protected-resource", {}),
        (
            "OPTIONS",
            "/mcp",
            {"Origin": "https://claude.ai", "Access-Control-Request-Method": "POST"},
        ),
    ],
    ids=["401 challenge", "refused credential", "health", "metadata", "preflight"],
)
def test_every_response_is_hardened(method, path, headers):
    with _client() as client:
        response = client.request(method, path, headers=headers)
    assert {name: response.headers.get(name) for name in EXPECTED} == EXPECTED
