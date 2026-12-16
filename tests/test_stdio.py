"""Tests for the local stdio entrypoint (pulse_mcp.cli).

Subprocess tests spawn ``python -m pulse_mcp.cli`` exactly as an MCP client would
launch the installed console script (same ``main()``), so they cover the real
process lifecycle: fail-fast exit on a missing key, and a protocol-only stdout.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import pulse_mcp
from pulse_mcp.instance import create_mcp

_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "stdio-test", "version": "0"},
    },
}


def _spawn_cli(env: dict) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "pulse_mcp.cli"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )


def test_version_probe_needs_no_key(tmp_path):
    """--version prints `pulse-mcp <version>` and exits 0 with no key configured."""
    env = {k: v for k, v in os.environ.items() if k != "PULSE_API_KEY"}
    env["HOME"] = str(tmp_path)  # no config file either — the probe must not need a key
    proc = subprocess.run(
        [sys.executable, "-m", "pulse_mcp.cli", "--version"],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == f"pulse-mcp {pulse_mcp.__version__}"


def test_stdio_initialize_handshake():
    """Spawn the server, send initialize, get serverInfo back — stdout is protocol-only."""
    env = {**os.environ, "PULSE_API_KEY": "test-key-stdio"}
    proc = _spawn_cli(env)
    try:
        # Closing stdin after the request signals EOF; the transport drains
        # in-flight messages before shutting down, so the response still arrives.
        stdout, stderr = proc.communicate(input=json.dumps(_INITIALIZE) + "\n", timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise

    lines = [line for line in stdout.splitlines() if line.strip()]
    assert lines, f"no stdout from stdio server; stderr: {stderr[-500:]}"

    # Every stdout line must be a JSON-RPC protocol message — anything else
    # (prints, logging) would corrupt the stream for a real client.
    messages = []
    for line in lines:
        try:
            messages.append(json.loads(line))
        except json.JSONDecodeError:
            pytest.fail(f"non-protocol bytes on stdout: {line!r}")

    response = next(m for m in messages if m.get("id") == 1)
    assert response["result"]["serverInfo"]["name"] == "Pulse"
    # Local-mode instructions tell the model the key is ambient, not header-based.
    assert "PULSE_API_KEY" in response["result"]["instructions"]


def test_missing_key_fails_fast(tmp_path):
    """No PULSE_API_KEY => immediate exit 1 with actionable stderr, silent stdout."""
    env = {k: v for k, v in os.environ.items() if k != "PULSE_API_KEY"}
    # Empty config directory so a developer's saved credentials can't satisfy the
    # file fallback and break this test.
    env["HOME"] = str(tmp_path)
    proc = _spawn_cli(env)
    try:
        stdout, stderr = proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise

    assert proc.returncode == 1
    assert stdout == ""
    assert "PULSE_API_KEY" in stderr
    assert "runpulse.com" in stderr


def _mixed_sdk_env(tmp_path: Path) -> dict[str, str]:
    distribution = tmp_path / "pulse_python_sdk-1.0.17.dist-info"
    distribution.mkdir()
    (distribution / "METADATA").write_text("Name: pulse-python-sdk\nVersion: 1.0.17\n")
    paths = [str(tmp_path), str(Path(pulse_mcp.__file__).resolve().parent.parent)]
    if os.environ.get("PYTHONPATH"):
        paths.append(os.environ["PYTHONPATH"])
    return {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(paths),
        "PULSE_API_KEY": "synthetic-startup-key",
    }


@pytest.mark.parametrize(
    "command",
    [
        ["-m", "pulse_mcp.cli"],
        ["-c", "import pulse_mcp.server"],
        ["-m", "pulse_mcp"],
        ["-m", "uvicorn", "pulse_mcp.server:app"],
    ],
    ids=["stdio", "hosted-import", "http-cli", "uvicorn"],
)
def test_mixed_sdk_install_fails_before_serving_tools(tmp_path, command):
    proc = subprocess.run(
        [sys.executable, *command],
        cwd=tmp_path,
        env=_mixed_sdk_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert "pulse-python-sdk" in proc.stderr and "pulse-ai" in proc.stderr
    assert "isolated environment" in proc.stderr
    assert "uvx" in proc.stderr
    assert len(proc.stderr.splitlines()) == 1
    assert "Traceback" not in proc.stderr


def test_version_probe_works_in_a_mixed_sdk_install(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-m", "pulse_mcp.cli", "--version"],
        cwd=tmp_path,
        env=_mixed_sdk_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == f"pulse-mcp {pulse_mcp.__version__}"
    assert proc.stderr == ""


def test_mixed_sdk_error_precedes_missing_key(tmp_path):
    env = _mixed_sdk_env(tmp_path)
    env.pop("PULSE_API_KEY", None)
    env["HOME"] = str(tmp_path)
    proc = subprocess.run(
        [sys.executable, "-m", "pulse_mcp.cli"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert "pulse-ai" in proc.stderr
    assert "PULSE_API_KEY" not in proc.stderr
    assert len(proc.stderr.splitlines()) == 1


@pytest.mark.asyncio
async def test_local_and_hosted_expose_same_tools():
    """Both modes expose the same tools; local Parse accepts a URL or file path."""
    local = await create_mcp(local_mode=True).list_tools()
    hosted = await create_mcp(local_mode=False).list_tools()

    local_by_name = {t.name: t for t in local}
    hosted_by_name = {t.name: t for t in hosted}
    assert sorted(local_by_name) == sorted(hosted_by_name)
    for name, tool in hosted_by_name.items():
        if name == "parse":
            local_props = dict(local_by_name[name].inputSchema["properties"])
            local_file_path = local_props.pop("file_path", None)
            assert local_file_path is not None
            local_file_url = local_props.pop("file_url", None)
            assert local_file_url is not None
            hosted_props = dict(tool.inputSchema["properties"])
            hosted_file_url = hosted_props.pop("file_url")
            assert hosted_file_url["type"] == "string"
            assert local_props == hosted_props
            assert tool.inputSchema["required"] == ["file_url"]
            assert local_by_name[name].inputSchema.get("required", []) == []
        else:
            assert local_by_name[name].inputSchema == tool.inputSchema
