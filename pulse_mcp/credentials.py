"""Local credential resolution for the stdio server.

Resolution order: ``PULSE_API_KEY`` env → ``~/.pulse/mcp.toml`` → ``None``.
CLI login/logout uses a separate credential store.

The stdio entrypoint reads credentials at startup; browser login saves them.
The hosted gateway resolves per-request keys from headers (``pulse_mcp.auth``);
its env fallback never reads the config file.
"""

from __future__ import annotations

import logging
import os
import tempfile
import tomllib
from pathlib import Path

import tomlkit
from tomlkit.exceptions import ParseError

logger = logging.getLogger("pulse_mcp.credentials")

CONFIG_PATH = Path("~/.pulse/mcp.toml")


def resolve_api_key() -> str | None:
    """Return the env key or saved MCP login, else None."""
    key = (os.environ.get("PULSE_API_KEY") or "").strip()
    if key:
        return key
    return _read_config_key()


def _read_config_key() -> str | None:
    path = CONFIG_PATH.expanduser()
    try:
        with path.open("rb") as f:
            config = tomllib.load(f)
    except FileNotFoundError:
        return None
    except (OSError, tomllib.TOMLDecodeError) as exc:
        # A broken config shouldn't crash startup with a parse traceback; the
        # caller's missing-key message tells the user where to look.
        logger.warning("Ignoring unreadable %s: %s", path, exc)
        return None
    key = config.get("api_key")
    if isinstance(key, str) and key.strip():
        return key.strip()
    return None


def save_api_key(api_key: str) -> None:
    """Atomically save a private key, preserving TOML comments and symlink targets."""
    if not api_key.strip():
        raise ValueError("Cannot save an empty Pulse API key.")
    path = CONFIG_PATH.expanduser().resolve()
    try:
        values = tomlkit.parse(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        values = tomlkit.document()
    except (ParseError, UnicodeError) as exc:
        raise OSError(f"Cannot update {path}: existing TOML is invalid.") from exc
    values["api_key"] = api_key.strip()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        # NamedTemporaryFile creates mode 0600 before any credentials are written.
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as target:
            temporary = Path(target.name)
            tomlkit.dump(values, target)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
