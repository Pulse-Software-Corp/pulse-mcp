"""Turn SDK errors into actionable MCP tool output without exposing tracebacks."""

from __future__ import annotations

from typing import Any


class PulseError(Exception):
    """Base class for errors shown to the agent."""


class MissingApiKeyError(PulseError):
    def __init__(self) -> None:
        super().__init__(
            "Missing Pulse API key. Configure the connector with an "
            "'x-api-key: <your-pulse-api-key>' header (or "
            "'Authorization: Bearer <key>')."
        )


class ToolInputError(PulseError):
    """The tool arguments are unusable; the message says what to change."""


class PulseEngineError(PulseError):
    """A V2 problem returned by the SDK, or an upstream connection error."""

    def __init__(
        self,
        status_code: int,
        code: str | None = None,
        engine_message: str | None = None,
        details: Any | None = None,
        retryable: bool | None = None,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.engine_message = engine_message
        self.details = details
        self.retryable = (
            retryable if retryable is not None else status_code in {408, 429, 500, 502, 503, 504}
        )
        self.job: dict | None = None
        super().__init__(self.agent_message())

    def attach_job(self, job: dict) -> None:
        """Fill missing context without replacing the last status read from the engine."""
        self.job = {**job, **(self.job or {})}

    @classmethod
    def from_response(cls, status_code: int, body: Any) -> PulseEngineError:
        if isinstance(body, dict):
            return cls(
                status_code,
                code=body.get("code"),
                engine_message=body.get("detail") or body.get("title"),
                details=body.get("errors"),
                retryable=body.get("retryable"),
            )
        return cls(status_code, engine_message=body[:500] if isinstance(body, str) else None)

    def agent_message(self) -> str:
        if self.engine_message:
            return self.engine_message
        if self.status_code == 401:
            return "Pulse authentication failed: missing or invalid API key."
        if self.status_code == 402:
            return "Payment required. Check your Pulse credits and plan at https://runpulse.com/billing."
        if self.status_code == 403:
            return "Insufficient permissions for this Pulse API key."
        if self.status_code == 429:
            return "Pulse rate limit exceeded — please retry shortly."
        return f"Pulse request failed (HTTP {self.status_code}). If this persists, contact Pulse support."
