"""Browser login uses a real loopback callback and saves only an API key."""

from __future__ import annotations

import base64
import hashlib
import os
import socket
import stat
import sys
import threading
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from pulse_mcp import _oauth, cli, credentials
from pulse_mcp import login as login_module
from pulse_mcp._oauth import LoginError, OAuthClient


@pytest.fixture
def saved_config(tmp_path, monkeypatch):
    path = tmp_path / ".pulse" / "mcp.toml"
    monkeypatch.setattr(credentials, "CONFIG_PATH", path)
    monkeypatch.delenv("PULSE_API_KEY", raising=False)
    monkeypatch.setenv("PULSE_PLATFORM_URL", "https://platform.test")
    return path


def test_login_completes_pkce_and_exits_without_starting_mcp(saved_config, monkeypatch, capsys):
    seen: dict[str, Any] = {}
    callback_threads: list[threading.Thread] = []
    original_get = httpx.get

    def open_browser(url):
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        seen["authorize"] = query

        def deliver():
            response = original_get(
                query["redirect_uri"],
                params={"state": query["state"], "code": "synthetic-code"},
                timeout=5,
            )
            seen["callback_status"] = response.status_code

        thread = threading.Thread(target=deliver, daemon=True)
        callback_threads.append(thread)
        thread.start()
        return True

    def post(client, url, data):
        assert client.client_id == "pulse-mcp"
        assert url == "https://platform.test/api/v1/oauth/token"
        seen["token"] = data
        return httpx.Response(200, json={"access_token": "synthetic-access-token"})

    def create_key(url, *, json, headers, timeout):
        assert url == "https://platform.test/api/v1/keys"
        assert headers["authorization"] == "Bearer synthetic-access-token"
        assert json == {"key_name": f"pulse-mcp {socket.gethostname()}"[:100]}
        return httpx.Response(201, json={"api_key": "synthetic-saved-key"})

    monkeypatch.setattr(login_module.webbrowser, "open", open_browser)
    monkeypatch.setattr(OAuthClient, "_post", post)
    monkeypatch.setattr(httpx, "post", create_key)
    monkeypatch.setattr(sys, "argv", ["pulse-mcp", "--login"])
    monkeypatch.setattr(cli, "create_mcp", lambda **_: pytest.fail("login started MCP"))

    cli.main()
    for thread in callback_threads:
        thread.join(timeout=5)

    query, token = seen["authorize"], seen["token"]
    assert query["client_id"] == token["client_id"] == "pulse-mcp"
    assert query["scope"] == "keys:create"
    assert query["code_challenge_method"] == "S256"
    digest = hashlib.sha256(token["code_verifier"].encode()).digest()
    assert query["code_challenge"] == base64.urlsafe_b64encode(digest).decode().rstrip("=")
    assert token["redirect_uri"] == query["redirect_uri"]
    redirect = urlsplit(query["redirect_uri"])
    assert (redirect.scheme, redirect.hostname, redirect.path) == ("http", "127.0.0.1", "/callback")
    assert seen["callback_status"] == 200
    assert tomllib.loads(saved_config.read_text()) == {"api_key": "synthetic-saved-key"}
    assert stat.S_IMODE(saved_config.stat().st_mode) == 0o600
    assert credentials.resolve_api_key() == "synthetic-saved-key"
    output = capsys.readouterr()
    assert output.out == ""
    assert "Signed in. Credentials saved to ~/.pulse/mcp.toml.\n" in output.err
    assert "synthetic-saved-key" not in output.err
    assert "synthetic-access-token" not in output.err


