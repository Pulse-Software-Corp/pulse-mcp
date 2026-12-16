"""FastMCP instance construction, shared by both entrypoints.

``create_mcp`` builds the FastMCP instance and registers the tools for:

- the hosted Streamable HTTP gateway (``pulse_mcp.server``, ``local_mode=False``):
  stateless HTTP with DNS-rebinding transport security, and
- the local stdio server (``pulse_mcp.cli``, ``local_mode=True``): no HTTP
  transport, so no transport-security or streamable-path configuration is built.

Settings are read inside ``create_mcp`` so both entrypoints share the same
configuration. The local path does not create an HTTP transport.
"""

from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import Icon

from pulse_mcp.config import get_settings
from pulse_mcp.sdk_compat import reject_v1_sdk
from pulse_mcp.tools import register_all

# Connector logo, advertised via serverInfo.icons (rendered by clients that support
# MCP icons).
_ICON = Icon(
    src="https://cdn.prod.website-files.com/68ff46c99346a36ccb102ad6/6902a4f31e376f85b7008cb1_02bb26c97cd5a2700c6d6b8af5e81890_Logo%282%29.svg",
    mimeType="image/svg+xml",
    sizes=["any"],
)

_WORKFLOW_INSTRUCTIONS = (
    "Before chaining a parse to extract, split, tables or charts, use "
    "parse(include_result=false) and poll with get_job(include_result=false). "
    "Read the parse result only after dependent steps finish: some organizations "
    "delete results on first read. "
    "If an error includes job_id and poll_with=get_job, retry get_job with that ID "
    "instead of submitting the job again. "
    "To compare configs on your own documents, create a dataset (eval_dataset_create) and "
    "an eval on it (eval_create), start one eval_run per config, then read each run's "
    "overall score with eval_get on the eval_id. When an eval tool returns poll_with, "
    "continue with the tool it names instead of sending the call again: eval_get for a "
    "run, eval_list for an eval or a dataset whose creation got no answer. Where results "
    "are deleted on first read, poll a run with eval_get(include_result=false) and read it "
    "once with eval_get(include_documents=true). "
)
_HOSTED_AUTH_INSTRUCTIONS = (
    "Authenticate by sending your Pulse API key as an 'x-api-key' header (or "
    "'Authorization: Bearer <key>')."
)
_LOCAL_AUTH_INSTRUCTIONS = "Authenticated with the PULSE_API_KEY from the server's environment."


def create_mcp(local_mode: bool = False) -> FastMCP:
    """Build the FastMCP instance and register all tools.

    ``local_mode=True`` is the stdio path: same tools, no HTTP transport concerns,
    plus local-only affordances gated at registration time (parse's ``file_path``).
    """
    reject_v1_sdk()
    common: dict[str, Any] = dict(
        name="Pulse",
        instructions=(
            "Document-extraction tools powered by Pulse (runpulse.com). "
            + _WORKFLOW_INSTRUCTIONS
            + (_LOCAL_AUTH_INSTRUCTIONS if local_mode else _HOSTED_AUTH_INSTRUCTIONS)
        ),
        website_url="https://runpulse.com",
        icons=[_ICON],
    )

    if local_mode:
        mcp = FastMCP(**common)
    else:
        settings = get_settings()
        # DNS-rebinding protection, on by default. Allow localhost plus the public
        # host(s) in MCP_ALLOWED_HOSTS (e.g. mcp.runpulse.com); any other Host gets
        # 421. Origins reuse the CORS allowlist.
        # MCP_DNS_REBINDING_PROTECTION=false opts out.
        localhost_hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
        localhost_origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
        transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=settings.dns_rebinding_protection,
            allowed_hosts=localhost_hosts + settings.allowed_hosts_list,
            allowed_origins=localhost_origins + settings.cors_origins_list,
        )

        # stateless_http + json_response => no per-session state, so any server process
        # can answer any request.
        mcp = FastMCP(
            **common,
            stateless_http=True,
            json_response=True,
            streamable_http_path=settings.streamable_path,
            transport_security=transport_security,
        )

    register_all(mcp, local_mode=local_mode)
    return mcp
