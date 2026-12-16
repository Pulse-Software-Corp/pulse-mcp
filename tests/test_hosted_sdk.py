"""Hosted MCP calls through the real SDK with mocked upstream HTTP."""

import base64
import json

import httpx
from starlette.testclient import TestClient

import pulse_mcp.tools.parse as parse_mod
from pulse_mcp.config import Settings
from pulse_mcp.credential_check import CredentialVerifier
from pulse_mcp.instance import create_mcp
from pulse_mcp.pulse_client import PulseClient
from pulse_mcp.server import build_app


def test_hosted_calls_forward_each_requests_credential_to_sdk(monkeypatch):
    requests: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            202, json={"parse_id": "parse-1", "created_at": "2026-10-19T00:00:00Z"}
        )

    monkeypatch.delenv("PULSE_API_KEY", raising=False)
    monkeypatch.setattr(
        parse_mod,
        "PulseClient",
        lambda key: PulseClient(key, transport=httpx.MockTransport(answer)),
    )
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        MCP_PUBLIC_URL="https://mcp.example.com/mcp",
        MCP_AUTH_SERVER_URL="https://platform.example.com",
    )

    def accept(_request: httpx.Request) -> httpx.Response:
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

    verifier = CredentialVerifier(settings, transport=httpx.MockTransport(accept))
    app = build_app(settings, mcp_instance=create_mcp(), verifier=verifier)
    payload = (
        base64.urlsafe_b64encode(json.dumps({"exp": 4102444800}).encode()).decode().rstrip("=")
    )
    jwt = f"eyJhbGciOiJSUzI1NiJ9.{payload}.signature"
    headers = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18",
    }

    with TestClient(app, base_url="http://localhost:9000") as client:
        for credential in ({"x-api-key": "caller-key"}, {"Authorization": f"Bearer {jwt}"}):
            response = client.post(
                "/mcp",
                headers={**headers, **credential},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "parse",
                        "arguments": {
                            "file_url": "https://example.com/a.pdf",
                            "config": {"model": "ultra-2"},
                            "async_": True,
                        },
                    },
                },
            )
            assert response.status_code == 200
            result = response.json()["result"]
            assert not result.get("isError"), result
            content = result.get("structuredContent") or json.loads(result["content"][0]["text"])
            assert content.get("parse_id") == "parse-1", content

        assert client.post("/mcp", headers=headers, json={}).status_code == 401

    assert len(requests) == 2
    assert requests[0].headers["x-api-key"] == "caller-key"
    assert "authorization" not in requests[0].headers
    assert requests[1].headers["authorization"] == f"Bearer {jwt}"
    assert not requests[1].headers.get("x-api-key")
    assert all(request.method == "POST" and request.url.path == "/parse" for request in requests)
    assert all(request.headers["pulse-version"] == "2" for request in requests)
