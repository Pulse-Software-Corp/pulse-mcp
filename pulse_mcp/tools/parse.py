"""V2 Parse tool, with local file access only on the stdio server."""

from __future__ import annotations

from pathlib import Path

from mcp.server.fastmcp import Context
from mcp.types import ToolAnnotations
from pulse.requests.parse_config import ParseConfigParams

from pulse_mcp.auth import get_caller_api_key
from pulse_mcp.errors import ToolInputError
from pulse_mcp.pulse_client import PulseClient
from pulse_mcp.tools._common import SDKConfig, config_kwargs, submit_and_poll, surface_errors

_PARSE_TITLE = "Parse Document"
_PARSE_ANNOTATIONS = ToolAnnotations(
    title=_PARSE_TITLE, readOnlyHint=False, destructiveHint=False, openWorldHint=False
)

# Validate local files before sending them to V2 Parse.
_UPLOAD_MAX_BYTES = 100 * 1024 * 1024
_UPLOAD_CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".bmp": "image/bmp",
    ".tiff": "image/tiff",
    ".tif": "image/tiff",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
    ".xls": "application/vnd.ms-excel",
    ".xlsb": "application/vnd.ms-excel.sheet.binary.macroEnabled.12",
    ".csv": "text/csv",
    ".html": "text/html",
    ".htm": "text/html",
}


def register(mcp, local_mode: bool = False) -> None:
    if local_mode:

        @mcp.tool(title=_PARSE_TITLE, annotations=_PARSE_ANNOTATIONS)
        @surface_errors
        async def parse(
            file_url: str | None = None,
            file_path: str | None = None,
            config: SDKConfig[ParseConfigParams] | None = None,
            config_id: str | None = None,
            async_: bool = False,
            include_result: bool = True,
            ctx: Context | None = None,
        ) -> dict:
            """Parse a URL or local file into Markdown and elements.

            Supply exactly one of file_url or file_path and one of config or
            config_id. config follows the V2 SDK, e.g. {"model": "ultra-2"}.
            file_path must be a real path on this machine, up to 100 MB; files
            dragged or attached to a chat are not accessible here.
            async_=true returns immediately; otherwise poll within the inline
            budget. Before chaining downstream steps, set include_result=false:
            some organizations delete the parse result on first read.
            """
            return await _parse(file_url, file_path, config, config_id, async_, include_result, ctx)

    else:

        @mcp.tool(title=_PARSE_TITLE, annotations=_PARSE_ANNOTATIONS)
        @surface_errors
        async def parse(
            file_url: str,
            config: SDKConfig[ParseConfigParams] | None = None,
            config_id: str | None = None,
            async_: bool = False,
            include_result: bool = True,
            ctx: Context | None = None,
        ) -> dict:
            """Parse a document URL into Markdown and elements.

            Supply file_url and exactly one of config or config_id. config follows
            the V2 SDK, e.g. {"model": "ultra-2", "page_range": "1-3"}.
            Use the returned parse_id with extract, split, tables or charts.
            async_=true returns immediately; otherwise poll within the inline
            budget. Before chaining downstream steps, set include_result=false:
            some organizations delete the parse result on first read.
            """
            if not file_url:
                raise ToolInputError("Provide file_url: a public or presigned document URL.")
            return await _parse(file_url, None, config, config_id, async_, include_result, ctx)


def _validate_local_file(file_path: str):
    """Resolve and validate a local path before upload.

    Returns ``(error_dict, None)`` on rejection, else ``(None, (path, content_type))``.
    """
    path = Path(file_path).expanduser()
    if not path.is_file():
        return {"error": f"file_path is not an existing regular file: {path}"}, None

    ext = path.suffix.lower()
    if ext not in _UPLOAD_CONTENT_TYPES:
        allowed = ", ".join(sorted(e.lstrip(".") for e in _UPLOAD_CONTENT_TYPES))
        return {"error": f"Unsupported file type '{ext or path.name}'. Allowed: {allowed}."}, None

    size = path.stat().st_size
    if size > _UPLOAD_MAX_BYTES:
        return {
            "error": (
                f"File exceeds the 100 MB upload limit ({size / (1024 * 1024):.1f} MB): {path}"
            )
        }, None

    return None, (path, _UPLOAD_CONTENT_TYPES[ext])


async def _parse(
    file_url: str | None,
    file_path: str | None,
    config: ParseConfigParams | None,
    config_id: str | None,
    async_: bool,
    include_result: bool,
    ctx: Context | None,
) -> dict:
    if bool(file_url) == bool(file_path):
        raise ToolInputError(
            "Provide exactly one of file_url or file_path. Files dragged or attached to a chat are not accessible here."
        )
    kwargs = config_kwargs(config, config_id)
    if file_path:
        error, resolved = _validate_local_file(file_path)
        if error is not None:
            raise ToolInputError(error["error"])
        path, content_type = resolved
        kwargs["file"] = (path.name, path.read_bytes(), content_type)
    else:
        kwargs["file_url"] = file_url
    async with PulseClient(get_caller_api_key()) as client:
        submit = await client.run("parse", async_=True, **kwargs)
        return await submit_and_poll(
            client,
            submit,
            ctx=ctx,
            label="parse",
            async_=async_,
            include_result=include_result,
        )
