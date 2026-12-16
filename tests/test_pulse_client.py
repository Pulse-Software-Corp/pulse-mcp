"""Exercise MCP's adapter through the published V2 SDK and a mock HTTP transport."""

import json
from typing import Any

import httpx
import pytest

from pulse_mcp.config import Settings
from pulse_mcp.errors import PulseEngineError
from pulse_mcp.pulse_client import PulseClient

CREATED = "2026-10-19T00:00:00Z"


def client(handler, key="KEY123"):
    return PulseClient(
        key,
        settings=Settings(_env_file=None),  # type: ignore[call-arg]
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.asyncio
async def test_sdk_parse_submit_status_and_result():
    requests = []

    def handler(request):
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(202, json={"parse_id": "parse-1", "created_at": CREATED})
        if request.url.path.endswith("/result"):
            return httpx.Response(
                200,
                json={
                    "parse_id": "parse-1",
                    "markdown": "hello",
                    "elements": [],
                    "usage": {"request": {"pages_processed": 1, "credits_used": 1}},
                    "history": {"file_name": "a.pdf"},
                },
            )
        return httpx.Response(
            200, json={"parse_id": "parse-1", "created_at": CREATED, "status": "completed"}
        )

    async with client(handler) as c:
        submitted = await c.run(
            "parse", file_url="https://example.com/a.pdf", config={"model": "ultra-2"}, async_=True
        )
        status, timeout = await c.wait_for_job(submitted["parse_id"])
        result = await c.get_result(submitted["parse_id"])

    assert not timeout and status["status"] == "completed"
    assert result["markdown"] == "hello"
    assert [r.url.path for r in requests] == ["/parse", "/parse/parse-1", "/parse/parse-1/result"]
    assert all(
        r.headers["pulse-version"] == "2" and r.headers["x-api-key"] == "KEY123" for r in requests
    )
    assert b'"ultra-2"' in requests[0].content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,path",
    [
        ("extract", "/extract/extract-1"),
        ("split", "/split/split-1"),
        ("tables", "/tables/tables-1"),
        ("charts", "/charts/charts-1"),
        ("pipeline", "/pipeline/pipeline-1"),
        ("batch", "/parse/batch/batch-1"),
    ],
)
async def test_job_ids_route_to_their_sdk_resource(kind, path):
    seen = []

    def handler(request):
        seen.append(request.url.path)
        data: dict[str, Any] = {
            f"{kind}_id": f"{kind}-1",
            "created_at": CREATED,
            "status": "processing",
        }
        if kind == "batch":
            data["summary"] = dict.fromkeys(
                ("queued", "processing", "completed", "failed", "canceled", "expired", "total"), 0
            )
        return httpx.Response(200, json=data)

    async with client(handler) as c:
        await c.get_job(f"{kind}-1")
    assert seen == [path]


@pytest.mark.asyncio
async def test_invalid_id_does_not_send_request():
    async with client(lambda request: pytest.fail("unexpected request")) as c:
        with pytest.raises(PulseEngineError, match="V2 job ID"):
            await c.get_job("legacy-uuid")


@pytest.mark.asyncio
async def test_v2_problem_details_remain_actionable():
    problem = {
        "type": "https://example.com/error",
        "title": "Invalid",
        "status": 400,
        "code": "REQUEST_INVALID",
        "detail": "Invalid page range",
        "retryable": False,
    }
    async with client(lambda request: httpx.Response(400, json=problem)) as c:
        with pytest.raises(PulseEngineError, match="Invalid page range") as caught:
            await c.run("extract", parse_id="parse-1", config={"input_schema": {}}, async_=True)
    assert caught.value.code == "REQUEST_INVALID"


@pytest.mark.asyncio
async def test_no_automatic_retry_on_submission():
    seen = []

    def handler(request):
        seen.append(request)
        raise httpx.ConnectError("unavailable", request=request)

    async with client(handler) as c:
        with pytest.raises(PulseEngineError, match="Could not reach"):
            await c.run(
                "parse",
                file_url="https://example.com/a.pdf",
                config={"model": "ultra-2"},
                async_=True,
            )
    assert len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resource", ["parse", "extract", "split", "tables", "charts", "batch", "pipeline"]
)
@pytest.mark.parametrize("status_code", [408, 429, 500, 502, 503, 504])
async def test_sdk_does_not_retry_submission_after_http_error(resource: str, status_code: int):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            status_code,
            json={
                "type": "https://example.com/error",
                "title": "Unavailable",
                "status": status_code,
                "code": "UPSTREAM_UNAVAILABLE",
                "detail": "Upstream unavailable",
                "retryable": True,
            },
        )

    kwargs: dict[str, Any] = {"config_id": "config-1"}
    if resource in {"parse", "pipeline"}:
        kwargs["file_url"] = "https://example.com/a.pdf"
    elif resource == "batch":
        kwargs["file_urls"] = ["https://example.com/a.pdf"]
    else:
        kwargs["parse_id"] = "parse-1"
    if resource not in {"batch", "pipeline"}:
        kwargs["async_"] = True

    async with client(handler) as c:
        with pytest.raises(PulseEngineError, match="Upstream unavailable") as caught:
            await c.run(resource, **kwargs)

    assert caught.value.status_code == status_code
    assert len(seen) == 1
    assert seen[0].method == "POST"


