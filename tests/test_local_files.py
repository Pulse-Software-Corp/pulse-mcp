"""Test local file validation and the hosted MCP tool surface."""

import json

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

import pulse_mcp.tools.parse as parse_mod
from pulse_mcp.instance import create_mcp

_TOOLS = {
    "parse",
    "extract",
    "split",
    "tables",
    "charts",
    "parse_batch",
    "pipeline",
    "get_job",
    "eval_list",
    "eval_get",
    "eval_dataset_create",
    "eval_create",
    "eval_run",
    "eval_cancel",
}


def _payload(res) -> dict:
    if getattr(res, "structuredContent", None) is not None:
        return res.structuredContent
    for block in res.content:
        text = getattr(block, "text", None)
        if text:
            return json.loads(text)
    raise AssertionError("no payload in tool result")


class FakeClient:
    """Stand-in for PulseClient: records upload/submit calls, returns canned data."""

    last: dict = {}

    def __init__(self, api_key, **kwargs):
        FakeClient.last["api_key"] = api_key

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def run(self, resource, **kwargs):
        FakeClient.last["resource"] = resource
        FakeClient.last["parse_payload"] = kwargs
        return {"parse_id": "parse-1"}

    async def wait_for_job(self, job_id, **kwargs):
        return {"parse_id": job_id, "status": "completed"}, False

    async def get_result(self, job_id):
        return {"markdown": "hello"}


@pytest.fixture
def fake_engine(monkeypatch):
    monkeypatch.setenv("PULSE_API_KEY", "test-key")
    monkeypatch.setattr(parse_mod, "PulseClient", FakeClient)
    FakeClient.last = {}
    yield


async def _call_local_parse(args: dict):
    local_mcp = create_mcp(local_mode=True)
    async with create_connected_server_and_client_session(local_mcp) as client:
        return await client.call_tool("parse", {"config": {"model": "ultra-2"}, **args})


@pytest.mark.asyncio
async def test_hosted_surface_uses_v2_names_and_sdk_config():
    tools = {tool.name: tool for tool in await create_mcp().list_tools()}
    assert set(tools) == _TOOLS
    properties = tools["parse"].inputSchema["properties"]
    assert set(properties) == {"file_url", "config", "config_id", "async_", "include_result"}
    config = tools["parse"].inputSchema["$defs"]["ParseConfigParams"]
    assert config["required"] == ["model"]
    assert {"page_range", "enhancements", "extensions"} <= set(config["properties"])
    for name in ("extract", "split", "tables", "charts"):
        assert set(tools[name].inputSchema["properties"]) == {
            "parse_id",
            "config",
            "config_id",
            "async_",
        }
        assert tools[name].inputSchema["required"] == ["parse_id"]


@pytest.mark.asyncio
async def test_all_tools_meet_directory_annotation_requirements():
    """Claude connector directory: every tool must carry a title and the applicable
    readOnlyHint/destructiveHint. Both modes, since local serves the same tools."""
    for local_mode in (False, True):
        for t in await create_mcp(local_mode=local_mode).list_tools():
            assert t.title, f"{t.name}: missing title (local_mode={local_mode})"
            a = t.annotations
            assert a is not None, f"{t.name}: missing annotations"
            assert a.readOnlyHint is not None, f"{t.name}: missing readOnlyHint"
            assert a.destructiveHint is not None, f"{t.name}: missing destructiveHint"


@pytest.mark.asyncio
async def test_local_parse_supports_either_url_or_file_path():
    local_tools = await create_mcp(local_mode=True).list_tools()
    local_schema = next(t for t in local_tools if t.name == "parse").inputSchema
    hosted_tools = await create_mcp(local_mode=False).list_tools()
    snapshot = next(t for t in hosted_tools if t.name == "parse").inputSchema

    local_props = dict(local_schema["properties"])
    assert "file_path" in local_props
    local_props.pop("file_path")
    local_props.pop("file_url")
    hosted_props = dict(snapshot["properties"])
    hosted_props.pop("file_url")
    assert local_props == hosted_props
    assert local_schema.get("required", []) == []
    assert snapshot["required"] == ["file_url"]


# --- file_path happy path ----------------------------------------------------


