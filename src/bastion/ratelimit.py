"""Token-bucket rate limiter for BASTION.

Applies per-client-IP rate limiting using a token-bucket algorithm.
Each client gets a bucket that refills at ``requests_per_minute / 60``
tokens per second up to a maximum of ``burst`` tokens.

When a client exhausts their tokens, the middleware returns 429 Too Many
Requests with a ``Retry-After`` header indicating how many seconds until
the next token becomes available.

If rate limiting is disabled (``requests_per_minute == 0`` or
``enabled == False``), all requests pass through.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from bastion.models import RateLimitConfig

logger = logging.getLogger(__name__)


class _TokenBucket:
    """Single token bucket for one client.

    Parameters
    ----------
    rate : float
        Tokens added per second.
    burst : int
        Maximum tokens the bucket can hold.
    """

    __slots__ = ("rate", "burst", "tokens", "last_refill")

    def __init__(self, rate: float, burst: int) -> None:
        self.rate = rate
        self.burst = burst
        self.tokens: float = float(burst)
        self.last_refill: float = time.monotonic()

    def consume(self) -> float:
        """Try to consume one token.

        Returns
        -------
        float
            0.0 if a token was consumed (request allowed), otherwise the
            number of seconds the caller must wait before a token is
            available.
        """
        now = time.monotonic()
        elapsed = now - self.last_refill
        self.last_refill = now

        # Refill tokens based on elapsed time
        self.tokens = min(self.burst, self.tokens + elapsed * self.rate)

        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return 0.0

        # Calculate wait time until one token is available
        deficit = 1.0 - self.tokens
        return deficit / self.rate if self.rate > 0 else 1.0


class RateLimitMiddleware(BaseHTTPMiddleware):
    """FastAPI middleware that enforces per-IP token-bucket rate limiting.

    Parameters
    ----------
    app : ASGIApp
        The ASGI application (provided by Starlette when adding middleware).
    config : RateLimitConfig
        Rate limiting settings.
    is_operator : Callable[[Request], bool] | None
        Says whether a request proves that the operator sent it. Such a request
        is never limited.
    """

    def __init__(
        self, app: Any, config: RateLimitConfig | None = None,
        is_operator: Callable[[Request], bool] | None = None,
    ) -> None:
        super().__init__(app)
        self._is_operator = is_operator
        self._config = config or RateLimitConfig()
        self._rate: float = self._config.requests_per_minute / 60.0
        self._burst: int = self._config.burst
        self._buckets: dict[str, _TokenBucket] = {}
        self._lock = asyncio.Lock()

    def _get_or_create_bucket(self, caller: str) -> _TokenBucket:
        """Return the token bucket for ``caller``, creating it if absent.

        Not coroutine-safe on its own; callers inside ``dispatch`` hold
        ``self._lock``. The synchronous :meth:`throttle` hook relies on the
        single-step ``dict`` mutation being atomic under asyncio.
        """
        bucket = self._buckets.get(caller)
        if bucket is None:
            bucket = _TokenBucket(rate=self._rate, burst=self._burst)
            self._buckets[caller] = bucket
        return bucket

    def throttle(self, caller: str, model: str) -> None:
        """Throttle ``caller`` at the next admission check.

        Invoked when the swap-velocity brake sheds a request (503): the
        shedding path calls this so a client that ignores ``Retry-After``
        (notably the ``--stress-test`` calibration loop) cannot hot-retry the
        enqueue -> 503 path into a CPU busy-loop. It drains the caller's
        token bucket so the next admission check reports a positive wait and
        returns 429.

        This is the admission-coupling hook of the brake design; wiring it to
        the shedding code is done by S3/S4/SRV1, not here.

        Parameters
        ----------
        caller : str
            Admission key for the shed client (``X-Agent-Id`` or client IP),
            matching the key used by :meth:`_get_client_ip`.
        model : str
            Model the shed swap demand targeted; recorded for observability.

        Notes
        -----
        Idempotent-safe: draining an already-empty bucket floors at zero
        tokens, so repeated sheds for the same caller never raise and never
        over-debit. Synchronous (zero ``await``) so it stays atomic under
        asyncio without acquiring ``self._lock``.
        """
        bucket = self._get_or_create_bucket(caller)
        # Drain to empty and reset the refill clock so the very next
        # consume() sees ~zero elapsed time and reports a wait > 0.
        bucket.tokens = 0.0
        bucket.last_refill = time.monotonic()
        logger.info(
            "Brake-shed throttle applied to caller %s (model %s)", caller, model
        )

    def _get_client_ip(self, request: Request) -> str:
        """The address this request counts against.

        The server has already put in the address of a caller behind a listed proxy (see
        ``_server_options`` in ``bastion.__main__``). Don't read ``X-Forwarded-For`` here:
        the caller can write anything into it.
        """
        return request.client.host if request.client else "unknown"

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        """Apply rate limiting per client IP.

        Parameters
        ----------
        request : Request
            Incoming FastAPI request.
        call_next : Callable
            Next middleware or route handler.

        Returns
        -------
        Response
            Either a 429 JSON error or the downstream response.
        """
        # Skip when disabled or rate is zero
        if not self._config.enabled or self._config.requests_per_minute <= 0:
            return await call_next(request)
        # Every local process shares one address, so one that keeps calling could
        # lock the operator out of drain and resume. The token tells them apart; a
        # call without it still counts, or guessing one would be free.
        if self._is_operator is not None and self._is_operator(request):
            return await call_next(request)

        client_ip = self._get_client_ip(request)

        async with self._lock:
            bucket = self._get_or_create_bucket(client_ip)
            wait_seconds = bucket.consume()

        if wait_seconds > 0:
            retry_after = int(wait_seconds) + 1  # Round up to whole seconds
            logger.info(
                "Rate limited client %s, retry after %ds", client_ip, retry_after
            )
            return JSONResponse(
                {"error": "Too many requests"},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )

        return await call_next(request)


def find_rate_limiter(app: Any) -> RateLimitMiddleware | None:
    """Walk a built ASGI middleware stack and return the live rate limiter.

    Shed paths (the preload funnel, the proxy's latched-infeasible fast-shed)
    need the live :class:`RateLimitMiddleware` instance to drain the offending
    caller's bucket (admission coupling). ``add_middleware`` does not hand back
    the instance, so locate it by walking the ``middleware_stack`` chain (each
    node exposes its inner app via ``.app``). ``None``-safe for bare scopes.
    """
    node = getattr(app, "middleware_stack", None)
    for _ in range(64):  # bounded — the stack is short; never loop forever
        if node is None:
            return None
        if isinstance(node, RateLimitMiddleware):
            return node
        node = getattr(node, "app", None)
    return None
