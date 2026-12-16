"""Exercise V2 tool inputs, job behavior, and calls through the published SDK."""

import json
from email.parser import BytesParser
from typing import Any

import httpx
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import TextContent

import pulse_mcp.tools.batch as batch_mod
import pulse_mcp.tools.charts as charts_mod
import pulse_mcp.tools.extract as extract_mod
import pulse_mcp.tools.jobs as jobs_mod
import pulse_mcp.tools.parse as parse_mod
import pulse_mcp.tools.split as split_mod
import pulse_mcp.tools.tables as tables_mod
from pulse_mcp.instance import create_mcp
from pulse_mcp.pulse_client import PulseClient

PARSE_CONFIG = {"model": "ultra-2"}
SCHEMA = {"type": "object", "properties": {"name": {"type": "string"}}}
CREATED = "2026-10-19T00:00:00Z"


class FakeClient:
    last: dict[str, Any] = {}
    timed_out = False
    status = "completed"

    def __init__(self, api_key):
        self.last["api_key"] = api_key

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def run(self, resource, **kwargs):
        self.last["resource"] = resource
        self.last["kwargs"] = kwargs
        return {f"{resource}_id": f"{resource}-1"}

    async def wait_for_job(self, job_id, **kwargs):
        self.last["wait_calls"] = self.last.get("wait_calls", 0) + 1
        return await self.get_job(job_id), self.timed_out

    async def get_job(self, job_id):
        kind = job_id.partition("-")[0]
        return {"status": self.status, f"{kind}_id": job_id}

    async def get_result(self, job_id):
        self.last["result_reads"] = self.last.get("result_reads", 0) + 1
        return {"id": job_id, "markdown": "hello"}


@pytest.fixture
def fake_engine(monkeypatch):
    monkeypatch.setenv("PULSE_API_KEY", "test-key")
    for module in (batch_mod, charts_mod, extract_mod, jobs_mod, parse_mod, split_mod, tables_mod):
        monkeypatch.setattr(module, "PulseClient", FakeClient)
    FakeClient.last = {}
    FakeClient.timed_out = False
    FakeClient.status = "completed"


async def call(name, args, *, is_error=False):
    async with create_connected_server_and_client_session(create_mcp()) as session:
        response = await session.call_tool(name, args)
    assert response.isError is is_error
    if response.structuredContent is not None:
        return response.structuredContent
    for block in response.content:
        if isinstance(block, TextContent):
            return json.loads(block.text)
    raise AssertionError("no text payload")