@pytest.mark.asyncio
async def test_file_path_uploads_directly_to_parse(fake_engine, tmp_path):
    doc = tmp_path / "report.pdf"
    doc.write_bytes(b"%PDF-1.4 fake content")

    res = await _call_local_parse({"file_path": str(doc)})

    assert res.isError is False
    assert _payload(res)["status"] == "completed"
    payload = FakeClient.last["parse_payload"]
    assert FakeClient.last["resource"] == "parse"
    assert payload["file"] == ("report.pdf", b"%PDF-1.4 fake content", "application/pdf")
    assert payload["async_"] is True


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_engine")
async def test_parse_forwards_sdk_config(tmp_path):
    doc = tmp_path / "report.pdf"
    doc.write_bytes(b"%PDF-1.4 fake content")

    res = await _call_local_parse(
        {
            "file_path": str(doc),
            "config": {"model": "ultra-2", "extensions": {"document_metadata": True}},
        }
    )

    assert res.isError is False
    assert FakeClient.last["parse_payload"]["config"]["extensions"] == {"document_metadata": True}


# --- client-side rejects (no engine round trip) --------------------------------


@pytest.mark.asyncio
async def test_file_path_missing_file_rejected(fake_engine, tmp_path):
    res = await _call_local_parse({"file_path": str(tmp_path / "nope.pdf")})
    assert res.isError
    assert "not an existing regular file" in _payload(res)["error"]
    assert "parse_payload" not in FakeClient.last


@pytest.mark.asyncio
async def test_file_path_disallowed_extension_rejected(fake_engine, tmp_path):
    exe = tmp_path / "tool.exe"
    exe.write_bytes(b"MZ")
    res = await _call_local_parse({"file_path": str(exe)})
    assert res.isError
    assert "Unsupported file type '.exe'" in _payload(res)["error"]
    assert "parse_payload" not in FakeClient.last


@pytest.mark.asyncio
async def test_file_path_oversize_rejected(fake_engine, tmp_path):
    doc = tmp_path / "big.pdf"
    with doc.open("wb") as stream:
        stream.truncate(100 * 1024 * 1024 + 1)
    res = await _call_local_parse({"file_path": str(doc)})
    assert res.isError
    assert "100 MB upload limit" in _payload(res)["error"]
    assert "parse_payload" not in FakeClient.last


@pytest.mark.asyncio
async def test_both_inputs_rejected(fake_engine, tmp_path):
    doc = tmp_path / "doc.pdf"
    doc.write_bytes(b"%PDF")
    res = await _call_local_parse(
        {"file_path": str(doc), "file_url": "https://example.com/doc.pdf"}
    )
    assert res.isError
    assert "exactly one of file_url or file_path" in _payload(res)["error"]


@pytest.mark.asyncio
async def test_neither_input_rejected(fake_engine):
    res = await _call_local_parse({})
    err = _payload(res)["error"]
    # Names both inputs and steers the model off chat-dropped files (no path here).
    assert "file_url" in err and "file_path" in err
    assert "dragged or attached" in err


@pytest.mark.asyncio
async def test_empty_file_path_with_url_submits_url(fake_engine):
    """file_path="" means absent everywhere — the URL submits, no local-file handling."""
    res = await _call_local_parse({"file_url": "https://example.com/doc.pdf", "file_path": ""})
    assert res.isError is False
    assert _payload(res)["status"] == "completed"
    assert "file" not in FakeClient.last["parse_payload"]
    assert FakeClient.last["parse_payload"]["file_url"] == "https://example.com/doc.pdf"


@pytest.mark.parametrize("size", [50 * 1024 * 1024 + 1, 100 * 1024 * 1024])
def test_local_file_guard_accepts_v2_upload_sizes(tmp_path, size):
    doc = tmp_path / "large.pdf"
    with doc.open("wb") as stream:
        stream.truncate(size)
    error, resolved = parse_mod._validate_local_file(str(doc))
    assert error is None and resolved == (doc, "application/pdf")


@pytest.mark.asyncio
async def test_hosted_parse_missing_url_never_suggests_local_path(fake_engine):
    async with create_connected_server_and_client_session(create_mcp()) as client:
        result = await client.call_tool("parse", {"config": {"model": "ultra-2"}})
    assert result.isError
    text = " ".join(getattr(block, "text", "") for block in result.content)
    assert "file_url" in text and "file_path" not in text
    assert "parse_payload" not in FakeClient.last


@pytest.mark.asyncio
async def test_hosted_parse_empty_url_never_suggests_local_path(fake_engine):
    async with create_connected_server_and_client_session(create_mcp()) as client:
        result = await client.call_tool("parse", {"file_url": "", "config": {"model": "ultra-2"}})
    error = _payload(result)["error"]
    assert "file_url" in error and "file_path" not in error
    assert "parse_payload" not in FakeClient.last
