"""Whether the engine accepts a caller's credential, asked before any MCP method is served.

The gateway holds no key store, so it asks the engine: an authenticated poll of a job id that
cannot exist. The engine authenticates before it looks the job up, so a 401 means the credential
is refused, and only an answer the engine gives after authenticating (the job not found, or the
account suspended) means it was accepted. Anything else (a 5xx, an unreachable engine, no answer
within ``credential_check_timeout_seconds``, or a status that is not the engine's answer to this
probe, such as a proxy's 429 or a misrouted 404) is answered as unavailable rather than guessed at,
so a misconfigured or hung engine fails closed.

Verdicts are cached per credential for ``ttl_seconds`` under its SHA-256 (the cache never holds a
credential), in a bounded LRU so a flood of distinct keys cannot grow it, and concurrent requests
with one credential share one probe. Unavailable is never cached.
"""

from __future__ import annotations

import asyncio
import enum
import hashlib
import logging
import time
from collections import OrderedDict
from collections.abc import Callable

import httpx

from pulse_mcp.config import Settings, get_settings
from pulse_mcp.errors import PulseEngineError
from pulse_mcp.pulse_client import PulseClient

PROBE_JOB_ID = "parse-00000000-0000-0000-0000-000000000000"
ACCEPTED = frozenset(
    {(404, "RESOURCE_NOT_FOUND"), (403, "PERMISSION_DENIED"), (403, "ACCOUNT_SUSPENDED")}
)

logger = logging.getLogger("pulse_mcp.credential_check")


class Verdict(enum.Enum):
    VALID = "valid"
    INVALID = "invalid"
    UNAVAILABLE = "unavailable"


class CredentialVerifier:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        ttl_seconds: float = 60.0,
        max_entries: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings or get_settings()
        self._transport = transport
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._clock = clock
        self._cache: OrderedDict[str, tuple[Verdict, float]] = OrderedDict()
        self._inflight: dict[str, asyncio.Task[Verdict]] = {}

    async def verdict(self, credential: str) -> Verdict:
        if not credential.isascii():
            return Verdict.INVALID
        digest = hashlib.sha256(credential.encode()).hexdigest()
        cached = self._cache.get(digest)
        if cached is not None and cached[1] > self._clock():
            self._cache.move_to_end(digest)
            return cached[0]

        probe = self._inflight.get(digest)
        if probe is None:
            probe = asyncio.create_task(self._settle(digest, credential))
            self._inflight[digest] = probe
        return await asyncio.shield(probe)

    async def _settle(self, digest: str, credential: str) -> Verdict:
        try:
            verdict = await self._probe(credential)
        finally:
            del self._inflight[digest]
        if verdict is not Verdict.UNAVAILABLE:
            self._remember(digest, verdict)
        return verdict

    def _remember(self, digest: str, verdict: Verdict) -> None:
        self._cache[digest] = (verdict, self._clock() + self._ttl)
        self._cache.move_to_end(digest)
        while len(self._cache) > self._max_entries:
            self._cache.popitem(last=False)

    async def _probe(self, credential: str) -> Verdict:
        # Bound the engine request separately from closing its client, so the deadline
        # cannot interrupt cleanup. The engine client's own timeout is longer and per phase.
        deadline = self._settings.credential_check_timeout_seconds
        try:
            async with PulseClient(
                credential, settings=self._settings, transport=self._transport
            ) as client:
                async with asyncio.timeout(deadline):
                    try:
                        await client.get_job(PROBE_JOB_ID)
                    except (TypeError, ValueError, AttributeError):
                        # The SDK can fail while decoding a body that is not a job object.
                        logger.warning("credential probe got a malformed response from the engine")
                        return Verdict.UNAVAILABLE
        except TimeoutError:
            logger.warning("credential probe got no answer from the engine within %ss", deadline)
            return Verdict.UNAVAILABLE
        except PulseEngineError as exc:
            if exc.status_code == 401:
                return Verdict.INVALID
            if (exc.status_code, exc.code) in ACCEPTED:
                return Verdict.VALID
            logger.warning("credential probe got %s %s from the engine", exc.status_code, exc.code)
            return Verdict.UNAVAILABLE
        logger.warning("credential probe found job %s", PROBE_JOB_ID)
        return Verdict.UNAVAILABLE