def _submitted_config(request: httpx.Request) -> dict:
    if request.headers["content-type"].startswith("application/json"):
        return json.loads(request.content)["config"]
    message = BytesParser().parsebytes(
        f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode() + request.content
    )
    for part in message.walk():
        if part.get_param("name", header="content-disposition") == "config":
            payload = part.get_payload(decode=True)
            assert isinstance(payload, bytes)
            return json.loads(payload)
    raise AssertionError("no multipart config")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,args,config",
    [
        (
            "parse",
            {"file_url": "https://example.com/a.pdf", "async_": True},
            {
                "model": "ultra-2",
                "enhancements": {"figures": {"describe": ["all"], "future_option": True}},
                "future_option": {"count": 1},
            },
        ),
        (
            "extract",
            {"parse_id": "parse-1", "async_": True},
            {"input_schema": SCHEMA, "future_option": True},
        ),
        (
            "split",
            {"parse_id": "parse-1", "async_": True},
            {"topics": [{"name": "Finance", "future_option": True}]},
        ),
        (
            "tables",
            {"parse_id": "parse-1", "async_": True},
            {"format": ["json"], "effort": "high"},
        ),
        (
            "charts",
            {"parse_id": "parse-1", "async_": True},
            {"enhancements": {"zoom": True, "future_option": True}},
        ),
        (
            "parse_batch",
            {"file_urls": ["https://example.com/a.pdf"]},
            {"model": "ultra-2", "future_option": True},
        ),
        (
            "pipeline",
            {"file_url": "https://example.com/a.pdf", "async_": True},
            {
                "step": {"type": "parse", "config": {"model": "ultra-2", "future_option": True}},
                "children": [{"type": "tables", "config": {"format": ["json"], "effort": "high"}}],
                "future_option": True,
            },
        ),
    ],
)
async def test_configs_reach_sdk_transport_without_losing_unknown_fields(
    monkeypatch, tool, args, config
):
    requests = []
    resource = "batch" if tool == "parse_batch" else tool

    def answer(request):
        requests.append(request)
        assert _submitted_config(request) == config
        return httpx.Response(202, json={f"{resource}_id": f"{resource}-1", "created_at": CREATED})

    monkeypatch.setenv("PULSE_API_KEY", "test-key")
    for module in (batch_mod, charts_mod, extract_mod, parse_mod, split_mod, tables_mod):
        monkeypatch.setattr(
            module,
            "PulseClient",
            lambda key: PulseClient(key, transport=httpx.MockTransport(answer)),
        )
    result = await call(tool, {**args, "config": config})
    assert result["job_id"] == f"{resource}-1"
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("local_mode", [False, True])
@pytest.mark.parametrize(
    "config,field",
    [
        ({"model": "ultra-2", "page_rnge": "1-2"}, "config.page_rnge"),
        (
            {"model": "ultra-2", "enhancements": {"figures": {"describ": ["all"]}}},
            "config.enhancements.figures.describ",
        ),
    ],
)
async def test_config_typos_reach_engine_validation(monkeypatch, local_mode, config, field):
    requests = []
    detail = f"{field}: unknown field"

    def answer(request):
        requests.append(request)
        assert _submitted_config(request) == config
        return httpx.Response(
            400,
            json={
                "type": "https://docs.runpulse.com/errors/REQUEST_INVALID",
                "title": "Invalid request",
                "status": 400,
                "code": "REQUEST_INVALID",
                "detail": detail,
                "retryable": False,
            },
        )

    monkeypatch.setenv("PULSE_API_KEY", "test-key")
    monkeypatch.setattr(
        parse_mod,
        "PulseClient",
        lambda key: PulseClient(key, transport=httpx.MockTransport(answer)),
    )
    async with create_connected_server_and_client_session(
        create_mcp(local_mode=local_mode)
    ) as session:
        response = await session.call_tool(
            "parse", {"file_url": "https://example.com/a.pdf", "config": config}
        )
    assert response.isError
    assert response.structuredContent == {"error": detail}
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config",
    [
        {},
        {"model": "ultra-2", "page_range": []},
        {"model": "ultra-2", "enhancements": {"figures": {"describe": {"all": True}}}},
    ],
)
async def test_config_still_validates_sdk_fields_before_submission(fake_engine, config):
    async with create_connected_server_and_client_session(create_mcp()) as session:
        response = await session.call_tool(
            "parse", {"file_url": "https://example.com/a.pdf", "config": config}
        )
    assert response.isError
    assert "resource" not in FakeClient.last


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,args,resource",
    [
        (
            "parse",
            {
                "file_url": "https://example.com/a.pdf",
                "config": {
                    "model": "ultra-2",
                    "page_range": "1-3",
                    "enhancements": {
                        "figures": {"describe": ["all"]},
                        "spreadsheet": {"trim_empty": ["rows"]},
                    },
                    "extensions": {
                        "additional_formats": ["html"],
                        "chunking": {
                            "strategies": [{"strategy": "semantic", "max_characters": 500}]
                        },
                    },
                },
            },
            "parse",
        ),
        (
            "extract",
            {
                "parse_id": "parse-1",
                "config": {
                    "input_schema": SCHEMA,
                    "prompt": "read carefully",
                    "effort": "high",
                    "page_range": "2",
                },
            },
            "extract",
        ),
        (
            "split",
            {"parse_id": "parse-1", "config": {"topics": [{"name": "Finance"}], "effort": "high"}},
            "split",
        ),
        (
            "tables",
            {"parse_id": "parse-1", "config": {"format": ["md", "json"], "page_range": "2"}},
            "tables",
        ),
        (
            "charts",
            {
                "parse_id": "parse-1",
                "config": {
                    "data_points": 50,
                    "export_formats": ["csv"],
                    "enhancements": {"zoom": True},
                },
            },
            "charts",
        ),
        (
            "parse_batch",
            {"file_urls": ["https://example.com/a.pdf"], "config": PARSE_CONFIG},
            "batch",
        ),
        (
            "parse_batch",
            {"folder_url": "s3://bucket/folder/", "max_depth": 0, "config_id": "config-1"},
            "batch",
        ),
        (
            "pipeline",
            {"file_url": "https://example.com/a.pdf", "config_id": "config-1"},
            "pipeline",
        ),
        (
            "pipeline",
            {
                "file_url": "https://example.com/a.pdf",
                "config": {
                    "step": {"type": "parse", "config": PARSE_CONFIG},
                    "children": [{"type": "extract", "config": {"input_schema": SCHEMA}}],
                },
            },
            "pipeline",
        ),
    ],
)
async def test_tools_forward_sdk_config_without_translation(fake_engine, tool, args, resource):
    result = await call(tool, args)
    assert "error" not in result
    assert FakeClient.last["api_key"] == "test-key"
    assert FakeClient.last["resource"] == resource
    expected = dict(args)
    if resource not in {"batch", "pipeline"}:
        expected["async_"] = True
    assert FakeClient.last["kwargs"] == expected
    assert "extraction_id" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["extract", "split", "tables", "charts"])
