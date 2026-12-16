"""V2 batch parsing and pipelines."""

from __future__ import annotations

from mcp.server.fastmcp import Context
from mcp.types import ToolAnnotations
from pulse.requests.parse_config import ParseConfigParams
from pulse.requests.pipeline_config import PipelineConfigParams

from pulse_mcp.auth import get_caller_api_key
from pulse_mcp.errors import ToolInputError
from pulse_mcp.pulse_client import PulseClient
from pulse_mcp.tools._common import SDKConfig, config_kwargs, submit_and_poll, surface_errors


def register(mcp) -> None:
    @mcp.tool(
        title="Parse Batch",
        annotations=ToolAnnotations(
            title="Parse Batch", readOnlyHint=False, destructiveHint=False, openWorldHint=False
        ),
    )
    @surface_errors
    async def parse_batch(
        file_urls: list[str] | None = None,
        folder_url: str | None = None,
        max_depth: int | None = None,
        config: SDKConfig[ParseConfigParams] | None = None,
        config_id: str | None = None,
    ) -> dict:
        """Parse up to 1,000 documents with one V2 parse config.

        Supply file_urls or a public folder_url and exactly one of config or
        config_id. max_depth limits folder traversal. Batches always return
        immediately; get_job reads their status and manifest of ended parses.
        """
        if bool(file_urls) == bool(folder_url):
            raise ToolInputError("Provide exactly one of file_urls or folder_url.")
        kwargs = config_kwargs(config, config_id)
        if file_urls:
            kwargs["file_urls"] = file_urls
        else:
            kwargs["folder_url"] = folder_url
        if max_depth is not None:
            kwargs["max_depth"] = max_depth
        async with PulseClient(get_caller_api_key()) as client:
            result = await client.run("batch", **kwargs)
            return {**result, "job_id": result["batch_id"], "poll_with": "get_job"}

    @mcp.tool(
        title="Run Pipeline",
        annotations=ToolAnnotations(
            title="Run Pipeline", readOnlyHint=False, destructiveHint=False, openWorldHint=False
        ),
    )
    @surface_errors
    async def pipeline(
        file_url: str,
        config: SDKConfig[PipelineConfigParams] | None = None,
        config_id: str | None = None,
        async_: bool = False,
        ctx: Context | None = None,
    ) -> dict:
        """Run a V2 pipeline from its inline config or saved config_id.

        config.step is a parse; config.children lists extract, split, tables or
        charts steps. async_=true returns immediately; otherwise poll within
        the inline budget. get_job exposes each step's ID and progress, and
        each completed step's output is read with get_job using its own ID.
        """
        kwargs = config_kwargs(config, config_id)
        async with PulseClient(get_caller_api_key()) as client:
            result = await client.run("pipeline", file_url=file_url, **kwargs)
            return await submit_and_poll(client, result, ctx=ctx, label="pipeline", async_=async_)
