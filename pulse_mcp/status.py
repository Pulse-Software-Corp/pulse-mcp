"""Failed-job detection for MCP error signaling."""


def is_failed(status: str | None) -> bool:
    """True if ``status`` says the job failed (case-insensitive, None-safe)."""
    return isinstance(status, str) and status.strip().lower() == "failed"