async def test_saved_configs_forward_to_step_sdk(fake_engine, tool):
    result = await call(tool, {"parse_id": "parse-1", "config_id": "config-1"})
    assert result["job_id"] == f"{tool}-1"
    assert FakeClient.last["kwargs"] == {
        "parse_id": "parse-1",
        "config_id": "config-1",
        "async_": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,args",
    [
        ("parse", {"file_url": "https://example.com/a.pdf"}),
        ("extract", {"parse_id": "parse-1"}),
        ("split", {"parse_id": "parse-1"}),
        ("tables", {"parse_id": "parse-1"}),
        ("charts", {"parse_id": "parse-1"}),
        ("parse_batch", {"file_urls": ["https://example.com/a.pdf"]}),
        ("pipeline", {"file_url": "https://example.com/a.pdf"}),
    ],
)
async def test_missing_config_is_rejected_before_submission(fake_engine, tool, args):
    assert "config or config_id" in (await call(tool, args, is_error=True))["error"]
    assert "resource" not in FakeClient.last


@pytest.mark.asyncio
async def test_conflicting_config_is_rejected_before_submission(fake_engine):
    result = await call(
        "parse",
        {"file_url": "https://example.com/a.pdf", "config": PARSE_CONFIG, "config_id": "config-1"},
        is_error=True,
    )
    assert "config or config_id" in result["error"]
    assert "resource" not in FakeClient.last


@pytest.mark.asyncio
async def test_parse_can_defer_first_result_read(fake_engine):
    result = await call(
        "parse",
        {"file_url": "https://example.com/a.pdf", "config": PARSE_CONFIG, "include_result": False},
    )
    assert result["parse_id"] == "parse-1" and "result" not in result
    assert "extraction_id" not in result and "result_reads" not in FakeClient.last
    result = await call("get_job", {"job_id": "parse-1", "include_result": False})
    assert result["status"] == "completed" and "result_reads" not in FakeClient.last


@pytest.mark.asyncio
async def test_timeout_and_failed_step_do_not_read_result(fake_engine):
    FakeClient.timed_out = True
    result = await call("tables", {"parse_id": "parse-1", "config": {}})
    assert result["job_id"] == "tables-1" and result["poll_with"] == "get_job"
    assert "result_reads" not in FakeClient.last
    FakeClient.timed_out = False
    FakeClient.status = "failed"
    result = await call("get_job", {"job_id": "tables-1"}, is_error=True)
    assert result["status"] == "failed" and "result_reads" not in FakeClient.last


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,args",
    [
        ("parse", {"file_url": "https://example.com/a.pdf", "config": PARSE_CONFIG}),
        ("extract", {"parse_id": "parse-1", "config": {"input_schema": SCHEMA}}),
        ("pipeline", {"file_url": "https://example.com/a.pdf", "config_id": "config-1"}),
    ],
)
async def test_async_returns_without_polling(fake_engine, tool, args):
    result = await call(tool, {**args, "async_": True})
    assert result["job_id"] == f"{tool}-1" and result["poll_with"] == "get_job"
    assert "wait_calls" not in FakeClient.last and "result_reads" not in FakeClient.last


