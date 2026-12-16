"""V2 Split tool."""

from __future__ import annotations

from mcp.server.fastmcp import Context
from mcp.types import ToolAnnotations
from pulse.requests.split_config import SplitConfigParams

from pulse_mcp.auth import get_caller_api_key
from pulse_mcp.pulse_client import PulseClient
from pulse_mcp.tools._common import SDKConfig, config_kwargs, submit_and_poll, surface_errors


def register(mcp) -> None:
    @mcp.tool(
        title="Split Document",
        annotations=ToolAnnotations(
            title="Split Document", readOnlyHint=False, destructiveHint=False, openWorldHint=False
        ),
    )
    @surface_errors
    async def split(
        parse_id: str,
        config: SDKConfig[SplitConfigParams] | None = None,
        config_id: str | None = None,
        async_: bool = False,
        ctx: Context | None = None,
    ) -> dict:
        """Find topic pages in a completed parse. Supply config.topics, a list of name and optional description objects.

        Supply exactly one of config or config_id, using the V2 SDK's fields.
        async_=true returns immediately; otherwise poll within the inline budget.
        """
        kwargs = config_kwargs(config, config_id)
        async with PulseClient(get_caller_api_key()) as client:
            submit = await client.run("split", parse_id=parse_id, async_=True, **kwargs)
            return await submit_and_poll(client, submit, ctx=ctx, label="split", async_=async_)
