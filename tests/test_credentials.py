"""Local credential resolution (env > mcp.toml > fail) and the
engine-URL scheme guard.
"""

import json
import os
import subprocess
import sys

import pytest
from pydantic import ValidationError

import pulse_mcp.credentials as creds_mod
from pulse_mcp.config import Settings
from pulse_mcp.credentials import resolve_api_key


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    """Point CONFIG_PATH at a tmp file; returns a writer for its contents."""
    path = tmp_path / "mcp.toml"
    monkeypatch.setattr(creds_mod, "CONFIG_PATH", path)

    def write(text: str):
        path.write_text(text)
        return path

    return write


def test_env_wins_over_file(monkeypatch, config_file):
    config_file('api_key = "from-file"')
    monkeypatch.setenv("PULSE_API_KEY", "from-env")
    assert resolve_api_key() == "from-env"


def test_file_used_when_env_missing(monkeypatch, config_file):
    config_file('api_key = "from-file"')
    monkeypatch.delenv("PULSE_API_KEY", raising=False)
    assert resolve_api_key() == "from-file"


def test_blank_env_falls_through_to_file(monkeypatch, config_file):
    config_file('api_key = "from-file"')
    monkeypatch.setenv("PULSE_API_KEY", "   ")
    assert resolve_api_key() == "from-file"


def test_neither_source_returns_none(monkeypatch, config_file):
    monkeypatch.delenv("PULSE_API_KEY", raising=False)
    assert resolve_api_key() is None  # CONFIG_PATH points at a nonexistent tmp file


def test_corrupt_toml_is_ignored(monkeypatch, config_file):
    config_file('api_key = unclosed "')
    monkeypatch.delenv("PULSE_API_KEY", raising=False)
    assert resolve_api_key() is None


def test_non_string_api_key_is_ignored(monkeypatch, config_file):
    config_file("api_key = 12345")
    monkeypatch.delenv("PULSE_API_KEY", raising=False)
    assert resolve_api_key() is None


@pytest.mark.parametrize("saved_login", [True, False])
def test_cli_config_is_ignored(monkeypatch, config_file, saved_login):
    if saved_login:
        config_file('api_key = "mcp-key"')
    cli_path = creds_mod.CONFIG_PATH.with_name("config.toml")
    original = '# CLI settings\napi_key = "cli-key"\n'
    cli_path.write_text(original)
    monkeypatch.delenv("PULSE_API_KEY", raising=False)
    assert resolve_api_key() == ("mcp-key" if saved_login else None)
    assert cli_path.read_text() == original


def test_cli_reads_config_file_end_to_end(tmp_path):
    """Subprocess with no PULSE_API_KEY but a config file under $HOME completes
    the stdio handshake — file → env injection → auth fallback, the real path."""
    directory = tmp_path / ".pulse"
    directory.mkdir()
    (directory / "mcp.toml").write_text('api_key = "key-from-config-file"')
    env = {k: v for k, v in os.environ.items() if k != "PULSE_API_KEY"}
    env["HOME"] = str(tmp_path)

    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "creds-test", "version": "0"},
        },
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "pulse_mcp.cli"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        stdout, stderr = proc.communicate(input=json.dumps(initialize) + "\n", timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise

    lines = [line for line in stdout.splitlines() if line.strip()]
    assert lines, f"no stdout; stderr: {stderr[-500:]}"
    response = next(json.loads(line) for line in lines if json.loads(line).get("id") == 1)
    assert response["result"]["serverInfo"]["name"] == "Pulse"


# --- engine URL scheme guard ---------------------------------------------------


def test_schemeless_engine_url_fails_at_startup(monkeypatch):
    monkeypatch.setenv("PULSE_ENGINE_BASE_URL", "api.runpulse.com")
    with pytest.raises(ValidationError, match="must include http:// or https://"):
        Settings()


def test_engine_url_with_scheme_accepted(monkeypatch):
    monkeypatch.setenv("PULSE_ENGINE_BASE_URL", "https://api.runpulse.com")
    assert Settings().pulse_engine_base_url == "https://api.runpulse.com"