@pytest.mark.asyncio
async def test_pipeline_defaults_to_waiting_for_completed_manifest(fake_engine):
    result = await call(
        "pipeline", {"config_id": "config-1", "file_url": "https://example.com/a.pdf"}
    )
    assert result["status"] == "completed" and result["result"]["id"] == "pipeline-1"
    assert FakeClient.last["wait_calls"] == 1 and FakeClient.last["result_reads"] == 1


@pytest.mark.asyncio
async def test_pipeline_inline_timeout_can_be_polled(fake_engine):
    FakeClient.timed_out = True
    FakeClient.status = "processing"
    result = await call(
        "pipeline", {"config_id": "config-1", "file_url": "https://example.com/a.pdf"}
    )
    assert result["status"] == "processing" and result["poll_with"] == "get_job"
    assert "result_reads" not in FakeClient.last
    assert (await call("get_job", {"job_id": "pipeline-1"}))["result"]["id"] == "pipeline-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status", ["queued", "processing", "completed", "failed", "canceled", "expired"]
)
async def test_pipeline_manifest_is_available_at_every_status(fake_engine, status):
    FakeClient.status = status
    result = await call("get_job", {"job_id": "pipeline-1"}, is_error=status == "failed")
    assert result["status"] == status and result["result"]["id"] == "pipeline-1"
    result = await call(
        "get_job", {"job_id": "pipeline-1", "include_result": False}, is_error=status == "failed"
    )
    assert "result" not in result and FakeClient.last["result_reads"] == 1


@pytest.mark.asyncio
async def test_batch_manifest_is_available_while_processing(fake_engine):
    FakeClient.status = "processing"
    result = await call("get_job", {"job_id": "batch-1"})
    assert result["status"] == "processing" and result["result"]["id"] == "batch-1"


@pytest.mark.asyncio
async def test_tool_calls_real_sdk_through_http_transport(monkeypatch):
    requests = []

    def answer(request):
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

    monkeypatch.setenv("PULSE_API_KEY", "test-key")
    monkeypatch.setattr(
        parse_mod,
        "PulseClient",
        lambda key: PulseClient(key, transport=httpx.MockTransport(answer)),
    )
    result = await call("parse", {"file_url": "https://example.com/a.pdf", "config": PARSE_CONFIG})
    assert result["parse_id"] == "parse-1" and "extraction_id" not in result
    assert result["result"]["markdown"] == "hello"
    assert [request.url.path for request in requests] == [
        "/parse",
        "/parse/parse-1",
        "/parse/parse-1/result",
    ]
    assert all(request.headers["pulse-version"] == "2" for request in requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["503", "timeout", "410", "nonretryable-503"])
