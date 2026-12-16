"""Job-management tool: ``get_job`` (poll any async job by id)."""

from __future__ import annotations

from mcp.types import ToolAnnotations

from pulse_mcp.auth import get_caller_api_key
from pulse_mcp.pulse_client import PulseClient
from pulse_mcp.tools._common import finalize_result, surface_errors


def register(mcp) -> None:
    @mcp.tool(
        title="Get Job Status & Result",
        annotations=ToolAnnotations(
            title="Get Job Status & Result",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    @surface_errors
    async def get_job(job_id: str, include_result: bool = True) -> dict:
        """Read a V2 job status and its completed result, or a batch or pipeline manifest.

        Args:
            job_id: V2 job ID returned by a tool.
            include_result: Set false to read status without reading the result.
        """
        async with PulseClient(get_caller_api_key()) as client:
            job = await client.get_job(job_id)
            if not include_result:
                return {**job, "job_id": job_id}
            return await finalize_result(client, job_id, job)
