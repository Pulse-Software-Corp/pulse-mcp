"""V2 Charts tool."""

from __future__ import annotations

from mcp.server.fastmcp import Context
from mcp.types import ToolAnnotations
from pulse.requests.charts_config import ChartsConfigParams

from pulse_mcp.auth import get_caller_api_key
from pulse_mcp.pulse_client import PulseClient
from pulse_mcp.tools._common import SDKConfig, config_kwargs, submit_and_poll, surface_errors


def register(mcp) -> None:
    @mcp.tool(
        title="Extract Charts",
        annotations=ToolAnnotations(
            title="Extract Charts", readOnlyHint=False, destructiveHint=False, openWorldHint=False
        ),
    )
    @surface_errors
    async def charts(
        parse_id: str,
        config: SDKConfig[ChartsConfigParams] | None = None,
        config_id: str | None = None,
        async_: bool = False,
        ctx: Context | None = None,
    ) -> dict:
        """Read charts from a completed parse. config controls page_range, data_points, export_formats and enhancements.zoom. Exports contain base64 data.

        Supply exactly one of config or config_id, using the V2 SDK's fields.
        async_=true returns immediately; otherwise poll within the inline budget.
        """
        kwargs = config_kwargs(config, config_id)
        async with PulseClient(get_caller_api_key()) as client:
            submit = await client.run("charts", parse_id=parse_id, async_=True, **kwargs)
            return await submit_and_poll(client, submit, ctx=ctx, label="charts", async_=async_)