@pytest.mark.parametrize(
    "error", [LoginError("Sign-in denied."), OSError("Cannot save credentials.")]
)
def test_failed_login_keeps_existing_credentials(saved_config, monkeypatch, capsys, error):
    saved_config.parent.mkdir()
    original = b'api_key = "existing-synthetic-key"\n'
    saved_config.write_bytes(original)

    def fail_login():
        raise error

    monkeypatch.setattr(
        OAuthClient, "browser_login", lambda *_: {"access_token": "synthetic-token"}
    )
    monkeypatch.setattr(OAuthClient, "mint_api_key", lambda *_: "synthetic-new-key")
    if isinstance(error, LoginError):
        monkeypatch.setattr(OAuthClient, "mint_api_key", lambda *_: fail_login())
    else:
        monkeypatch.setattr(login_module, "save_api_key", lambda *_: fail_login())
    monkeypatch.setattr(sys, "argv", ["pulse-mcp", "--login"])
    with pytest.raises(SystemExit, match="pulse-mcp:"):
        cli.main()
    assert saved_config.read_bytes() == original
    assert capsys.readouterr().out == ""


def test_cancelled_login_exits_cleanly(saved_config, monkeypatch, capsys):
    def cancel():
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "login", cancel)
    monkeypatch.setattr(sys, "argv", ["pulse-mcp", "--login"])
    with pytest.raises(SystemExit) as result:
        cli.main()
    assert result.value.code == 130
    assert not saved_config.exists()
    output = capsys.readouterr()
    assert output.out == "" and "cancelled" in output.err


def test_login_reports_environment_override(saved_config, monkeypatch, capsys):
    monkeypatch.setenv("PULSE_API_KEY", "synthetic-env-key")
    monkeypatch.setattr(
        OAuthClient, "browser_login", lambda *_: {"access_token": "synthetic-token"}
    )
    monkeypatch.setattr(OAuthClient, "mint_api_key", lambda *_: "synthetic-saved-key")
    login_module.login()
    assert credentials.resolve_api_key() == "synthetic-env-key"
    assert tomllib.loads(saved_config.read_text())["api_key"] == "synthetic-saved-key"
    output = capsys.readouterr()
    assert "override" in output.err
    assert "synthetic-env-key" not in output.err
    assert "synthetic-saved-key" not in output.err


def test_saving_preserves_settings_and_escapes_keys(saved_config):
    saved_config.parent.mkdir()
    saved_config.write_text(
        '# keep this comment\napi_key = "old-key" # inline comment\n'
        'api_url = "https://example.test"\n[other]\nenabled = true\n'
    )
    key = 'synthetic-"quoted"-key\\suffix'
    credentials.save_api_key(key)
    assert tomllib.loads(saved_config.read_text()) == {
        "api_url": "https://example.test",
        "other": {"enabled": True},
        "api_key": key,
    }
    assert "# keep this comment\n" in saved_config.read_text()
    assert "# inline comment\n" in saved_config.read_text()


@pytest.mark.parametrize("existing_target", [True, False])
def test_saving_preserves_symlink_and_updates_target(saved_config, existing_target):
    saved_config.parent.mkdir()
    target = saved_config.parent / "linked" / "credentials.toml"
    if existing_target:
        target.parent.mkdir()
        target.write_text('# target comment\napi_key = "old-key"\n')
    saved_config.symlink_to("linked/credentials.toml")
    credentials.save_api_key("synthetic-new-key")
    assert saved_config.is_symlink()
    assert saved_config.readlink() == Path("linked/credentials.toml")
    assert tomllib.loads(target.read_text())["api_key"] == "synthetic-new-key"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    if existing_target:
        assert "# target comment\n" in target.read_text()


def test_saving_does_not_modify_shared_cli_config(saved_config):
    saved_config.parent.mkdir()
    cli_config = saved_config.with_name("config.toml")
    original = '# CLI settings\napi_key = "cli-key"\n'
    cli_config.write_text(original)
    credentials.save_api_key("mcp-key")
    assert cli_config.read_text() == original
    assert credentials.resolve_api_key() == "mcp-key"


def test_corrupt_settings_are_not_overwritten(saved_config):
    saved_config.parent.mkdir()
    original = 'api_key = "unterminated'
    saved_config.write_text(original)
    with pytest.raises(OSError, match="existing TOML is invalid"):
        credentials.save_api_key("synthetic-new-key")
    assert saved_config.read_text() == original


