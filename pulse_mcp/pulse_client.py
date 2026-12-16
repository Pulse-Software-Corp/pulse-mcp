"""Async Pulse V2 SDK client for the MCP gateway."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from pulse import AsyncPulse
from pulse.core.api_error import ApiError
from pulse.core.parse_error import ParsingError
from pydantic import BaseModel

from pulse_mcp.auth import looks_like_jwt
from pulse_mcp.config import Settings, get_settings
from pulse_mcp.errors import PulseEngineError

ProgressCallback = Callable[[str, dict], Awaitable[None]]
_TERMINAL_STATUSES = frozenset({"completed", "failed", "canceled", "expired"})
EVALS_UNAVAILABLE = "Evals aren't available on this deployment."
# An eval create, start or cancel: the last part of its SDK method's name begins with one of these.
_EVAL_WRITES = ("create_", "run_", "cancel_")


def _as_json(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", by_alias=True, exclude_unset=True)
    if isinstance(value, list):
        return [_as_json(item) for item in value]
    return value


class PulseClient:
    """Use one SDK client and HTTP connection for a tool invocation."""

    def __init__(
        self,
        api_key: str,
        *,
        settings: Settings | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self._settings = settings or get_settings()
        self._transport = transport
        self._http: httpx.AsyncClient | None = None
        self._client: AsyncPulse | None = None

    async def __aenter__(self) -> PulseClient:
        self._http = httpx.AsyncClient(transport=self._transport)
        is_jwt = looks_like_jwt(self._api_key)
        try:
            self._client = AsyncPulse(
                api_key="" if is_jwt else self._api_key,
                headers={"Authorization": f"Bearer {self._api_key}"} if is_jwt else None,
                base_url=self._settings.pulse_engine_base_url,
                timeout=self._settings.engine_http_timeout_seconds,
                httpx_client=self._http,
            )
        except Exception:
            await self._http.aclose()
            self._http = None
            raise
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._http is not None:
            await self._http.aclose()
        self._http = None
        self._client = None

    async def _call(self, method: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any) -> Any:
        try:
            return _as_json(await method(*args, **kwargs))
        except ApiError as exc:
            raise PulseEngineError.from_response(
                exc.status_code or 502, _as_json(exc.body)
            ) from exc
        except ParsingError as exc:
            raise PulseEngineError(
                502, engine_message="The Pulse engine returned an invalid response."
            ) from exc
        except httpx.TimeoutException as exc:
            raise PulseEngineError(
                504, engine_message="The Pulse engine took too long to respond."
            ) from exc
        except httpx.RequestError as exc:
            raise PulseEngineError(502, engine_message="Could not reach the Pulse engine.") from exc

    def _resource(self, job_id: str) -> Any:
        assert self._client is not None, "PulseClient must be used as an async context manager"
        kind, separator, suffix = job_id.partition("-")
        if (
            not separator
            or not suffix
            or kind not in {"parse", "extract", "split", "tables", "charts", "pipeline", "batch"}
        ):
            raise PulseEngineError(
                400, engine_message="Use a V2 job ID, such as parse-… or extract-…."
            )
        return self._client.parse.batch if kind == "batch" else getattr(self._client, kind)

    async def run(self, resource: str, **kwargs: Any) -> dict:
        assert self._client is not None, "PulseClient must be used as an async context manager"
        target = (
            self._client.parse.batch if resource == "batch" else getattr(self._client, resource)
        )
        return await self._call(target.run, **kwargs)

    async def get_job(self, job_id: str) -> dict:
        try:
            return await self._call(self._resource(job_id).get, job_id)
        except PulseEngineError as exc:
            exc.attach_job({"job_id": job_id})
            raise

    async def get_result(self, job_id: str) -> Any:
        return await self._call(self._resource(job_id).get_result, job_id)

    async def call_eval(self, method: str, *args: Any, **kwargs: Any) -> Any:
        """Call the SDK's eval client by the method's dotted name, e.g. ``run.get_parse``.

        A create, start or cancel is told not to be retried, so it is sent once whatever the
        SDK's default is.
        """
        assert self._client is not None, "PulseClient must be used as an async context manager"
        target: Any = self._client
        for name in ("eval", *method.split(".")):
            target = getattr(target, name)
        if method.rpartition(".")[2].startswith(_EVAL_WRITES):
            kwargs["request_options"] = {"max_retries": 0}
        try:
            return await self._call(target, *args, **kwargs)
        except PulseEngineError as exc:
            if (exc.status_code, exc.code) != (404, "ROUTE_NOT_FOUND"):
                raise
            raise PulseEngineError(
                404, code=exc.code, engine_message=EVALS_UNAVAILABLE, retryable=False
            ) from exc

    async def wait_for_job(
        self,
        job_id: str,
        *,
        budget_seconds: float | None = None,
        interval_seconds: float | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> tuple[dict, bool]:
        try:
            return await self.wait_for(
                lambda: self.get_job(job_id),
                budget_seconds=budget_seconds,
                interval_seconds=interval_seconds,
                on_progress=on_progress,
            )
        except PulseEngineError as exc:
            exc.attach_job({"job_id": job_id})
            raise

    async def wait_for(
        self,
        read_status: Callable[[], Awaitable[dict]],
        *,
        budget_seconds: float | None = None,
        interval_seconds: float | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> tuple[dict, bool]:
        """Read a status until it ends or the inline budget runs out (then ``True``)."""
        budget = (
            budget_seconds
            if budget_seconds is not None
            else self._settings.job_inline_budget_seconds
        )
        interval = (
            interval_seconds
            if interval_seconds is not None
            else self._settings.poll_interval_seconds
        )
        deadline = time.monotonic() + budget
        job: dict = {}
        try:
            job = await read_status()
            while job.get("status") not in _TERMINAL_STATUSES:
                if on_progress is not None:
                    await on_progress(job.get("status", ""), job)
                if time.monotonic() + interval >= deadline:
                    return job, True
                await asyncio.sleep(interval)
                job = await read_status()
            return job, False
        except PulseEngineError as exc:
            exc.attach_job(job)
            raise
