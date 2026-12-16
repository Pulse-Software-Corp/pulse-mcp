"""Every MCP method needs a credential the engine accepts.

A key's presence is not enough: an unknown key gets none of the catalogue (``initialize``,
``tools/list``, ``prompts/list``, ``resources/list``).
The engine is an ``httpx.MockTransport`` here: it 401s every key but ``GOOD_KEY``.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from pulse_mcp.config import Settings
from pulse_mcp.credential_check import PROBE_JOB_ID, CredentialVerifier, Verdict
from pulse_mcp.instance import create_mcp
from pulse_mcp.server import build_app

GOOD_KEY = "sk-pulse-good"
GARBAGE_KEY = "A" * 43
METHODS = ("initialize", "tools/list", "prompts/list", "resources/list", "tools/call")
_HEADERS = {"Accept": "application/json, text/event-stream"}


def _settings(**overrides: Any) -> Settings:
    # _env_file / env-var aliases are runtime BaseSettings kwargs the pydantic
    # mypy plugin leaves out of the synthesized __init__.
    return Settings(_env_file=None, **overrides)  # type: ignore[call-arg]


class Engine:
    """Answers the probe like the engine: 401 for an unknown key, RESOURCE_NOT_FOUND for the absent job."""

    def __init__(
        self, status_for_good_key: int = 404, code: str | None = "RESOURCE_NOT_FOUND"
    ) -> None:
        self.status_for_good_key = status_for_good_key
        self.code = code
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("x-api-key") != GOOD_KEY:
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
        error = {
            "type": "urn:test:error",
            "title": "Test error",
            "status": self.status_for_good_key,
            "code": self.code or "UNKNOWN",
            "retryable": False,
        }
        return httpx.Response(self.status_for_good_key, json=error)


def _verifier(engine: Engine, **kwargs: Any) -> CredentialVerifier:
    return CredentialVerifier(_settings(), transport=httpx.MockTransport(engine), **kwargs)


def _rpc(method: str) -> dict:
    params: dict[str, Any] = {}
    if method == "initialize":
        params = {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "1"},
        }
    elif method == "tools/call":
        params = {"name": "get_job", "arguments": {"job_id": "j"}}
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


def _client(engine: Engine, settings: Settings | None = None) -> TestClient:
    settings = settings or _settings()
    app = build_app(settings, mcp_instance=create_mcp(local_mode=False), verifier=_verifier(engine))
    return TestClient(app, base_url="http://localhost:8080")


# --- the transport refuses an unknown key on every method -----------------------


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize(
    "headers",
    [{"x-api-key": GARBAGE_KEY}, {"Authorization": f"Bearer {GARBAGE_KEY}"}, {}],
    ids=["x-api-key", "bearer", "absent"],
)
def test_an_unknown_or_absent_key_gets_401_on_every_method(method, headers):
    with _client(Engine()) as client:
        resp = client.post("/mcp", json=_rpc(method), headers={**_HEADERS, **headers})
    assert resp.status_code == 401
    assert resp.json() == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32001, "message": "Unauthorized"},
    }
    assert "tools" not in resp.text


def test_an_unknown_key_gets_the_same_oauth_challenge_as_an_absent_one():
    settings = _settings(
        MCP_PUBLIC_URL="https://mcp.example.com/mcp",
        MCP_AUTH_SERVER_URL="https://platform.example.com",
    )
    with _client(Engine(), settings) as client:
        absent = client.post("/mcp", json=_rpc("tools/list"), headers=_HEADERS)
        unknown = client.post(
            "/mcp", json=_rpc("tools/list"), headers={**_HEADERS, "x-api-key": GARBAGE_KEY}
        )
    assert absent.status_code == unknown.status_code == 401
    assert absent.headers["www-authenticate"] == unknown.headers["www-authenticate"]
    assert absent.json() == unknown.json()


def test_an_accepted_key_lists_the_tools():
    with _client(Engine()) as client:
        resp = client.post(
            "/mcp", json=_rpc("tools/list"), headers={**_HEADERS, "x-api-key": GOOD_KEY}
        )
    assert resp.status_code == 200
    assert {tool["name"] for tool in resp.json()["result"]["tools"]} >= {"extract", "get_job"}


def test_an_engine_that_cannot_answer_is_a_503_not_a_401():
    with _client(Engine(500, "GENERAL_001")) as client:
        resp = client.post(
            "/mcp", json=_rpc("tools/list"), headers={**_HEADERS, "x-api-key": GOOD_KEY}
        )
    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "5"


@pytest.mark.parametrize(
    "body", [[], None, "unexpected", 42, True], ids=["array", "null", "string", "number", "boolean"]
)
def test_a_malformed_probe_response_is_unavailable_and_not_cached(body):
    requests: list[httpx.Request] = []

    def malformed(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200, content=json.dumps(body), headers={"Content-Type": "application/json"}
        )

    settings = _settings()
    verifier = CredentialVerifier(settings, transport=httpx.MockTransport(malformed))
    app = build_app(settings, mcp_instance=create_mcp(local_mode=False), verifier=verifier)
    with TestClient(app, base_url="http://localhost:8080", raise_server_exceptions=False) as client:
        for method in ("initialize", "tools/list"):
            resp = client.post(
                "/mcp", json=_rpc(method), headers={**_HEADERS, "x-api-key": GOOD_KEY}
            )
            assert resp.status_code == 503
            assert resp.headers["retry-after"] == "5"
            assert resp.json() == {
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": -32000,
                    "message": "Could not check this credential with the Pulse engine. Try again shortly.",
                },
            }
    assert len(requests) == 2


def test_a_hung_engine_is_a_503_within_the_deadline():
    async def hang(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(60)
        raise AssertionError("the probe outlived its deadline")

    settings = _settings(MCP_CREDENTIAL_CHECK_TIMEOUT_SECONDS=0.2)
    verifier = CredentialVerifier(settings, transport=httpx.MockTransport(hang))
    app = build_app(settings, mcp_instance=create_mcp(local_mode=False), verifier=verifier)
    with TestClient(app, base_url="http://localhost:8080") as client:
        started = time.monotonic()
        resp = client.post(
            "/mcp", json=_rpc("initialize"), headers={**_HEADERS, "x-api-key": GOOD_KEY}
        )
        elapsed = time.monotonic() - started
    assert resp.status_code == 503
    assert resp.json()["error"]["message"].startswith("Could not check this credential")
    assert elapsed < 5


def test_the_deadline_defaults_to_five_seconds():
    assert _settings().credential_check_timeout_seconds == 5.0


def test_health_is_not_checked():
    engine = Engine()
    with _client(engine) as client:
        assert client.get("/healthz").status_code == 200
    assert engine.requests == []


# --- the verifier ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code", "verdict"),
    [
        (404, "RESOURCE_NOT_FOUND", Verdict.VALID),
        (403, "ACCOUNT_SUSPENDED", Verdict.VALID),  # the tools explain the refusal
        (403, "PERMISSION_DENIED", Verdict.VALID),
        (404, "JOB_001", Verdict.UNAVAILABLE),
        (500, "GENERAL_001", Verdict.UNAVAILABLE),
        (500, "RESOURCE_NOT_FOUND", Verdict.UNAVAILABLE),
        (503, "GENERAL_002", Verdict.UNAVAILABLE),
        (404, "NOT_FOUND", Verdict.UNAVAILABLE),  # the engine URL does not serve /parse
        (404, None, Verdict.UNAVAILABLE),
        (429, None, Verdict.UNAVAILABLE),  # a proxy in front of the engine
        (400, None, Verdict.UNAVAILABLE),
        (307, None, Verdict.UNAVAILABLE),
        (200, None, Verdict.UNAVAILABLE),
    ],
)
async def test_only_the_engines_post_auth_answer_accepts_a_key(status, code, verdict):
    assert await _verifier(Engine(status, code)).verdict(GOOD_KEY) is verdict
    assert await _verifier(Engine(status, code)).verdict(GARBAGE_KEY) is Verdict.INVALID


@pytest.mark.asyncio
async def test_a_key_that_cannot_be_sent_is_refused_without_a_probe():
    engine = Engine()
    assert await _verifier(engine).verdict("caf\xe9") is Verdict.INVALID
    assert engine.requests == []


@pytest.mark.asyncio
async def test_an_unreachable_engine_is_unavailable():
    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    verifier = CredentialVerifier(_settings(), transport=httpx.MockTransport(down))
    assert await verifier.verdict(GOOD_KEY) is Verdict.UNAVAILABLE


@pytest.mark.asyncio
async def test_a_probe_past_its_deadline_is_unavailable_and_not_cached():
    calls = []

    async def hang(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        await asyncio.sleep(60)
        raise AssertionError("the probe outlived its deadline")

    settings = _settings(MCP_CREDENTIAL_CHECK_TIMEOUT_SECONDS=0.05)
    verifier = CredentialVerifier(settings, transport=httpx.MockTransport(hang))
    assert await verifier.verdict(GOOD_KEY) is Verdict.UNAVAILABLE
    assert await verifier.verdict(GOOD_KEY) is Verdict.UNAVAILABLE
    assert len(calls) == 2
    assert verifier._inflight == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("hung_request", [False, True], ids=["completed-probe", "timed-out-probe"])
async def test_the_probe_deadline_does_not_cancel_client_cleanup(hung_request):
    class SlowClosingTransport(httpx.AsyncBaseTransport):
        closed = False

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if hung_request:
                await asyncio.Event().wait()
            return Engine()(request)

        async def aclose(self) -> None:
            await asyncio.sleep(0.1)
            self.closed = True

    transport = SlowClosingTransport()
    settings = _settings(MCP_CREDENTIAL_CHECK_TIMEOUT_SECONDS=0.02)
    verifier = CredentialVerifier(settings, transport=transport)

    verdict = await verifier.verdict(GOOD_KEY)

    assert transport.closed
    assert verdict is (Verdict.UNAVAILABLE if hung_request else Verdict.VALID)


@pytest.mark.asyncio
async def test_the_probe_polls_a_job_that_cannot_exist():
    engine = Engine()
    await _verifier(engine).verdict(GOOD_KEY)
    (request,) = engine.requests
    assert request.method == "GET"
    assert request.headers["pulse-version"] == "2"
    assert request.url.path == f"/parse/{PROBE_JOB_ID}"


@pytest.mark.asyncio
async def test_verdicts_are_cached_for_the_ttl_only():
    now = [0.0]
    engine = Engine()
    verifier = _verifier(engine, ttl_seconds=60, clock=lambda: now[0])
    for _ in range(3):
        assert await verifier.verdict(GOOD_KEY) is Verdict.VALID
        assert await verifier.verdict(GARBAGE_KEY) is Verdict.INVALID
    assert len(engine.requests) == 2
    now[0] = 61.0
    await verifier.verdict(GOOD_KEY)
    assert len(engine.requests) == 3


@pytest.mark.asyncio
async def test_unavailable_is_never_cached():
    engine = Engine(500, "GENERAL_001")
    verifier = _verifier(engine)
    await verifier.verdict(GOOD_KEY)
    await verifier.verdict(GOOD_KEY)
    assert len(engine.requests) == 2


@pytest.mark.asyncio
async def test_the_cache_is_bounded_and_never_holds_a_credential():
    verifier = _verifier(Engine(), max_entries=3)
    for index in range(10):
        await verifier.verdict(f"{GARBAGE_KEY}{index}")
    assert len(verifier._cache) == 3
    assert not any(GARBAGE_KEY in digest for digest in verifier._cache)


@pytest.mark.asyncio
async def test_concurrent_requests_with_one_key_share_one_probe():
    engine = Engine()
    verifier = _verifier(engine)
    verdicts = await asyncio.gather(*(verifier.verdict(GOOD_KEY) for _ in range(20)))
    assert set(verdicts) == {Verdict.VALID}
    assert len(engine.requests) == 1


@pytest.mark.asyncio
async def test_a_cancelled_first_caller_does_not_fail_the_others():
    release = asyncio.Event()

    async def slow(request: httpx.Request) -> httpx.Response:
        await release.wait()
        return Engine()(request)

    verifier = CredentialVerifier(_settings(), transport=httpx.MockTransport(slow))
    first = asyncio.create_task(verifier.verdict(GOOD_KEY))
    await asyncio.sleep(0)
    second = asyncio.create_task(verifier.verdict(GOOD_KEY))
    await asyncio.sleep(0)
    first.cancel()
    release.set()
    assert await second is Verdict.VALID