def test_credentials_are_private_before_writing(saved_config, monkeypatch):
    dump = credentials.tomlkit.dump

    def check_permissions(values, target):
        assert stat.S_IMODE(os.fstat(target.fileno()).st_mode) == 0o600
        dump(values, target)

    monkeypatch.setattr(credentials.tomlkit, "dump", check_permissions)
    credentials.save_api_key("synthetic-key")


def test_failed_replace_keeps_old_config_and_cleans_temporary_file(saved_config, monkeypatch):
    saved_config.parent.mkdir()
    saved_config.write_text('api_key = "old-synthetic-key"\n')

    def fail_replace(*_):
        raise OSError("disk failure")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(OSError, match="disk failure"):
        credentials.save_api_key("synthetic-new-key")
    assert tomllib.loads(saved_config.read_text())["api_key"] == "old-synthetic-key"
    assert list(saved_config.parent.iterdir()) == [saved_config]


@pytest.mark.parametrize(
    "response,message",
    [
        (httpx.Response(403, text="synthetic-secret"), "HTTP 403"),
        (httpx.Response(201, text="not-json"), "invalid API-key response"),
        (httpx.Response(201, json=[{"api_key": "synthetic-secret"}]), "invalid API-key response"),
        (httpx.Response(201, json={"api_key": " "}), "invalid API-key response"),
    ],
)
def test_key_creation_failures_do_not_expose_response_bodies(monkeypatch, response, message):
    monkeypatch.setattr(httpx, "post", lambda *_, **__: response)
    client = OAuthClient("https://platform.test", "pulse-mcp", "test-client")
    with pytest.raises(LoginError, match=message) as error:
        client.mint_api_key("synthetic-token")
    assert "synthetic-secret" not in str(error.value)


@pytest.mark.parametrize(
    "url",
    [
        "platform.test",
        "file:///tmp/config",
        "https://user:secret@example.test",
        "http://platform.test",
        "http://192.168.1.10:8000",
        "http://localhost.evil.test",
        "http://127.0.0.1.evil.test",
    ],
)
def test_invalid_platform_url_is_rejected_before_browser_open(saved_config, monkeypatch, url):
    monkeypatch.setenv("PULSE_PLATFORM_URL", url)
    monkeypatch.setattr(
        login_module.webbrowser, "open", lambda *_: pytest.fail("opened invalid URL")
    )
    with pytest.raises(LoginError, match="PULSE_PLATFORM_URL"):
        login_module.login()
    assert not saved_config.exists()


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_loopback_http_platform_is_supported_for_local_development(saved_config, monkeypatch, host):
    monkeypatch.setenv("PULSE_PLATFORM_URL", f"http://{host}:8000")
    seen = []

    def approve(client, _open_browser):
        seen.append(client.platform_url)
        return {"access_token": "synthetic-token"}

    monkeypatch.setattr(OAuthClient, "browser_login", approve)
    monkeypatch.setattr(OAuthClient, "mint_api_key", lambda *_: "synthetic-key")
    login_module.login()
    assert seen == [f"http://{host}:8000"]
    assert credentials.resolve_api_key() == "synthetic-key"


def test_a_login_creates_its_own_key_and_never_reads_the_orgs(monkeypatch):
    monkeypatch.setattr(httpx, "get", lambda *_, **__: pytest.fail("read the org's keys"))
    monkeypatch.setattr(
        httpx, "post", lambda *_, **__: httpx.Response(201, json={"api_key": " new "})
    )
    assert (
        OAuthClient("https://platform.test", "pulse-mcp", "test-client").mint_api_key("token")
        == "new"
    )