@pytest.mark.parametrize(
    "tool",
    [
        "parse",
        "extract",
        "split",
        "tables",
        "charts",
        "pipeline",
        "get_job",
        "get_running_pipeline",
        "get_running_batch",
    ],
)
async def test_result_read_errors_keep_job_context(monkeypatch, tool, failure):
    kind = {
        "get_job": "parse",
        "get_running_pipeline": "pipeline",
        "get_running_batch": "batch",
    }.get(tool, tool)
    job_id = f"{kind}-1"
    status = "processing" if tool.startswith("get_running_") else "completed"
    requests = []

    def answer(request):
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(202, json={f"{kind}_id": job_id, "created_at": CREATED})
        if request.url.path.endswith("/result"):
            if failure == "timeout":
                raise httpx.ReadTimeout("simulated read failure", request=request)
            status_code = 410 if failure == "410" else 503
            return httpx.Response(
                status_code,
                json={
                    "type": "https://example.com/problem",
                    "title": "Result read failed",
                    "status": status_code,
                    "code": "RESULT_EXPIRED" if status_code == 410 else "SERVICE_UNAVAILABLE",
                    "retryable": failure == "503",
                },
            )
        job: dict[str, Any] = {f"{kind}_id": job_id, "created_at": CREATED, "status": status}
        if kind == "batch":
            job["summary"] = dict.fromkeys(
                ("queued", "processing", "completed", "failed", "canceled", "expired", "total"), 0
            )
        if kind in {"extract", "split", "tables", "charts"}:
            job["parse_id"] = "parse-source"
        return httpx.Response(200, json=job)

    monkeypatch.setenv("PULSE_API_KEY", "test-key")
    for module in (parse_mod, jobs_mod, batch_mod, extract_mod, split_mod, tables_mod, charts_mod):
        monkeypatch.setattr(
            module,
            "PulseClient",
            lambda key: PulseClient(key, transport=httpx.MockTransport(answer)),
        )
    if tool.startswith("get_"):
        invoked_tool = "get_job"
        args = {"job_id": job_id}
    elif tool in {"parse", "pipeline"}:
        invoked_tool = tool
        args = {"file_url": "https://example.com/a.pdf", "config_id": "config-1"}
    else:
        invoked_tool = tool
        args = {"parse_id": "parse-source", "config_id": "config-1"}
    result = await call(invoked_tool, args, is_error=True)
    assert result["job_id"] == job_id and result[f"{kind}_id"] == job_id
    assert result["status"] == status and result["created_at"] == CREATED
    if kind in {"extract", "split", "tables", "charts"}:
        assert result["parse_id"] == "parse-source"
    assert result["error"] == (
        "The Pulse engine took too long to respond."
        if failure == "timeout"
        else "Result read failed"
    )
    if failure in {"503", "timeout"}:
        assert result["poll_with"] == "get_job"
    else:
        assert "poll_with" not in result
    assert sum(request.method == "POST" for request in requests) == (not tool.startswith("get_"))
    assert sum(request.url.path.endswith("/result") for request in requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("polls_before_failure", [0, 1])
async def test_inline_poll_errors_keep_submitted_id_and_last_status(
    monkeypatch, polls_before_failure
):
    requests = []
    status_reads = 0

    def answer(request):
        nonlocal status_reads
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(202, json={"parse_id": "parse-1", "created_at": CREATED})
        assert not request.url.path.endswith("/result")
        status_reads += 1
        if status_reads <= polls_before_failure:
            return httpx.Response(
                200, json={"parse_id": "parse-1", "created_at": CREATED, "status": "processing"}
            )
        raise httpx.ConnectError("simulated polling failure", request=request)

    monkeypatch.setenv("PULSE_API_KEY", "test-key")
    monkeypatch.setattr(
        parse_mod,
        "PulseClient",
        lambda key: PulseClient(key, transport=httpx.MockTransport(answer)),
    )
    result = await call(
        "parse", {"file_url": "https://example.com/a.pdf", "config": PARSE_CONFIG}, is_error=True
    )
    assert result["parse_id"] == result["job_id"] == "parse-1"
    assert result["created_at"] == CREATED and result["poll_with"] == "get_job"
    if polls_before_failure:
        assert result["status"] == "processing"
    else:
        assert "status" not in result
    assert sum(request.method == "POST" for request in requests) == 1


@pytest.mark.asyncio
async def test_get_job_status_error_keeps_requested_id(monkeypatch):
    def answer(request):
        raise httpx.ConnectError("simulated status failure", request=request)

    monkeypatch.setenv("PULSE_API_KEY", "test-key")
    monkeypatch.setattr(
        jobs_mod, "PulseClient", lambda key: PulseClient(key, transport=httpx.MockTransport(answer))
    )
    result = await call("get_job", {"job_id": "parse-1"}, is_error=True)
    assert result == {
        "job_id": "parse-1",
        "error": "Could not reach the Pulse engine.",
        "poll_with": "get_job",
    }


@pytest.mark.asyncio
async def test_retrying_result_read_does_not_submit_again(monkeypatch):
    requests = []
    result_reads = 0

    def answer(request):
        nonlocal result_reads
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(202, json={"parse_id": "parse-1", "created_at": CREATED})
        if request.url.path.endswith("/result"):
            result_reads += 1
            if result_reads == 1:
                raise httpx.ConnectError("simulated result failure", request=request)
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

    monkeypatch.setenv("PULSE_API_KEY", "test-key")
    for module in (parse_mod, jobs_mod):
        monkeypatch.setattr(
            module,
            "PulseClient",
            lambda key: PulseClient(key, transport=httpx.MockTransport(answer)),
        )
    failed = await call(
        "parse", {"file_url": "https://example.com/a.pdf", "config": PARSE_CONFIG}, is_error=True
    )
    recovered = await call(failed["poll_with"], {"job_id": failed["job_id"]})
    assert recovered["result"]["markdown"] == "hello"
    assert result_reads == 2 and sum(request.method == "POST" for request in requests) == 1


@pytest.mark.asyncio
async def test_running_pipeline_manifest_through_sdk(monkeypatch):
    requests = []

    def answer(request):
        requests.append(request)
        if request.url.path.endswith("/result"):
            return httpx.Response(
                200,
                json={
                    "pipeline_id": "pipeline-1",
                    "step": {
                        "type": "parse",
                        "parse_id": "parse-1",
                        "status": "completed",
                        "created_at": CREATED,
                        "completed_at": CREATED,
                    },
                    "children": [
                        {
                            "type": "extract",
                            "extract_id": "extract-1",
                            "status": "processing",
                            "created_at": CREATED,
                        }
                    ],
                    "usage": {"request": {"pages_processed": 1, "credits_used": 1}},
                    "history": {"file_name": "a.pdf"},
                },
            )
        return httpx.Response(
            200, json={"pipeline_id": "pipeline-1", "created_at": CREATED, "status": "processing"}
        )

    monkeypatch.setenv("PULSE_API_KEY", "test-key")
    monkeypatch.setattr(
        jobs_mod, "PulseClient", lambda key: PulseClient(key, transport=httpx.MockTransport(answer))
    )
    result = await call("get_job", {"job_id": "pipeline-1"})
    assert result["result"]["step"]["parse_id"] == "parse-1"
    assert result["result"]["children"][0]["extract_id"] == "extract-1"
    assert [request.url.path for request in requests] == [
        "/pipeline/pipeline-1",
        "/pipeline/pipeline-1/result",
    ]


@pytest.mark.asyncio
async def test_extract_tool_uses_sdk_structured_extraction(monkeypatch):
    requests = []

    def answer(request):
        requests.append(request)
        return httpx.Response(202, json={"extract_id": "extract-1", "created_at": CREATED})

    monkeypatch.setenv("PULSE_API_KEY", "test-key")
    monkeypatch.setattr(
        extract_mod,
        "PulseClient",
        lambda key: PulseClient(key, transport=httpx.MockTransport(answer)),
    )
    result = await call(
        "extract", {"parse_id": "parse-1", "config": {"input_schema": SCHEMA}, "async_": True}
    )
    assert result["extract_id"] == "extract-1"
    assert len(requests) == 1 and requests[0].url.path == "/extract"
    assert json.loads(requests[0].content) == {
        "parse_id": "parse-1",
        "config": {"input_schema": SCHEMA},
        "async": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("defer_result", [False, True])
async def test_sdk_parse_to_extract_with_first_read_retention(monkeypatch, defer_result):
    consumed = False

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal consumed
        if request.method == "POST" and request.url.path == "/parse":
            return httpx.Response(202, json={"parse_id": "parse-1", "created_at": CREATED})
        if request.url.path == "/parse/parse-1/result":
            consumed = True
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
        if request.method == "POST" and request.url.path == "/extract":
            if consumed:
                return httpx.Response(
                    410,
                    json={
                        "type": "https://example.com/error",
                        "title": "Result expired",
                        "status": 410,
                        "code": "RESULT_EXPIRED",
                        "detail": "The parse result expired",
                        "retryable": False,
                    },
                )
            return httpx.Response(202, json={"extract_id": "extract-1", "created_at": CREATED})
        assert request.url.path == "/parse/parse-1"
        return httpx.Response(
            200, json={"parse_id": "parse-1", "created_at": CREATED, "status": "completed"}
        )

    monkeypatch.setenv("PULSE_API_KEY", "test-key")
    for module in (parse_mod, extract_mod, jobs_mod):
        monkeypatch.setattr(
            module,
            "PulseClient",
            lambda key: PulseClient(key, transport=httpx.MockTransport(answer)),
        )
    parsed = await call(
        "parse",
        {
            "file_url": "https://example.com/a.pdf",
            "config": PARSE_CONFIG,
            "include_result": not defer_result,
        },
    )
    await call("get_job", {"job_id": parsed["parse_id"], "include_result": False})
    extracted = await call(
        "extract",
        {"parse_id": parsed["parse_id"], "config": {"input_schema": SCHEMA}, "async_": True},
        is_error=not defer_result,
    )
    if defer_result:
        assert extracted["extract_id"] == "extract-1"
        assert not consumed
        assert (await call("get_job", {"job_id": parsed["parse_id"]}))["result"][
            "markdown"
        ] == "hello"
        assert consumed
    else:
        assert extracted == {"error": "The parse result expired"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args", [{}, {"file_urls": ["https://example.com/a.pdf"], "folder_url": "s3://bucket/"}]
)
async def test_batch_rejects_conflicting_or_missing_sources(fake_engine, args):
    result = await call("parse_batch", {"config": PARSE_CONFIG, **args}, is_error=True)
    assert "exactly one of file_urls or folder_url" in result["error"]
    assert "resource" not in FakeClient.last


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,config",
    [
        ("extract", {"input_schema": SCHEMA}),
        ("split", {"topics": [{"name": "Invoice"}]}),
        ("tables", {}),
        ("charts", {}),
    ],
)
async def test_sdk_submission_selects_child_id_with_source_id_first(monkeypatch, tool, config):
    requests = []

    def answer(request):
        requests.append(request)
        return httpx.Response(
            202,
            json={
                "parse_id": "parse-source",
                "request_id": "request-1",
                f"{tool}_id": f"{tool}-child",
                "created_at": CREATED,
            },
        )

    monkeypatch.setenv("PULSE_API_KEY", "test-key")
    monkeypatch.setattr(
        {"extract": extract_mod, "split": split_mod, "tables": tables_mod, "charts": charts_mod}[
            tool
        ],
        "PulseClient",
        lambda key: PulseClient(key, transport=httpx.MockTransport(answer)),
    )
    result = await call(tool, {"parse_id": "parse-source", "config": config, "async_": True})
    assert result["job_id"] == f"{tool}-child"
    assert result["parse_id"] == "parse-source"
    assert result["poll_with"] == "get_job"
    assert len(requests) == 1 and requests[0].method == "POST"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["parse", "get_job"])