@pytest.mark.asyncio
async def test_timeout_and_progress():
    statuses = iter(["queued", "processing"])
    progress = []

    def handler(request):
        return httpx.Response(
            200, json={"parse_id": "parse-1", "created_at": CREATED, "status": next(statuses)}
        )

    async def report(status, job):
        progress.append(status)

    async with client(handler) as c:
        job, timed_out = await c.wait_for_job("parse-1", budget_seconds=0, on_progress=report)
    assert timed_out and job["status"] == "queued" and progress == ["queued"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resource,kwargs,path,expected_id",
    [
        (
            "extract",
            {"parse_id": "parse-1", "config": {"input_schema": {"type": "object"}}, "async_": True},
            "/extract",
            "extract_id",
        ),
        (
            "split",
            {"parse_id": "parse-1", "config": {"topics": [{"name": "finance"}]}, "async_": True},
            "/split",
            "split_id",
        ),
        (
            "tables",
            {"parse_id": "parse-1", "config": {"format": ["md"]}, "async_": True},
            "/tables",
            "tables_id",
        ),
        (
            "charts",
            {"parse_id": "parse-1", "config": {"data_points": 20}, "async_": True},
            "/charts",
            "charts_id",
        ),
        (
            "batch",
            {"file_urls": ["https://example.com/a.pdf"], "config": {"model": "ultra-2"}},
            "/parse/batch",
            "batch_id",
        ),
        (
            "pipeline",
            {"file_url": "https://example.com/a.pdf", "config_id": "config-1"},
            "/pipeline",
            "pipeline_id",
        ),
    ],
)
async def test_sdk_submit_resources_use_v2_endpoints(resource, kwargs, path, expected_id):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(202, json={expected_id: f"{resource}-1", "created_at": CREATED})

    async with client(handler) as c:
        result = await c.run(resource, **kwargs)
    assert result[expected_id] == f"{resource}-1"
    assert requests[0].url.path == path
    assert requests[0].headers["pulse-version"] == "2"
    if resource in {"extract", "split", "tables", "charts"}:
        assert json.loads(requests[0].content) == {
            "parse_id": "parse-1",
            "async": True,
            "config": kwargs["config"],
        }


@pytest.mark.asyncio
async def test_sdk_uploads_local_file_directly_to_parse():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(202, json={"parse_id": "parse-1", "created_at": CREATED})

    async with client(handler) as c:
        await c.run(
            "parse",
            file=("report.pdf", b"%PDF-test", "application/pdf"),
            config={"model": "ultra-2"},
            async_=True,
        )
    assert requests[0].url.path == "/parse"
    assert b'name="file"' in requests[0].content and b"%PDF-test" in requests[0].content


@pytest.mark.asyncio
async def test_result_keeps_explicit_null_values():
    body = {
        "extract_id": "extract-1",
        "usage": {"request": {"pages_processed": 1, "credits_used": 1}},
        "history": {"file_name": "a.pdf"},
        "extraction": {"enriched": {"field": {"value": "x", "citation": [], "confidence": None}}},
    }
    async with client(lambda request: httpx.Response(200, json=body)) as c:
        result = await c.get_result("extract-1")
    assert result["extraction"]["enriched"]["field"]["confidence"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", [None, "Your organization is suspended."])
async def test_sdk_problem_keeps_title_without_detail(detail):
    problem = {
        "type": "https://docs.runpulse.com/errors/account-suspended",
        "title": "Account suspended",
        "status": 403,
        "code": "ACCOUNT_SUSPENDED",
        "retryable": False,
    }
    if detail is not None:
        problem["detail"] = detail
    async with client(lambda request: httpx.Response(403, json=problem)) as c:
        with pytest.raises(PulseEngineError) as caught:
            await c.get_job("parse-1")
    assert caught.value.code == "ACCOUNT_SUSPENDED"
    assert str(caught.value) == (detail or "Account suspended")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "override,expected_url",
    [
        (None, "https://api.runpulse.com/parse/parse-1"),
        ("", "https://api.runpulse.com/parse/parse-1"),
        ("https://eu.example.test/pulse/", "https://eu.example.test/pulse/parse/parse-1"),
    ],
)
async def test_sdk_uses_its_default_url_or_explicit_override(monkeypatch, override, expected_url):
    monkeypatch.delenv("PULSE_ENGINE_BASE_URL", raising=False)
    if override is not None:
        monkeypatch.setenv("PULSE_ENGINE_BASE_URL", override)
    requests = []

    def answer(request):
        requests.append(request)
        return httpx.Response(
            200, json={"parse_id": "parse-1", "created_at": CREATED, "status": "processing"}
        )

    async with client(answer) as c:
        await c.get_job("parse-1")
    assert str(requests[0].url) == expected_url
    assert requests[0].headers["pulse-version"] == "2"
    assert requests[0].headers["x-api-key"] == "KEY123"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "canceled", "expired"])
async def test_polling_stops_when_a_v2_job_ends_without_result(status):
    requests = []

    def answer(request):
        requests.append(request)
        return httpx.Response(
            200, json={"parse_id": "parse-1", "created_at": CREATED, "status": status}
        )

    async with client(answer) as c:
        job, timed_out = await c.wait_for_job("parse-1", budget_seconds=0)
    assert not timed_out and job["status"] == status
    assert len(requests) == 1