@pytest.fixture
def callback_browser():
    threads: list[threading.Thread] = []

    def make(params, *, wrong_state=False):
        seen = {}

        def open_browser(url):
            query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}

            def deliver():
                response = httpx.get(
                    query["redirect_uri"],
                    params={**params, "state": "forged" if wrong_state else query["state"]},
                    timeout=5,
                )
                seen["status"] = response.status_code

            thread = threading.Thread(target=deliver, daemon=True)
            threads.append(thread)
            thread.start()
            return False

        return open_browser, seen

    yield make
    for thread in threads:
        thread.join(timeout=5)


def test_wrong_callback_state_never_exchanges_a_code(monkeypatch, callback_browser):
    monkeypatch.setattr(OAuthClient, "_post", lambda *_: pytest.fail("exchanged forged code"))
    browser, seen = callback_browser({"code": "injected"}, wrong_state=True)
    with pytest.raises(LoginError, match="timed out"):
        OAuthClient("https://platform.test", "pulse-mcp", "test").browser_login(browser, timeout=2)
    assert seen["status"] == 404


@pytest.mark.parametrize("params", [{"error": "access_denied"}, {"error": "invalid_scope"}])
def test_denied_or_failed_callback_never_exchanges_a_code(monkeypatch, callback_browser, params):
    monkeypatch.setattr(OAuthClient, "_post", lambda *_: pytest.fail("exchanged failed code"))
    browser, _ = callback_browser(params)
    with pytest.raises(LoginError, match="denied|no authorization code"):
        OAuthClient("https://platform.test", "pulse-mcp", "test").browser_login(browser, timeout=5)


@pytest.mark.parametrize(
    "response,message",
    [
        (httpx.Response(400, text="synthetic-secret"), "HTTP 400"),
        (httpx.Response(200, text="synthetic-secret"), "invalid token response"),
        (httpx.Response(200, json=[]), "no access token"),
        (httpx.Response(200, json={"access_token": ""}), "empty access token"),
    ],
)
def test_invalid_token_response_stops_login(monkeypatch, callback_browser, response, message):
    monkeypatch.setattr(OAuthClient, "_post", lambda *_: response)
    browser, _ = callback_browser({"code": "code"})
    with pytest.raises(LoginError, match=message) as error:
        OAuthClient("https://platform.test", "pulse-mcp", "test").browser_login(browser, timeout=5)
    assert "synthetic-secret" not in str(error.value)


def test_idle_preconnect_does_not_block_browser_approval(monkeypatch, callback_browser):
    monkeypatch.setattr(_oauth._CallbackHandler, "timeout", 0.2)
    monkeypatch.setattr(
        OAuthClient, "_post", lambda *_: httpx.Response(200, json={"access_token": "token"})
    )
    browser, _ = callback_browser({"code": "code"})
    idle = []

    def with_preconnect(url):
        redirect = urlsplit(parse_qs(urlsplit(url).query)["redirect_uri"][0])
        idle.append(socket.create_connection((redirect.hostname, redirect.port), timeout=5))
        return browser(url)

    try:
        tokens = OAuthClient("https://platform.test", "pulse-mcp", "test").browser_login(
            with_preconnect, timeout=5
        )
        assert tokens["access_token"] == "token"
    finally:
        for connection in idle:
            connection.close()


def test_unavailable_loopback_does_not_open_browser(monkeypatch):
    def refuse(*_):
        raise OSError("Cannot bind")

    monkeypatch.setattr(_oauth, "_CallbackServer", refuse)
    opened: list[str] = []
    with pytest.raises(LoginError, match="listen on 127.0.0.1"):
        OAuthClient("https://platform.test", "pulse-mcp", "test").browser_login(opened.append)
    assert opened == []


def test_network_errors_do_not_disclose_credentials(monkeypatch):
    def refuse(*_, **__):
        raise httpx.ConnectError("synthetic-secret")

    monkeypatch.setattr(httpx, "post", refuse)
    client = OAuthClient("https://platform.test", "pulse-mcp", "test")
    with pytest.raises(LoginError, match="Could not reach") as error:
        client._post("https://platform.test/api/v1/oauth/token", {"code": "synthetic-code"})
    assert "synthetic-secret" not in str(error.value)