async def test_parse_keeps_the_full_large_result_with_one_read(monkeypatch, tool):
    reads = []
    elements = [
        {"category": "Text", "id": f"element-{i}", "page": 1, "content": "x" * 2000}
        for i in range(800)
    ]

    def answer(request):
        if request.method == "POST":
            return httpx.Response(202, json={"parse_id": "parse-1", "created_at": CREATED})
        if request.url.path.endswith("/result"):
            reads.append(request)
            assert len(reads) == 1, "a second result read loses first-read-deletion data"
            return httpx.Response(
                200,
                json={
                    "parse_id": "parse-1",
                    "markdown": "m" * 80000,
                    "elements": elements,
                    "usage": {"request": {"pages_processed": 1, "credits_used": 1}},
                    "history": {"file_name": "a.pdf"},
                },
            )
        return httpx.Response(
            200,
            json={
                "parse_id": "parse-1",
                "created_at": CREATED,
                "status": "completed",
            },
        )

    monkeypatch.setenv("PULSE_API_KEY", "test-key")
    for module in (parse_mod, jobs_mod):
        monkeypatch.setattr(
            module,
            "PulseClient",
            lambda key: PulseClient(key, transport=httpx.MockTransport(answer)),
        )
    args: dict[str, Any] = (
        {"file_url": "https://example.com/a.pdf", "config": PARSE_CONFIG}
        if tool == "parse"
        else {"job_id": "parse-1"}
    )
    async with create_connected_server_and_client_session(create_mcp()) as session:
        response = await session.call_tool(tool, args)
    assert not response.isError
    text = next(block.text for block in response.content if isinstance(block, TextContent))
    payload = response.structuredContent or json.loads(text)
    result = payload["result"]
    assert len(reads) == 1
    assert result["markdown"] == "m" * 80000
    assert result["usage"]["request"]["credits_used"] == 1
    assert result["elements"] == elements
    size = len(response.model_dump_json(by_alias=True).encode())
    assert size > 1000000
