"""Shared error and asynchronous job handling for MCP tools."""

from __future__ import annotations

import functools
import logging
from typing import Annotated, Any, TypeVar

import pydantic_core
from mcp.server.fastmcp import Context
from mcp.types import CallToolResult, TextContent
from pydantic import ValidatorFunctionWrapHandler, WrapValidator

from pulse_mcp.errors import PulseEngineError, PulseError
from pulse_mcp.status import is_failed

logger = logging.getLogger(__name__)

ConfigT = TypeVar("ConfigT")


def _keep_config_fields(value: Any, handler: ValidatorFunctionWrapHandler) -> Any:
    """Validate SDK fields, retaining extras at every depth for engine validation."""
    handler(value)
    return value


SDKConfig = Annotated[ConfigT, WrapValidator(_keep_config_fields)]


def _dict_text(payload: dict[str, Any]) -> str:
    """The text FastMCP sends for a tool that returns ``payload``. A failed call's text keeps
    those bytes, so a client that parses it as JSON without reading ``isError`` still can."""
    return pydantic_core.to_json(payload, fallback=str, indent=2).decode()


def _failed_call(payload: dict[str, Any]) -> CallToolResult:
    """``payload`` as a failed tool call: the same text and, as structured content, the dict."""
    return CallToolResult(
        content=[TextContent(type="text", text=_dict_text(payload))],
        structuredContent=payload,
        isError=True,
    )


def tool_error(message: str) -> CallToolResult:
    """A failed tool call: flagged ``isError`` so clients and agents branch on it, with
    ``{"error": message}`` as both the text (as JSON) and the structured content."""
    return _failed_call({"error": message})


def surface_errors(fn=None, *, poll_with: str = "get_job"):
    """Return engine/auth/argument errors as an ``isError`` tool result instead of raising.

    ``PulseError`` messages are written for the agent (``PulseEngineError.agent_message``),
    but a RAISED tool exception is wrapped or masked by FastMCP — and the wording varies by
    SDK version (some turn every failure into the opaque "Error occurred during tool
    execution"). A RETURNED ``CallToolResult`` is passed through untouched, so
    the real message reaches the agent on any version, still flagged as a failure.
    A job the engine reports ``failed`` is returned whole, flagged the same way.
    Unexpected (non-``PulseError``) exceptions are logged and returned as a safe generic
    message rather than leaking a raw traceback. ``functools.wraps`` preserves the signature
    so FastMCP still derives the same input schema. A retryable error about a job names
    ``poll_with``, the tool that reads it again: ``@surface_errors(poll_with="eval_get")``.
    """
    if fn is None:
        return functools.partial(surface_errors, poll_with=poll_with)

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            result = await fn(*args, **kwargs)
        except PulseEngineError as exc:
            if exc.job is None:
                return tool_error(str(exc))
            payload = {**exc.job, "error": str(exc)}
            if exc.retryable:
                payload["poll_with"] = poll_with
            return _failed_call(payload)
        except PulseError as exc:
            return tool_error(str(exc))
        except Exception:
            logger.exception("Unexpected error in tool %s", getattr(fn, "__name__", "?"))
            return tool_error(
                "Pulse encountered an unexpected error. If this persists, contact Pulse support."
            )
        if isinstance(result, dict) and is_failed(result.get("status")):
            return _failed_call(result)
        return result

    return wrapper


def config_kwargs(config: object | None, config_id: str | None) -> dict[str, Any]:
    """Forward the same config choice required by the V2 API."""
    if (config is None) == (config_id is None):
        raise PulseError("Provide exactly one of config or config_id.")
    return {"config": config} if config is not None else {"config_id": config_id}


def make_progress_callback(ctx: Context | None, label: str):
    if ctx is None:
        return None
    polls = 0

    async def on_progress(status: str, _job: dict) -> None:
        nonlocal polls
        polls += 1
        await ctx.report_progress(progress=float(polls), total=None, message=f"{label} {status}")

    return on_progress


async def finalize_result(client, job_id: str, job: dict) -> dict:
    """Read completed results; batch and pipeline manifests are always available."""
    job = {**job, "job_id": job_id}
    if job.get("status") == "completed" or job_id.startswith(("batch-", "pipeline-")):
        try:
            job["result"] = await client.get_result(job_id)
        except PulseEngineError as exc:
            exc.attach_job(job)
            raise
    return job


async def submit_and_poll(
    client,
    submit_result: dict,
    *,
    ctx: Context | None = None,
    label: str = "job",
    include_result: bool = True,
    async_: bool = False,
) -> dict:
    """Poll a V2 job within the inline budget and read its result once complete."""
    job_id = next((value for key, value in submit_result.items() if key.endswith("_id")), None)
    if not job_id:
        return submit_result
    if async_:
        return {**submit_result, "job_id": job_id, "poll_with": "get_job"}
    try:
        job, timed_out = await client.wait_for_job(
            job_id,
            on_progress=make_progress_callback(ctx, label),
        )
    except PulseEngineError as exc:
        exc.attach_job({**submit_result, "job_id": job_id})
        raise
    if timed_out:
        return {**job, "job_id": job_id, "poll_with": "get_job"}
    if not include_result:
        return {**job, "job_id": job_id}
    return await finalize_result(client, job_id, job)
