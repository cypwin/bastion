"""ASGI middleware for request metrics collection.

Counts every request and how long it took, once its answer has gone out, and
emits to Prometheus metrics via the metrics module (gracefully handles absence
of prometheus-client).

The middleware records:
  - Endpoint: from a fixed set, see :func:`_endpoint`
  - Model: the name the proxy noted when it read the body (:func:`note_model`)
  - Tier: the one the proxy gave the request (:func:`note_tier`), elsewhere from
    the X-Broker-Priority header (defaults to "agent")
  - Duration: from the first byte in to the last byte out, a stream included
  - Status: the one that was sent

It never reads the body itself. It runs before the token gate and before the
size limit, so a body read here for the sake of a label would be held in memory
even when the request is about to be refused.
"""

from __future__ import annotations

import logging
import time

from fastapi import Request
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from bastion.management_gate import MANAGEMENT_PATHS
from bastion.metrics import OTHER, record_request
from bastion.modelname import canonical_model_name
from bastion.openai_compat import TRANSLATED_PATHS

logger = logging.getLogger(__name__)


# Where the proxy leaves the model's name and the tier for the metrics labels.
_MODEL_KEY = "bastion.model"
_TIER_KEY = "bastion.tier"

# Every /api and /v1 path is one catch-all route, so the ones with a label of their
# own are named here. The endpoints in the config come on top.
_PROXIED_PATHS = MANAGEMENT_PATHS | frozenset(TRANSLATED_PATHS) | {
    "/api/generate", "/api/chat", "/api/embed", "/api/embeddings",
    "/api/tags", "/api/ps", "/api/show", "/api/version",
    "/v1/models", "/v1/messages", "/v1/responses",
}


def note_model(request: Request, model: object) -> None:
    """Leave the model's name where :class:`MetricsMiddleware` finds it.

    Only Ollama's own routes carry the label; ``/v1`` calls are counted without.
    """
    if isinstance(model, str) and model and request.url.path.startswith("/api/"):
        request.scope[_MODEL_KEY] = canonical_model_name(model)


def note_tier(request: Request, tier: str) -> None:
    """Leave the tier the proxy gave this request, which a header alone does not tell."""
    request.scope[_TIER_KEY] = str(tier)


def _endpoint(scope: Scope) -> str:
    """The endpoint label: a route's own pattern or a known Ollama path, else ``other``.

    Never the path as it came. Anyone can make up a path, key or no key, and task
    ids and file digests are part of some; each would stay in memory as a series.
    """
    route = getattr(scope.get("route"), "path", None)
    if route is not None and not route.endswith("{path:path}"):
        return route
    path = scope["path"]
    if path.startswith("/api/blobs/"):
        return "/api/blobs"
    config = getattr(getattr(scope.get("app"), "state", None), "config", None)
    if path in _PROXIED_PATHS or config is not None and (
        path in config.proxy.scheduled_endpoints or path in config.proxy.passthrough_endpoints
    ):
        return path
    return OTHER


class MetricsMiddleware:
    """Counts a request, and its duration, when its answer has been sent.

    Plain ASGI around ``send``: Starlette's own middleware class hands back a
    streamed answer when it begins, which counts a minute of tokens as milliseconds.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.monotonic()
        status: int | None = None
        recorded = False

        def record() -> None:
            nonlocal recorded
            if recorded or status is None:
                return
            recorded = True
            record_request(
                endpoint=_endpoint(scope),
                status_code=status,
                duration=time.monotonic() - start,
                model=scope.get(_MODEL_KEY),
                tier=scope.get(_TIER_KEY) or self._extract_tier(Request(scope)),
            )

        async def counting_send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                record()

        try:
            await self.app(scope, receive, counting_send)
        except ClientDisconnect:
            raise  # it left while it was sending: no answer to count, and no fault here
        except Exception:
            status = status or 500  # what the server answers when nothing was sent yet
            raise
        finally:
            record()  # an answer that broke off, or whose client hung up

    def _extract_tier(self, request: Request) -> str:
        """Extract priority tier from X-Broker-Priority header.

        Parameters
        ----------
        request : Request
            Incoming request.

        Returns
        -------
        str
            Priority tier: interactive, agent, pipeline, or background.
            Defaults to "agent" if header missing or invalid.
        """
        tier = request.headers.get("X-Broker-Priority", "agent").lower()

        # Validate against known tiers
        valid_tiers = {"interactive", "agent", "pipeline", "background"}
        if tier not in valid_tiers:
            logger.debug("Invalid tier '%s', defaulting to 'agent'", tier)
            return "agent"

        return tier
