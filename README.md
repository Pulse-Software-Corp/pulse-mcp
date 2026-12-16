# pulse-mcp

[Pulse](https://runpulse.com)'s document-extraction API as an
[MCP](https://modelcontextprotocol.io) server — turn PDFs, Office documents, images,
and spreadsheets into clean markdown, structured JSON, and tables from Claude Desktop,
Cursor, or any MCP client.

Version `0.3.0` uses API V2 through the `pulse-ai` SDK, independently of your
organization's default API version, and adds the eval tools. It includes browser
login from `0.1.4`.
For V1 tools and extraction IDs, pin `pulse-mcp==0.1.4`.

## Quickstart

You need a Pulse API key (from the [Pulse dashboard](https://runpulse.com)). Add to
your MCP client config (Claude Desktop, Cursor, …):

```json
{
  "mcpServers": {
    "pulse": {
      "command": "uvx",
      "args": ["pulse-mcp==0.3.0"],
      "env": { "PULSE_API_KEY": "<your-pulse-api-key>" }
    }
  }
}
```

## Browser login (0.1.4+)

Save credentials through browser sign-in before connecting an MCP client:

```bash
uvx pulse-mcp==0.3.0 --login
```

This opens Pulse sign-in, waits for approval, creates a key for this device,
saves it to `~/.pulse/mcp.toml` with owner-only permissions, and exits. Start
the MCP normally afterward. CLI login/logout uses a separate credential store.

`PULSE_API_KEY` takes precedence over `~/.pulse/mcp.toml`. MCP does not read the
CLI's `config.toml`. Login preserves comments and symlinks in `mcp.toml` and
leaves the CLI config untouched.

A key acts as the person who created it. Give an agent a key [limited to what it needs](https://docs.runpulse.com/v2/authentication#limit-a-key): `jobs:run` covers the document tools and `evals:write` covers the eval tools. A tool the key has no permission for answers with the permission it lacks.

`PULSE_PLATFORM_URL` overrides the sign-in service's address.
HTTPS is required except for `localhost`, `127.0.0.1`, and `::1`.

For Codex Desktop, configure `~/.codex/config.toml`:

```toml
[mcp_servers.pulse]
command = "uvx"
args = ["pulse-mcp==0.3.0"]

[mcp_servers.pulse.env]
PULSE_API_KEY = "<your-pulse-api-key>"
```

After browser login, omit the `env` section to use the saved credential.
Restart the MCP connection and start a new local Codex chat after changes.

When a login key expires, run `--login` again and restart the MCP connection.
Every login creates a new key; MCP does not revoke or delete previous
keys. Delete unused keys from **API Keys** in Pulse.

## Tools

| Tool | What it does |
|---|---|
| `parse` | Parse a document into Markdown and elements. |
| `extract` | Fill a JSON Schema from a completed parse, with citations. |
| `split` | Find topic page ranges in a completed parse. |
| `tables` | Return merged tables as HTML, Markdown or JSON. |
| `charts` | Reconstruct chart data and return base64-encoded exports. |
| `parse_batch` | Parse a list of URLs or a public cloud folder. |
| `pipeline` | Run inline steps or a saved V2 pipeline config. |
| `get_job` | Read a V2 job's status and result, or its batch/pipeline manifest. |
| `eval_list` | List evals or eval datasets, 50 to a page. |
| `eval_get` | Read a dataset, an eval with its newest runs, or a run and its scores. |
| `eval_dataset_create` | Create an eval dataset from document and ground-truth links. |
| `eval_create` | Create an eval on a dataset, with optional weights. |
| `eval_run` | Run an eval with one config and return its scores. |
| `eval_cancel` | Cancel a run that hasn't ended. |

`parse` accepts a document URL, or a real `file_path` on the local stdio server.
Local files are limited to 100 MB and are uploaded by the server itself.

Tools use the Python `pulse-ai` SDK and its config types. Supply exactly one of
`config` or `config_id`; for example, Parse takes `config={"model":"ultra-2"}`.

Job-starting tools submit asynchronously and poll within a time budget. Set
`async_=true` to return immediately, using the Python SDK's spelling of `async`.
`parse_batch` always returns immediately. Use `get_job(job_id=...)` to continue
polling a document job. Pipeline manifests expose step IDs and progress while the
pipeline runs; read each completed step's output with `get_job` using its ID.
An eval run is not a job: `eval_run` returns a `run_id` with `poll_with: "eval_get"`,
and `get_job` doesn't read it. Continue with `eval_get` on that `run_id`.

`parse` and `get_job` return the complete V2 result, including Markdown and layout
elements. Large results can exceed a client's size limit. Use a small Parse
`config.page_range` for interactive workflows. V2 has no presigned
result offload, so there is no reliable MCP download-link
fallback. First-read deletion consumes the result even if the MCP client rejects
the response. For large first-read-deletion workflows, retrieve and save the first
result through the SDK/API rather than relying on MCP delivery.

Before chaining downstream steps, if your organization deletes results on first read,
set `include_result=false` on `parse` and `get_job`, finish dependent steps, and
then read the parse result.

## Evals

Evals score a config on your own documents. Each eval tool takes `type`, `parse` or
`extract`. Create a dataset (`eval_dataset_create`) and an eval on it (`eval_create`),
start one `eval_run` per config, then compare the runs' overall scores with `eval_get`
on the eval. A run still going returns `poll_with: "eval_get"`; continue with that
instead of starting it again.

Datasets take document and ground-truth links only. A run is billed for the parses and
extractions it starts. A parse document that is a PDF or an image may leave out its
ground truth and gets one made by Pulse, which also uses credits; any other file needs
its ground truth. See the
[evals guide](https://docs.runpulse.com/v2/evals) and the
[Evals API](https://docs.runpulse.com/v2/evals/api).

## Moving from pulse-mcp 0.1

Version 0.2 uses API V2 and changes the tool contract. Reconnect your MCP client to
refresh its tool list. Update existing workflows with these names:

| 0.1 tool | 0.2 tool |
|---|---|
| `extract` | `parse` |
| `apply_schema` | `extract` |
| `split_document` | `split` |
| `extract_tables` | `tables` |
| `extract_charts` | `charts` |
| `batch_extract` | `parse_batch` |
| `run_pipeline` | `pipeline` |

Pass `parse_id` to downstream steps. Options live in `config`, or use a saved V2
`config_id`. Old parameter aliases and `generate_schema` are removed. V1 job IDs
and saved pipelines cannot be used. Local clients that need the old contract can
pin `pulse-mcp==0.1.4`.

## Job polling and large results

Job-starting tools poll for up to 15 seconds by default, then return a `job_id`
for `get_job`. This budget does not bound submission or individual HTTP requests.
Results are inline; V2 has no presigned result offload. Keep document page ranges
small enough for your client's result limits.

Polling and result-read errors retain the job ID and any last known status.
When an error names `poll_with`, call that tool with the ID instead of submitting
again: `get_job` for a job, `eval_get` for an eval run, and `eval_list` after an
eval or dataset creation that got no answer.
Permanent errors, such as expired results, omit the retry hint.

## Hosted alternative

Don't want a local process? Pulse also provides a hosted MCP at
`https://mcp.runpulse.com/mcp` (Streamable HTTP) — authenticate with your API key as an
`x-api-key` header. A local package pin does not select the hosted server's version.

## SDK compatibility

This release uses `pulse-ai` for every API call but sign-in. The V1 `pulse-python-sdk`
distribution installs the same `pulse` module and must use a separate environment.
The server refuses to start when V1 SDK metadata is installed alongside V2.
Use `uvx pulse-mcp==0.3.0` for an isolated environment.

## Links

- [Pulse documentation](https://docs.runpulse.com)
- [runpulse.com](https://runpulse.com)
