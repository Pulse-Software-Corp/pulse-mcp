"""Error translation for the V2 SDK and MCP tools."""

import json

import pytest

from pulse_mcp.errors import MissingApiKeyError, PulseEngineError
from pulse_mcp.tools._common import surface_errors


def test_missing_api_key_message():
    assert "Missing Pulse API key" in str(MissingApiKeyError())
    assert "x-api-key" in str(MissingApiKeyError())


def test_v2_problem_preserves_detail_and_field_errors():
    fields = [{"field": "page_range", "issue": "Out of bounds"}]
    error = PulseEngineError.from_response(
        400,
        {
            "code": "PAGE_RANGE_INVALID",
            "title": "Invalid page range",
            "detail": "Page 7 does not exist",
            "errors": fields,
        },
    )
    assert error.status_code == 400 and error.code == "PAGE_RANGE_INVALID"
    assert str(error) == "Page 7 does not exist" and error.details == fields


def test_v2_problem_without_detail_keeps_title_and_code():
    error = PulseEngineError.from_response(
        401, {"code": "API_KEY_INACTIVE", "title": "API key is inactive"}
    )
    assert error.code == "API_KEY_INACTIVE" and str(error) == "API key is inactive"


@pytest.mark.parametrize(
    "status,title",
    [
        (402, "Not enough credits"),
        (403, "Organization suspended"),
        (429, "Concurrent job limit reached"),
    ],
)
def test_problem_reason_is_not_replaced_by_generic_status(status, title):
    error = PulseEngineError.from_response(status, {"title": title})
    assert str(error) == title


@pytest.mark.parametrize(
    "status,needle",
    [
        (401, "authentication failed"),
        (402, "Payment required"),
        (403, "Insufficient permissions"),
        (429, "rate limit"),
        (500, "HTTP 500"),
    ],
)
def test_non_problem_response_has_useful_fallback(status, needle):
    assert needle in str(PulseEngineError.from_response(status, None))


def test_raw_upstream_text_is_bounded():
    assert str(PulseEngineError.from_response(502, "x" * 600)) == "x" * 500


# --- surface_errors decorator (returns an isError result instead of raising) ----


@pytest.mark.asyncio
async def test_surface_errors_returns_engine_message_flagged_as_an_error():
    """A raised PulseEngineError becomes a returned isError result carrying the
    agent message, so FastMCP never wraps or masks it and no client reads a
    failure as a success."""

    @surface_errors
    async def tool():
        raise PulseEngineError(status_code=402, code="CREDIT_LIMIT_EXCEEDED")

    result = await tool()
    message = PulseEngineError(status_code=402, code="CREDIT_LIMIT_EXCEEDED").agent_message()
    assert result.isError is True
    assert result.structuredContent == {"error": message}
    assert json.loads(result.content[0].text) == {"error": message}


@pytest.mark.asyncio
async def test_surface_errors_flags_an_engine_auth_refusal():
    @surface_errors
    async def tool():
        raise PulseEngineError(status_code=401, code="CREDENTIALS_INVALID")

    result = await tool()
    assert result.isError is True
    # Byte for byte what the tool sent before isError: FastMCP's JSON for {"error": ...}.
    assert (
        result.content[0].text
        == '{\n  "error": "Pulse authentication failed: missing or invalid API key."\n}'
    )


@pytest.mark.asyncio
async def test_surface_errors_masks_unexpected_exception():
    """Unexpected (non-PulseError) exceptions return a safe generic message, not a
    raw traceback string."""

    @surface_errors
    async def tool():
        raise KeyError("internal detail")

    result = await tool()
    assert result.isError is True
    assert result.structuredContent["error"].startswith("Pulse encountered an unexpected error")
    assert "internal detail" not in result.content[0].text


@pytest.mark.asyncio
async def test_surface_errors_flags_a_failed_job_and_keeps_its_body():
    job = {"job_id": "j", "status": "failed", "error": "bad page"}

    @surface_errors
    async def tool():
        return job

    result = await tool()
    assert result.isError is True
    assert result.structuredContent == job
    assert json.loads(result.content[0].text) == job


@pytest.mark.asyncio
async def test_surface_errors_passes_through_success():
    @surface_errors
    async def tool():
        return {"ok": True}

    assert await tool() == {"ok": True}
