"""Transparent Ollama HTTP proxy with streaming NDJSON passthrough.

This is the core of BASTION — every request to Ollama passes through here.
The proxy intercepts requests, applies safety overrides (use_mmap:false),
and delegates to the scheduler for queue placement.

Streaming is critical: Ollama returns NDJSON (newline-delimited JSON) for
/api/generate and /api/chat when stream=true. The proxy must pass these
chunks through without buffering, or `ollama run` will appear frozen.

Scheduling integration:
  When an enqueue_fn is provided (from server.py), scheduled requests are
  placed in the AffinityQueue and await a grant signal from the Scheduler.
  When no enqueue_fn is set, requests forward directly (passthrough mode).

Implements the use_mmap fix.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import Request, Response
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from starlette.requests import ClientDisconnect
from starlette.types import Message, Receive, Scope, Send

from bastion import audit, metrics, openai_compat
from bastion.auth import carries_own_key
from bastion.circuitbreaker import CircuitBreaker
from bastion.constants import refused_untouched
from bastion.inference_tap import InferenceTapCollector
from bastion.management_gate import HEADER as _MANAGEMENT_HEADER
from bastion.management_gate import (
    ManagementGate,
    noncanonical_reason,
    without_extra_slashes,
)
from bastion.middleware import note_model, note_tier
from bastion.modelname import canonical_model_name, name_fault
from bastion.models import BrokerConfig, PriorityTier, QueuedRequest
from bastion.ratelimit import find_rate_limiter
from bastion.slot import (
    SHUTTING_DOWN,
    WorkStoppedError,
    let_broker_stop,
    note_progress,
    unless_client_leaves,
    unscheduled,
    wait_for_grant,
    without_a_slot,
)
from bastion.vram import NEEDS_MORE_THAN_BUDGET, ModelNotInstalledError, default_num_ctx

logger = logging.getLogger(__name__)

# Headers to NOT forward (hop-by-hop)
_HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "upgrade"}

# Distinct unscheduled /v1 paths counted by name before the rest fold into
# "other", so a client probing random paths cannot grow the counters unbounded.
_MAX_COUNTED_PATHS = 32

# Clients make up model names, so there is an end to the log lines about them.
_MAX_MODELS_SAID = 100

# Printable ASCII except "%", which is escaped so a header value decodes exactly.
_HEADER_SAFE = "".join(chr(c) for c in range(0x20, 0x7F) if chr(c) != "%")


# The names come from clients, so there must be an end to them.
_MAX_NAMED_FIELDS = 50

# What is kept of a header that names something. It goes into the log, the audit file,
# a metric label and the table of agents, and a header has no size limit of its own.
_MAX_HEADER_NAME = 128

# How a client sends a model file, or the order to build a model from it.
_UPLOAD_METHODS = frozenset({"POST", "PUT"})

# The routes that can unload a model, and what they carry when there is nothing to answer.
_NOTHING_ASKED: dict[str, dict[str, Any]] = {
    "/api/generate": {"prompt": ""}, "/api/chat": {"messages": []},
}
_NO_TIME = (0, "0", "0s")  # keep_alive: a number of seconds, or a duration as text

# A client that retries at once must not write one log line per try.
_CARD_REFUSAL_LOG_SECONDS = 60.0

# What a client is told to wait before it asks for an Ollama that is gone again.
OLLAMA_RETRY_AFTER_SECONDS = 5

_monotonic = time.monotonic  # patched in tests

# How long one piece of a streamed answer may wait for its reader. The buffers on
# the way hold many pieces, so a client that is only slow never gets here.
_STALLED_SEND_SECONDS = 30.0

# The status in the records for a client that left before its answer. No one gets it.
_CLIENT_LEFT = 499


def ollama_gone_text(base_url: str) -> str:
    """What to tell a client when nothing listens where Ollama should be."""
    return f"Ollama backend unavailable: BASTION can't reach it. {_start_ollama(base_url)}"


def _start_ollama(base_url: str) -> str:
    return f"Start Ollama at {base_url}, then try again"


def ollama_silent_text(base_url: str) -> str:
    """What to say when Ollama gave no answer, whether it is gone or hangs."""
    return f"Ollama does not answer at {base_url}. Start or restart it, then try again"


def why_call_failed(
    config: BrokerConfig, exc: Exception, label: str = "Ollama backend unavailable",
) -> str:
    """The reason to give for a call to Ollama that failed. Some errors have no text."""
    if isinstance(exc, httpx.ReadTimeout):
        return (
            f"Ollama sent nothing for {config.proxy.inference_timeout_seconds:g} s, "
            "the limit set by proxy.inference_timeout_seconds"
        )
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return ollama_gone_text(config.ollama.base_url)
    return f"{label}: {str(exc) or type(exc).__name__}"


def _note_refusal(grant: asyncio.Event | None, status_code: int, text: str) -> None:
    """Tell the scheduler, before the slot goes back, that the model was not touched."""
    if grant is not None:
        grant.refused = refused_untouched(status_code, text)  # type: ignore[attr-defined]


class _SlotStream(StreamingResponse):
    """A scheduled stream that frees its scheduler slot when the response ends.

    The body generator's ``finally`` alone is not enough: it runs only if the
    generator started and is then finished or closed. A generator cancelled
    mid-send stays parked at its ``yield`` until garbage collection, which a
    reference cycle can put off to a full collection; under
    ``BaseHTTPMiddleware`` every send is a cancellable hand-off, so a client
    that hangs up while queued does exactly this. A body that never starts
    (an ASGI 2.4 server failing the first send) never runs it at all.
    Meanwhile the scheduler waits for its ``inference_timeout + 60s``
    watchdog and Ollama keeps generating. ``release`` runs once, so the
    generator's ``finally`` and this one can both call it.

    A client can also stay connected and stop reading. ``on_stall`` is called when
    one piece has waited too long for it; the response itself goes on waiting.
    """

    def __init__(
        self, content: AsyncIterator[bytes], *,
        release: Callable[[], Awaitable[None]],
        on_stall: Callable[[], None] | None = None, **kwargs: Any,
    ) -> None:
        super().__init__(content, **kwargs)
        self.release = release
        self.on_stall = on_stall

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        on_stall = self.on_stall

        async def timed_send(message: Message) -> None:
            assert on_stall is not None
            timer = asyncio.get_running_loop().call_later(_STALLED_SEND_SECONDS, on_stall)
            try:
                await send(message)
            finally:
                timer.cancel()

        try:
            await super().__call__(scope, receive, send if on_stall is None else timed_send)
        finally:
            await self.release()


class OllamaProxy:
    """Transparent reverse proxy to Ollama backend.

    Parameters
    ----------
    config : BrokerConfig
        Broker configuration.
    enqueue_fn : callable, optional
        Async callback to enqueue a scheduled request. Signature:
        ``async def enqueue(request: QueuedRequest) -> (Event, done_fn, cancel_fn)``
        Returns a triple: grant Event, done callback (inference complete),
        and cancel callback (timeout/abort cleanup).
        If None, requests forward directly to Ollama (no scheduling).
    intent_lookup_fn : callable, optional
        Callback to look up an active intent by intent_id. Signature:
        ``def lookup(intent_id: str) -> Optional[tuple[PriorityTier, List[str]]]``
        Returns (resolved_priority, model_sequence) or None.
    """

    def __init__(
        self,
        config: BrokerConfig,
        enqueue_fn: (
            Callable[
                [QueuedRequest],
                Awaitable[tuple[asyncio.Event, Callable[[], None], Callable[[], None]]],
            ]
            | None
        ) = None,
        record_fn: Callable[..., None] | None = None,
        intent_lookup_fn: Callable[[str], tuple[PriorityTier, list] | None] | None = None,
        thrashing_detector: Any | None = None,
    ) -> None:
        self.config = config
        metrics.know_models(config.models)
        self._backend_url = config.ollama.base_url
        self._enqueue_fn = enqueue_fn
        self._record_fn = record_fn
        self._intent_lookup_fn = intent_lookup_fn
        self._thrashing_detector = thrashing_detector
        # Use configured timeouts
        proxy_cfg = config.proxy
        self._http = httpx.AsyncClient(
            # Ollama is never behind the web proxy the environment may name.
            trust_env=False,
            timeout=httpx.Timeout(
                proxy_cfg.inference_timeout_seconds,
                connect=proxy_cfg.connect_timeout_seconds,
            )
        )
        self._queue_timeout = proxy_cfg.queue_timeout_seconds
        self._scheduled_endpoints = proxy_cfg.scheduled_endpoints
        self._passthrough_endpoints = proxy_cfg.passthrough_endpoints
        self._max_body_bytes = proxy_cfg.max_request_body_bytes
        self._body_limit_exempt_paths = proxy_cfg.body_limit_exempt_paths
        self._start_time = time.time()
        self._requests_served = 0
        self._closing: set[asyncio.Future[None]] = set()  # upstreams on their way out
        self._model_swaps = 0
        self._context_said: set[str] = set()  # models whose context size the log names

        # OpenAI routes (ADR-013): the translated ones are scheduled; every
        # other /v1 inference call is counted so /broker/status can say so.
        self._openai_translation = proxy_cfg.openai_translation
        self._openai_unscheduled = proxy_cfg.openai_unscheduled
        self._openai_unscheduled_counts: dict[str, int] = {}
        self._openai_refused_counts: dict[str, int] = {}
        self._dropped_named: set[tuple[str, str]] = set()

        # Drain-state callable; wired by server.py after the scheduler is built
        # so that _handle_passthrough can reject inference-adjacent requests
        # while management endpoints (/api/tags, /api/show, /api/ps, etc.)
        # continue to serve.  When None, drain has no effect on passthrough.
        self._is_draining_fn: Callable[[], bool] | None = None
        # Why the scheduler is draining; wired alongside _is_draining_fn so a
        # drain 503 names its cause (e.g. a driver update awaiting reboot).
        self._drain_reason_fn: Callable[[], str | None] | None = None

        # ADR-014. Why new work must not reach the card now (it can't be read),
        # or None. Wired by server.py; it reads the last known state and starts
        # no query of its own.
        self._gpu_block_fn: Callable[[], str | None] | None = None
        # Why the card has to rest now (too hot, over its power limit), or None. Also
        # from the last known state. The scheduler looks again after the same time.
        self._gpu_limit_fn: Callable[[], str | None] | None = None
        self._gpu_limit_retry_seconds = config.scheduler.gpu_unsafe_retry_after
        self._card_refusal_log_due = 0.0
        # Whether Ollama runs a model on another machine. Then the card has no part in it.
        self._runs_elsewhere_fn: Callable[[str], Awaitable[bool]] | None = None
        # What holds a model back, for the answer to a queue timeout.
        self._why_waiting_fn: Callable[[str], str | None] | None = None
        # Why a model can never load with this config, for the answer to a refusal.
        self._over_budget_fn: Callable[[str], str | None] | None = None
        # Whether nothing listens on Ollama's address, so that no request can be
        # served. Wired by server.py; it reads the last known state.
        self._ollama_gone_fn: Callable[[], bool] | None = None

        # NH-2 — latch-aware admission. Returns the Retry-After (seconds) for a
        # model whose swap is latched INFEASIBLE (the pinned resident set overruns
        # VRAM), else None. Wired by server.py to the swap brake's peek(). When None,
        # admission is unchanged (doomed requests block until the queue timeout).
        self._latch_retry_after_fn: Callable[[str], float | None] | None = None
        # The words for such a latch, to follow the model's name, or None. Wired with the above.
        self._latch_reason_fn: Callable[[str], str | None] | None = None

        # ADR-012 — strain-shed admission. Returns the Retry-After (seconds)
        # while the strain governor is in a forced cooldown (the card is
        # resting), else None. Model-independent — a cooldown sheds all new
        # inference. Wired by server.py to the governor's shed_retry_after().
        # When None, or when the opt-in cooldown ladder is disabled (the
        # default), admission is unchanged.
        self._strain_retry_after_fn: Callable[[], float | None] | None = None

        # Model-management gate: pull/push/delete/copy/create/blobs need a token
        # from every caller, loopback included (bastion.management_gate).
        self._management_gate = ManagementGate.from_config(config.auth)

        # Circuit breaker for Ollama backend
        cb_config = config.circuit_breaker
        self.circuit_breaker: CircuitBreaker | None = (
            CircuitBreaker(cb_config) if cb_config.enabled else None
        )

    def _over_budget_answer(self, model: str) -> JSONResponse:
        """The 503 for a model that can't load with this config.

        Permanent: retrying cannot help, so no Retry-After and no
        transient-looking 502.
        """
        why = self._over_budget_fn(model) if self._over_budget_fn is not None else None
        return JSONResponse(
            {"error": why or NEEDS_MORE_THAN_BUDGET.format(model=model),
             "reason_code": "vram_budget_exceeded"},
            status_code=503,
        )

    async def handle_request(self, request: Request) -> Response:
        """Route an incoming request to the appropriate handler.

        For scheduled endpoints (/api/generate, /api/chat, /api/embed):
          1. Parse body to extract model name
          2. Inject safety overrides (use_mmap: false)
          3. Detect priority tier from headers / User-Agent
          4. Forward to Ollama (with streaming if requested)

        For passthrough endpoints: forward directly.
        """
        path = request.url.path
        note_tier(request, self._detect_priority(request))

        # A non-canonical path is refused before anything reads it: httpx would
        # resolve dot segments differently from the gate and the route table,
        # so the request Ollama got could skip the gate or the scheduler.
        reason = noncanonical_reason(path)
        if reason is not None:
            target = without_extra_slashes(path, request.url.query)
            if target is not None:
                return RedirectResponse(target)
            logger.warning("Refused %s %s: non-canonical path (%s)", request.method, path, reason)
            return JSONResponse(
                {"error": f"request path refused: {reason}"}, status_code=400,
            )

        # Before the body is read: a refused blob upload is never buffered.
        refusal = self._management_gate.check(request)
        if refusal is not None:
            return refusal

        # Local model imports (/api/blobs/*) carry multi-GB GGUF files, and Ollama's
        # own client sends them with POST. Stream them straight to Ollama instead
        # of buffering: reading the whole body would both trip the limit below AND
        # take up gigabytes on the very process meant to keep the host alive.
        # Imports must not require pausing the broker.
        # Only these routes: having no size limit must not take an inference
        # route around the queue, whatever the config lists.
        exempt = request.method.upper() in _UPLOAD_METHODS and self._is_body_exempt(path)
        if exempt and _is_import_path(path):
            return await self._stream_upload_passthrough(request, path)

        body = await self._read_body(request, None if exempt else self._max_body_bytes)
        if body is None:
            return self._too_large(path, _declared_length(request))

        # Determine if this is a scheduled or passthrough endpoint. Ollama runs a model
        # for a POST only: any other method would make room for nothing, and a picture
        # tag on a web page is enough to send a GET.
        if path in self._scheduled_endpoints and request.method.upper() == "POST":
            return await self._handle_scheduled(request, path, body)
        if path.startswith("/v1/"):
            return await self._handle_openai(request, path, body)
        return await self._handle_passthrough(request, path, body)

    async def _handle_openai(
        self, request: Request, path: str, body: bytes,
    ) -> Response:
        """Schedule a translated OpenAI route; count every other /v1 inference call.

        The three inference routes are rewritten as their native twins and run
        through :meth:`_handle_scheduled`, so they get the queue, the VRAM
        ledger, the swap brake and the same ``use_mmap``/``num_ctx`` injection
        as ``/api``. Reading the model listing and other non-POST calls load
        nothing and stay passthrough.
        """
        method = request.method.upper()
        listing = openai_compat.is_management_path(path)
        if listing and method not in ("GET", "HEAD"):
            # Ollama only lists models here, and so does llama-server, which manages
            # them under /models. A model server that did more here would let a client
            # go around the management token, the queue and the memory budget.
            return self._openai_error(
                f"{method} {path} is refused: this broker loads and unloads models "
                "itself. Use POST /broker/preload or POST /broker/unload.",
                403, code="model_management",
            )
        if listing or method != "POST":
            return await self._handle_passthrough(request, path, body)
        if not (self._openai_translation and path in openai_compat.TRANSLATED_PATHS):
            return await self._handle_unscheduled_openai(request, path, body)
        try:
            call = openai_compat.to_native(path, json.loads(body) if body else {})
        except openai_compat.TranslationError as exc:
            return self._openai_error(str(exc), 400, param=exc.param)
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
            return self._openai_error("Invalid JSON body", 400)
        except (ValueError, TypeError, AttributeError) as exc:
            # A wrongly shaped field the translator does not check by name. It is
            # still the client's request at fault: a 400, never a 500 the OpenAI
            # SDK would retry.
            logger.warning("Malformed %s request: %s: %s", path, type(exc).__name__, exc)
            return self._openai_error("Malformed request body", 400)
        self._name_dropped_fields(path, call.ignored)
        result = await self._handle_scheduled(
            request, call.native_path, json.dumps(call.payload).encode(), openai=call,
        )
        return self._as_openai_error(result)

    def _name_dropped_fields(self, path: str, fields: tuple[str, ...]) -> None:
        """Say once which fields of a translated request have no effect here."""
        for field in fields:
            seen = (path, field[:64])
            if seen in self._dropped_named or len(self._dropped_named) >= _MAX_NAMED_FIELDS:
                continue
            self._dropped_named.add(seen)
            logger.warning(
                "%r in a %s request is not passed on and has no effect "
                "(said once per field)", field[:64], path,
            )

    async def _handle_unscheduled_openai(
        self, request: Request, path: str, body: bytes,
    ) -> Response:
        """Forward (or refuse) a /v1 inference call the scheduler never sees."""
        if self._openai_unscheduled == "refuse":
            _bump(self._openai_refused_counts, path)
            if self._openai_translation:
                scheduled = ", ".join(sorted(openai_compat.TRANSLATED_PATHS))
                message = f"{path} is refused by this broker; use {scheduled}"
            else:
                message = (
                    f"{path} is refused: this broker has OpenAI-route translation "
                    "off (proxy.openai_translation: false)"
                )
            # 403, not 503: the refusal is permanent policy, and the OpenAI and
            # Anthropic SDKs retry every 503.
            return self._openai_error(message, 403, code="unscheduled_route")
        return await self._handle_passthrough(request, path, body)

    def _count_unscheduled(self, path: str) -> None:
        """Count a /v1 inference call that goes to Ollama around the scheduler."""
        if _bump(self._openai_unscheduled_counts, path):
            logger.warning(
                "Unscheduled OpenAI-route traffic on %s: forwarded with no queue, "
                "VRAM booking, swap brake, use_mmap or num_ctx (counted on "
                "/broker/status)", path,
            )

    def management_gate_status(self) -> dict[str, Any]:
        """The ``management_gate`` block of ``/broker/status``."""
        return self._management_gate.status()

    def openai_routes_status(self) -> dict[str, Any]:
        """The ``openai_routes`` block of ``/broker/status``."""
        unscheduled = sum(self._openai_unscheduled_counts.values())
        warning: str | None = None
        if not self._openai_translation and self._openai_unscheduled == "refuse":
            warning = (
                "OpenAI-route translation is off and the refuse policy is on: "
                "every /v1 inference request is refused"
            )
        elif not self._openai_translation:
            warning = (
                "OpenAI-route translation is off: /v1 inference bypasses the "
                "scheduler, the VRAM ledger and the swap brake"
            )
        elif unscheduled:
            paths = ", ".join(sorted(self._openai_unscheduled_counts))
            warning = (
                f"{unscheduled} /v1 request(s) bypassed the scheduler, the VRAM "
                f"ledger and the swap brake: {paths}"
            )
        return {
            "translation": self._openai_translation,
            "translated_routes": (
                sorted(openai_compat.TRANSLATED_PATHS) if self._openai_translation else []
            ),
            "unscheduled_policy": self._openai_unscheduled,
            "unscheduled_requests": unscheduled,
            "unscheduled_by_path": dict(self._openai_unscheduled_counts),
            "refused_by_path": dict(self._openai_refused_counts),
            "warning": warning,
        }

    @staticmethod
    def _openai_error(
        message: str, status: int, code: str | None = None, param: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> JSONResponse:
        return JSONResponse(
            openai_compat.error_envelope(message, status, code=code, param=param),
            status_code=status, headers=headers,
        )

    def _as_openai_error(
        self, result: StreamingResponse | JSONResponse,
    ) -> StreamingResponse | JSONResponse:
        """Re-shape one of the broker's own refusals into OpenAI's error envelope.

        Drain, queue-timeout, thrashing and shed answers are built for /api as
        ``{"error": "<text>", "reason_code": ...}``. The status and headers
        (``Retry-After``) stay; ``reason_code`` becomes the envelope's ``code``.
        """
        if not isinstance(result, JSONResponse) or result.status_code < 400:
            return result
        try:
            body = json.loads(bytes(result.body))
        except (json.JSONDecodeError, TypeError):
            return result
        if not isinstance(body, dict) or not isinstance(body.get("error"), str):
            return result  # already an envelope (translated upstream error)
        headers = {
            k: v for k, v in result.headers.items()
            if k.lower() not in ("content-length", "content-type")
        }
        return self._openai_error(
            body["error"], result.status_code,
            code=body.get("reason_code"), headers=headers,
        )

    @staticmethod
    async def _read_body(request: Request, limit: int | None) -> bytes | None:
        """The request body, or ``None`` when it is over the size limit.

        Too large a body is never held: one that says so is not read at all, and
        one that does not say its length is dropped as soon as it passes the limit.
        """
        if limit is None:
            return await request.body()
        declared = _declared_length(request)
        if declared is not None:
            if declared > limit:
                return None
            body = await request.body()
            return body if len(body) <= limit else None
        pieces: list[bytes] = []
        size = 0
        async for piece in request.stream():
            size += len(piece)
            if size > limit:
                return None
            pieces.append(piece)
        return b"".join(pieces)

    def _too_large(self, path: str, declared: int | None) -> JSONResponse:
        size = f"{declared} bytes, " if declared is not None else ""
        message = (
            f"Request body too large ({size}max {self._max_body_bytes}); "
            "proxy.max_request_body_bytes in BASTION's config sets the limit"
        )
        if path.startswith("/v1/"):
            return self._openai_error(message, 413)
        return JSONResponse({"error": message}, status_code=413)

    def _is_body_exempt(self, path: str) -> bool:
        """True if ``path`` is a local model-import upload exempt from the body cap."""
        return any(path.startswith(p) for p in self._body_limit_exempt_paths)

    async def _handle_scheduled(
        self, request: Request, path: str, body: bytes,
        openai: openai_compat.NativeCall | None = None,
    ) -> StreamingResponse | JSONResponse:
        """Handle a request that may trigger model loading.

        If an enqueue_fn is set, the request is placed in the scheduler queue
        and this coroutine blocks until the scheduler grants it (model is loaded
        and ready). Otherwise, forwards directly to Ollama.

        ``openai`` is set when ``body`` is a translated OpenAI request: ``path``
        is then its native twin, and the answer is rewritten back.
        """
        # Parse body to extract model name and streaming flag
        try:
            payload = json.loads(body) if body else {}
        except (ValueError, RecursionError):  # not JSON, not UTF-8, or too deep
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse(
                {"error": "The request body must be a JSON object"}, status_code=400,
            )

        # Ollama reads field names in any case and takes the last of two, so a C#
        # program may send Model and Options. The broker has to see what Ollama will.
        payload = {name.casefold(): value for name, value in payload.items()}
        fault = _field_fault(payload)
        if fault is not None:
            return JSONResponse({"error": fault}, status_code=400)

        model = payload.get("model") or ""
        note_model(request, model)
        # Ollama streams unless told not to, and reads null as "not set"; a translated
        # call says which it is.
        is_streaming = (
            openai.stream if openai is not None else payload.get("stream") is not False
        )
        # /broker/recent and the audit trail name the path the client called.
        client_path = openai.client_path if openai is not None else path

        # --- Complexity-based model routing ---
        routing_meta: dict[str, str] | None = None
        task_complexity = (
            request.headers.get("x-task-complexity", "").lower().strip()[:_MAX_HEADER_NAME]
        )
        agent_id = request.headers.get("x-agent-id", "")[:_MAX_HEADER_NAME]

        if task_complexity and self.config.complexity_routing.enabled:
            if task_complexity == "complex":
                return JSONResponse(
                    {
                        "error": (
                            "This broker refuses requests marked complex "
                            "(complexity_routing.enabled)"
                        ),
                        "complexity": "complex",
                    },
                    status_code=422,
                )

            route_model = self.config.complexity_routing.routes.get(task_complexity)
            if route_model and (
                not model or self.config.complexity_routing.override_explicit
            ):
                original_model = model
                model = route_model
                payload["model"] = model
                routing_meta = {
                    "requested": original_model,
                    "routed": model,
                    "reason": f"complexity-{task_complexity}",
                }
                logger.info(
                    "Complexity routing: %s -> %s (complexity=%s, agent=%s)",
                    original_model, model, task_complexity, agent_id or "unknown",
                )
            elif route_model:
                # Explicit client model wins; record the skipped route for audit.
                routing_meta = {
                    "requested": model,
                    "routed": model,
                    "reason": f"complexity-{task_complexity}-skipped-explicit-model",
                }
                logger.info(
                    "Complexity routing skipped: explicit model %s kept "
                    "(complexity=%s, agent=%s)",
                    model, task_complexity, agent_id or "unknown",
                )

        # Ollama refuses this too, but only once the scheduler has made room for it.
        if not model.strip() and self._enqueue_fn is not None:
            return JSONResponse({"error": "model is required"}, status_code=400)

        # A cloud model needs no place on the card, so it waits for nothing here.
        elsewhere = self._runs_elsewhere_fn is not None and await self._runs_elsewhere_fn(model)
        if elsewhere and self._is_draining_fn is not None and self._is_draining_fn():
            return self._draining_response()

        # Record the request for per-agent thrashing detection
        if self._thrashing_detector and agent_id and not elsewhere:
            self._thrashing_detector.record_request(agent_id, canonical_model_name(model))
            verdict = self._thrashing_detector.check(agent_id)
            if verdict.level == "halt":
                return JSONResponse(
                    {
                        "error": "Pipeline suspended — swap thrashing detected",
                        "swap_ratio": round(verdict.swap_ratio, 2),
                        "window_size": verdict.window_size,
                        "estimated_overhead_seconds": round(verdict.estimated_penalty_seconds, 1),
                        "cooloff_seconds": self.config.thrashing_detection.cooloff_seconds,
                        "suggestion": (
                            "Reorganize calls to batch by model. "
                            "Current pattern causes ~14s GPU penalty per swap."
                        ),
                    },
                    status_code=429,
                    headers={"Retry-After": str(max(1, math.ceil(verdict.cooloff_remaining)))},
                )
            if verdict.level == "warn":
                routing_meta = routing_meta or {}
                routing_meta["_thrashing_warn"] = (
                    f"swap_ratio={verdict.swap_ratio:.2f}; "
                    f"estimated_overhead_seconds={verdict.estimated_penalty_seconds:.0f}; "
                    'suggestion="batch requests by model to reduce swap penalties"'
                )
                audit.emit(audit.EVENT_THRASHING, {
                    "agent_id": agent_id,
                    "verdict": "warn",
                    "swap_ratio": round(verdict.swap_ratio, 2),
                    "window_size": verdict.window_size,
                    "estimated_penalty_seconds": round(verdict.estimated_penalty_seconds, 1),
                })

        # Inject overrides (use_mmap: shared rule, see RequestOverrides.with_use_mmap)
        options = (
            payload.get("options") or {} if elsewhere
            else self.config.request_overrides.with_use_mmap(payload.get("options"))
        )

        # Inject default num_ctx if client didn't set one. LangChain sends every
        # option it knows, null where nobody set it, and Ollama skips a null.
        if options.get("num_ctx") is None and not elsewhere:
            num_ctx = default_num_ctx(self.config, model)
            if num_ctx is not None:
                options["num_ctx"] = num_ctx
                self._say_context_size(model, num_ctx)

        if options:
            payload["options"] = options

        # ctx-utilization denominator (spec 5.4 precedence chain): the request's
        # own options.num_ctx wins, else the value injected above (per-model
        # default_num_ctx, else request_overrides.default_num_ctx), else None ->
        # the tap reports ctx_utilization=None rather than a misleading ratio.
        injected_num_ctx = options.get("num_ctx")

        # Detect priority tier
        tier = self._detect_priority(request)
        base_priority = tier.base_priority(self.config.priorities)

        logger.info(
            "→ %s model=%s stream=%s priority=%s client=%s",
            path, model, is_streaming, tier.value,
            request.headers.get("user-agent", "unknown")[:50],
        )

        # Re-encode the modified payload
        modified_body = json.dumps(payload).encode()

        # If scheduler is active, enqueue and await grant
        grant_event: asyncio.Event | None = None
        done_fn: Callable[[], None] | None = None
        queue_wait_seconds = 0.0

        def note_outcome(status_code: int) -> None:
            """Tell the scheduler, before the slot goes back, that this one failed."""
            if status_code >= 400 and grant_event is not None:
                grant_event.failed = True  # type: ignore[attr-defined]

        unload = _bare_unload(path, payload)
        if unload is not None:
            modified_body = json.dumps(unload).encode()
        if unload is not None or elsewhere or self._enqueue_fn is None:
            # It takes no slot, but a stop has to know of it.
            grant_event = asyncio.Event()
            unscheduled.add(grant_event)
            done_fn = functools.partial(unscheduled.discard, grant_event)
        else:
            # Without Ollama the scheduler grants nothing, so waiting helps nobody.
            refusal = self._refused_without_ollama()
            if refusal is not None:
                return refusal
            # ADR-012 — strain shed: while the governor is in a forced cooldown
            # the card is deliberately resting, so shed new inference with a
            # Retry-After instead of queueing it. Global (model-independent) and
            # a no-op unless the opt-in cooldown ladder is enabled and active.
            if self._strain_retry_after_fn is not None:
                strain_retry = self._strain_retry_after_fn()
                if strain_retry is not None:
                    limiter = find_rate_limiter(request.scope.get("app"))
                    if limiter is not None:
                        # Same anti-hot-retry coupling as the latch shed below.
                        limiter.throttle(limiter._get_client_ip(request), model)
                    logger.warning(
                        "Strain-shedding '%s': GPU cooling under sustained load "
                        "— 503 Retry-After %.0fs", model, strain_retry,
                    )
                    return JSONResponse(
                        {
                            "error": "GPU cooling under sustained load — retry shortly",
                            "reason_code": "strain_cooldown_shed",
                        },
                        status_code=503,
                        headers={"Retry-After": str(max(1, int(strain_retry) + 1))},
                    )
            # NH-2 — model-aware fast-shed: a latched-INFEASIBLE model is provably
            # unservable until the pinned resident set changes. Return 503 + a
            # latch-derived Retry-After immediately rather than enqueuing a doomed
            # request that would only block until the queue timeout (504). Co-resident
            # / feasible models are never latched, so they pass straight through.
            if self._latch_retry_after_fn is not None:
                latch_retry = self._latch_retry_after_fn(model)
                if latch_retry is not None:
                    # Admission coupling (same contract as the preload funnel):
                    # drain this caller's rate-limit bucket so a client that
                    # ignores Retry-After cannot hot-retry the fast-shed into a
                    # CPU busy-loop — a shed must never be a FASTER retry path.
                    limiter = find_rate_limiter(request.scope.get("app"))
                    if limiter is not None:
                        limiter.throttle(limiter._get_client_ip(request), model)
                    return self._latched_response(model, latch_retry)
            queued = QueuedRequest(
                model=model,
                endpoint=path,
                body=modified_body,
                priority=base_priority,
                base_priority=base_priority,
                tier=tier,
                client_info=request.headers.get("user-agent", "unknown")[:80],
            )

            try:
                grant_event, done_fn, cancel_fn = await self._enqueue_fn(queued)
            except ModelNotInstalledError as exc:
                return JSONResponse({"error": str(exc)}, status_code=exc.status)
            except RuntimeError as exc:
                if "Draining" in str(exc):
                    logger.warning("Drain mode — rejecting request for model '%s'", model)
                    return self._draining_response()
                logger.error("Queue full — rejecting request for model '%s'", model)
                return JSONResponse(
                    {"error": "Broker queue full — try again later"},
                    status_code=503,
                )
            except Exception:
                # A non-RuntimeError from _enqueue_fn is a programming bug
                # or genuine infrastructure failure — NOT a queue-full
                # signal. Log with traceback so operators see the real
                # cause, and surface 500 so clients distinguish 'broker
                # bug, retrying won't help' from 503 'try again later'.
                logger.error(
                    "Unexpected error from enqueue_fn for model '%s'",
                    model, exc_info=True,
                )
                return JSONResponse(
                    {"error": "Internal broker error", "reason_code": "internal_error"},
                    status_code=500,
                )

            # Wait for scheduler to grant this request (model loaded and ready)
            try:
                if not await wait_for_grant(
                    grant_event, self._queue_timeout, self._ollama_gone_fn, request,
                ):
                    cancel_fn()
                    logger.warning("Request %s released: Ollama is gone", queued.id)
                    return self._unreachable_response(503)
            except ClientDisconnect:
                cancel_fn()
                logger.info("Request %s dropped: its client left the queue", queued.id)
                return _client_left()
            except asyncio.CancelledError:
                cancel_fn()  # never dispatched for nobody
                raise
            except TimeoutError:
                cancel_fn()  # Remove from queue + pending grants + pending completions
                logger.warning(
                    "Request %s timed out in queue after %.0fs",
                    queued.id, self._queue_timeout,
                )
                blocked = self._gpu_block_fn() if self._gpu_block_fn is not None else None
                if blocked is None and self._why_waiting_fn is not None:
                    blocked = self._why_waiting_fn(model)
                waited = "Request timed out waiting in scheduler queue"
                return JSONResponse(
                    {"error": f"{waited}. {blocked}" if blocked else waited},
                    status_code=504,
                )

            # A grant set by the queue sweeper is a rejection, not a grant:
            # the scheduler never intended this request to run. Forwarding
            # here would dispatch to Ollama (incrementing in-flight
            # counters) for a request that was swept as stale.
            if getattr(grant_event, "swept", False):
                logger.warning(
                    "Request %s was swept from the queue — rejecting", queued.id,
                )
                return JSONResponse(
                    {"error": "Request swept from scheduler queue after staleness TTL"},
                    status_code=504,
                )

            # Same unmarked-grant class as the sweep: a grant set by
            # _dispatch_error_cleanup means dispatch FAILED — forwarding would
            # hit Ollama (and bump in-flight counters) for a request the
            # scheduler could not dispatch.
            rejection = getattr(grant_event, "rejected", None)
            if rejection:
                logger.warning(
                    "Request %s grant was rejected (%s) — not forwarding",
                    queued.id, rejection,
                )
                if rejection == SHUTTING_DOWN:
                    return self._draining_response()
                if rejection == "exceeds_vram_budget":
                    return self._over_budget_answer(model)
                if rejection == "kept_out" and self._latch_retry_after_fn is not None:
                    return self._latched_response(model, self._latch_retry_after_fn(model) or 0.0)
                return JSONResponse(
                    {"error": f"Scheduler dispatch failed ({rejection}); retry later"},
                    status_code=502,
                )

            logger.debug("Request %s granted by scheduler", queued.id)
            queue_wait_seconds = queued.age_seconds

        # Check circuit breaker before forwarding
        if self.circuit_breaker and self.circuit_breaker.state == "open":
            note_outcome(503)
            if done_fn:
                done_fn()
            return self._unreachable_response(503)

        # Forward to Ollama
        target_url = f"{self._backend_url}{path}"
        dispatch_start = time.time()

        # The name the scheduler's own metrics and audit events carry, so the two
        # can be joined. The client's spelling is in the body, for Ollama.
        label = canonical_model_name(model) if model else model

        # Source attribution for /broker/recent: declared identity
        # (X-Agent-ID) wins; otherwise fall back to the User-Agent product
        # token (e.g. "ollama/0.5.1" -> "ollama"). The broker only knows
        # what clients declare — process/terminal sniffing is deliberately
        # not attempted (connection pooling and SOCKS paths misattribute).
        _ua = request.headers.get("user-agent", "")
        source = agent_id or _ua.split("/", 1)[0].strip()[:24] or None

        # Per-request inference tap (spec 5.4): O(1)/chunk, never buffers. The
        # streaming generator feeds on_chunk(); the non-streaming path feeds
        # on_complete_response(). At true completion the six derived signals
        # (decode/prefill tps, ttft, ctx-utilization, eval/prompt counts) are
        # threaded into record_recent_request. Each is None when unmeasurable
        # (cache hit, missing field, no num_ctx) — never a misleading 0.
        inference_tap = InferenceTapCollector(injected_num_ctx=injected_num_ctx)

        audit_details: dict[str, Any] = {
            "model": label,
            "endpoint": client_path,
            "tier": tier.value,
            "queue_wait_seconds": round(queue_wait_seconds, 3),
            "streaming": is_streaming,
        }
        if agent_id:
            audit_details["agent_id"] = agent_id
        if task_complexity:
            audit_details["task_complexity"] = task_complexity
        if routing_meta and "reason" in routing_meta:
            audit_details["model_requested"] = routing_meta["requested"]
            audit_details["model_routed"] = routing_meta["routed"]
            audit_details["routing_reason"] = routing_meta["reason"]
            audit_details["routing_applied"] = (
                routing_meta["requested"] != routing_meta["routed"]
            )
        else:
            # routing_meta may exist with only _thrashing_warn (no routing)
            audit_details["routing_applied"] = False

        def record_complete(status_code: int) -> None:
            # Record for /broker/recent + /broker/latency at TRUE completion:
            # duration_s is measured from dispatch_start to *now*, so for
            # streaming requests the caller must invoke this after the last
            # byte (the generator's finally), not when the response object is
            # constructed — otherwise streaming durations collapse to ~0.
            # A client that left after the first piece says nothing about the model.
            if status_code != _CLIENT_LEFT or inference_tap.first_chunk_time is None:
                note_outcome(status_code)
            try:
                audit.emit(audit.EVENT_REQUEST_COMPLETE, {
                    **audit_details,
                    "status_code": status_code,
                    "dispatch_duration_seconds": round(time.time() - dispatch_start, 3),
                })
            except Exception:
                # The answer is there and its slot has to go back all the same.
                logger.exception("The audit line for a finished request is lost")
            if self._record_fn is None:
                return
            ttft_s: float | None = None
            if inference_tap.first_chunk_time is not None:
                ttft_s = max(0.0, inference_tap.first_chunk_time - dispatch_start)
            self._record_fn(
                model=label,
                endpoint=client_path,
                tier=tier.value,
                queue_wait_s=queue_wait_seconds,
                duration_s=time.time() - dispatch_start,
                status_code=status_code,
                streaming=is_streaming,
                source=source,
                prefill_tps=inference_tap.prefill_tps,
                decode_tps=inference_tap.decode_tps,
                ttft_s=ttft_s,
                ctx_utilization=inference_tap.ctx_utilization,
                eval_count=inference_tap.eval_count,
                prompt_eval_count=inference_tap.prompt_eval_count,
            )

        result: StreamingResponse | JSONResponse | None = None
        try:
            if is_streaming:
                # Pass done_fn into the stream so it signals completion as it ends
                result = await self._stream_response(
                    request, target_url, modified_body, label, path, tier,
                    done_fn=done_fn, routing_meta=routing_meta,
                    record_fn=record_complete, dispatch_start=dispatch_start,
                    inference_tap=inference_tap, openai=openai, grant_event=grant_event,
                )
                done_fn = None  # The stream owns done_fn now; prevent double-call in finally
            else:
                result = await self._forward_response(
                    request, target_url, modified_body, label, path, tier,
                    routing_meta=routing_meta, inference_tap=inference_tap,
                    openai=openai, grant_event=grant_event,
                )
        finally:
            # Non-streaming: call done_fn here (after _forward_response returns).
            # Streaming: done_fn was handed to the stream; only call here if
            # _stream_response itself raised before the stream took ownership.
            if done_fn:
                note_outcome(500 if result is None else result.status_code)
                done_fn()

        # Record for /broker/recent and the audit log. A stream does that when it
        # ends, with its real duration and status; a whole answer has ended now.
        if not is_streaming:
            record_complete(getattr(result, "status_code", 200))

        return result

    # Endpoints that stream NDJSON progress (model pull/push/create).
    # These must be proxied with streaming, not buffered.
    _STREAMING_PASSTHROUGH = {"/api/pull", "/api/push", "/api/create"}

    def _latched_response(self, model: str, retry_after: float) -> JSONResponse:
        """The 503 for a model that has no place until what is loaded changes."""
        if self._over_budget_fn is not None and self._over_budget_fn(model):
            return self._over_budget_answer(model)
        held = self._latch_reason_fn(model) if self._latch_reason_fn else None
        reason = held or "demand exceeds VRAM capacity"
        logger.warning(
            "Fast-shedding '%s': %s — 503 Retry-After %.0fs", model, reason, retry_after,
        )
        return JSONResponse(
            {"error": f"model '{model}' {reason}", "reason_code": "swap_brake_shed"},
            status_code=503,
            headers={"Retry-After": str(max(1, int(retry_after) + 1))},
        )

    def _draining_response(self) -> JSONResponse:
        """The 503 for a request refused because the broker is draining.

        The cause is in the message itself: Ollama's clients show no other field, and
        OpenAI's envelope has none for it.
        """
        reason = self._drain_reason_fn() if self._drain_reason_fn is not None else None
        ollama = reason is not None and "Ollama unreachable" in reason
        cause = f": {reason}" if reason else ""
        advice = _start_ollama(self._backend_url) if ollama else "Try again later"
        return JSONResponse(
            {
                "error": f"BASTION is draining and takes no new work{cause}. {advice}",
                "reason_code": "draining",
                "reason": reason,
            },
            status_code=503,
        )

    def _unreachable_response(self, status_code: int) -> JSONResponse:
        """The answer when nothing listens where Ollama should be."""
        retry = {"Retry-After": str(OLLAMA_RETRY_AFTER_SECONDS)} if status_code == 503 else None
        return JSONResponse(
            {
                "error": ollama_gone_text(self._backend_url),
                "reason_code": "ollama_unreachable",
            },
            status_code=status_code, headers=retry,
        )

    def _refused_without_ollama(self) -> JSONResponse | None:
        """The 503 for a request no Ollama is there to serve, or ``None``."""
        gone = self._ollama_gone_fn is not None and self._ollama_gone_fn()
        if gone or (self.circuit_breaker and self.circuit_breaker.state == "open"):
            return self._unreachable_response(503)
        return None

    async def _failed_call(self, exc: Exception) -> JSONResponse:
        """The answer for a call to Ollama that failed; the breaker is told as well.

        Over the time limit is not the same as gone: a long answer sent in one piece
        looks like that, and it must not count towards refusing everyone's requests.
        A client that left and an end the broker itself made are not Ollama's doing.
        """
        if isinstance(exc, ClientDisconnect):
            return _client_left()
        if isinstance(exc, WorkStoppedError):
            return JSONResponse({"error": str(exc), "reason_code": "stopped"}, status_code=503)
        error = why_call_failed(self.config, exc)
        if not _ollama_failed(exc):
            return JSONResponse({"error": error}, status_code=502)
        if isinstance(exc, httpx.ReadTimeout):
            if self.circuit_breaker:
                await self.circuit_breaker.record_no_answer()
            return JSONResponse(
                {"error": error, "reason_code": "inference_timeout"}, status_code=504,
            )
        if self.circuit_breaker:
            await self.circuit_breaker.record_failure()
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
            return self._unreachable_response(502)
        return JSONResponse({"error": error}, status_code=502)

    async def _failed_line(self, exc: Exception) -> bytes:
        """The same as a last line, for an answer whose status has gone out already."""
        failure = await self._failed_call(exc)
        return json.dumps({"error": json.loads(bytes(failure.body))["error"]}).encode() + b"\n"

    async def _handle_passthrough(
        self, request: Request, path: str, body: bytes,
    ) -> Response:
        """Forward request to Ollama without scheduling.

        UNBRAKED PATH NOTE (NH-6): passthrough endpoints bypass the scheduler, the
        load serializer, AND the swap-velocity brake by design — they are management
        / observability calls (``/api/tags``, ``/api/ps``, ``/api/show`` …) that do
        not increase residency, so there is no cold load to bound. The brake
        governs only *scheduled* residency-increasing loads (the swap path + both
        ``/broker/preload`` routes, which all hold the serializer). A request that
        *would* trigger a cold load must therefore be a SCHEDULED endpoint, never a
        passthrough one — the funnel regression test guards that any model-loading
        ``/api/generate`` holds the serializer.
        """
        # Drain mode: reject anything not in the operator-configured management
        # set.  This catches inference-adjacent endpoints that fall through to
        # passthrough by default (e.g., /api/embeddings plural), while keeping
        # /api/tags, /api/ps, /api/show etc. available so operators can still
        # observe state during a drain.
        if (
            self._is_draining_fn is not None
            and self._is_draining_fn()
            and path not in self._passthrough_endpoints
        ):
            return self._draining_response()

        target_url = f"{self._backend_url}{path}"
        method = request.method.upper()
        if method == "POST":
            _note_model_in(request, body)

        # A POST outside the management set runs a model, and it never meets the
        # scheduler that would hold it back (ADR-014). /api/push is the exception.
        if (
            method == "POST"
            and path not in self._passthrough_endpoints
            and path not in self._STREAMING_PASSTHROUGH
        ):
            refusal = self._refused_for_the_card(path)
            if refusal is not None:
                return refusal
            if path.startswith("/v1/"):
                self._count_unscheduled(path)

        if path.startswith("/v1/"):
            return await self._relay_openai(request, target_url, body)

        # Streaming passthrough for long-running NDJSON endpoints
        if path in self._STREAMING_PASSTHROUGH and method == "POST":
            return await self._stream_passthrough(request, target_url, body)

        try:
            headers = self._forward_headers(request)
            with without_a_slot() as grant:
                resp = await unless_client_leaves(request, self._http.request(
                    method, target_url, content=body, headers=headers,
                ), grant)
            self._requests_served += 1

            # Cache /api/tags response for graceful degradation
            if path == "/api/tags" and resp.status_code == 200:
                with contextlib.suppress(Exception):
                    tags = resp.json()
                    if self.circuit_breaker:
                        self.circuit_breaker.set_cached_tags(tags)
                    metrics.know_models(m["name"] for m in tags["models"])

            # Record success for circuit breaker
            if self.circuit_breaker:
                await self.circuit_breaker.record_success()

            return _as_sent(resp, method)
        except Exception as e:
            _log_end(f"Passthrough to {target_url}", e)
            failure = await self._failed_call(e)

            # Graceful degradation: serve cached /api/tags when Ollama is down
            if path == "/api/tags" and self.circuit_breaker:
                cached = self.circuit_breaker.get_cached_tags()
                if cached:
                    logger.info("Serving cached /api/tags response (Ollama unavailable)")
                    return JSONResponse(content=cached, status_code=200)

            return failure

    def _refused_for_the_card(self, path: str) -> JSONResponse | None:
        """The answer to a request that skips the scheduler while the card can't take it.

        The scheduler would hold it until the card can be read and is back under its
        limits. Here there is no queue to wait in, so it is refused at once (ADR-014).
        """
        code, headers = "gpu_unreadable", None
        reason = self._gpu_block_fn() if self._gpu_block_fn is not None else None
        if reason is None:
            limit = self._gpu_limit_fn() if self._gpu_limit_fn is not None else None
            if limit is None:
                return None
            wait = self._gpu_limit_retry_seconds
            code, headers = "gpu_unsafe", {"Retry-After": str(wait)}
            reason = (
                f"{limit}. {path} skips the queue, so it is refused instead of held back;"
                f" try again in {wait} s"
            )
        now = _monotonic()
        if now >= self._card_refusal_log_due:
            self._card_refusal_log_due = now + _CARD_REFUSAL_LOG_SECONDS
            logger.warning("Refused %s (said once a minute at most): %s", path, reason)
        if path.startswith("/v1/"):
            return self._openai_error(reason, 503, code=code, headers=headers)
        return JSONResponse(
            {"error": reason, "reason_code": code}, status_code=503, headers=headers,
        )

    async def _relay_openai(
        self, request: Request, url: str, body: bytes,
    ) -> StreamingResponse | JSONResponse:
        """Pass a ``/v1`` answer on as Ollama sends it: status, type and bytes.

        Coding agents stream on ``/v1/messages`` and ``/v1/responses`` and act on
        each event, and other routes answer with sound or pictures. So nothing is
        parsed or held back here. The answer is built only when Ollama's own has
        begun, so an error keeps its status.
        """
        stream_cm = self._http.stream(
            request.method.upper(), url, content=body, headers=self._forward_headers(request),
        )
        try:
            with without_a_slot() as grant:
                resp = await _begin(stream_cm, request, grant)
        except Exception as e:
            _log_end(f"Passthrough to {url}", e)
            failure = await self._failed_call(e)
            return self._openai_error(
                json.loads(bytes(failure.body))["error"], failure.status_code,
            )
        return self._relay(stream_cm, resp, url, v1=True)

    async def _stream_passthrough(
        self, request: Request, url: str, body: bytes,
    ) -> StreamingResponse | JSONResponse:
        """Stream a passthrough response (for /api/pull and /api/push).

        /api/create comes here only when the config takes it off the list of paths
        without a size limit; else :meth:`_stream_upload_passthrough` has it.

        These endpoints return NDJSON progress updates over long-running
        operations (model downloads can be tens of GB). Buffering the full
        response would make the client appear frozen.

        The answer is built only when Ollama's own has begun: a script that asked
        for no stream reads the status alone, and must not take a failed download
        for a finished one. Without a stream it begins when the work is done, so only
        the connect has a time limit; a client that leaves or a stop ends it.
        """
        stream_cm = self._http.stream(
            "POST", url, content=body, headers=self._forward_headers(request),
            timeout=httpx.Timeout(None, connect=self.config.proxy.connect_timeout_seconds),
        )
        try:
            with without_a_slot() as grant:
                resp = await _begin(stream_cm, request, grant)
        except Exception as e:
            _log_end(f"Streaming passthrough to {url}", e)
            self._requests_served += 1
            return await self._failed_call(e)
        return self._relay(stream_cm, resp, url)

    async def _stream_upload_passthrough(
        self, request: Request, path: str,
    ) -> StreamingResponse | JSONResponse:
        """Forward a large model-import upload without buffering its body.

        ``ollama create`` POSTs multi-GB GGUF files to ``/api/blobs/*``. The
        default passthrough path reads the whole body into memory, on the process
        whose job is to keep the host alive. This path instead streams the request
        body straight to Ollama (``request.stream()`` → chunked transfer), and
        streams the answer back. The ``Content-Length`` header is dropped by
        ``_forward_headers`` so httpx frames the upload as chunked.

        The answer is built only when Ollama's own has begun, so its status gets
        through: a file that arrived damaged is a 400, and a client that was told
        200 would go on to use a file that is not there. Building a model without a
        stream begins its answer when the work is done, so the wait for it has no time
        limit; a client that leaves or a stop ends it.
        """
        # Drain mode mirrors _handle_passthrough: only endpoints in the operator
        # management set stay open. Blob sub-paths (/api/blobs/sha256:…) are not
        # in that set, so imports are refused mid-drain — consistent with today.
        if (
            self._is_draining_fn is not None
            and self._is_draining_fn()
            and path not in self._passthrough_endpoints
        ):
            return self._draining_response()

        target_url = f"{self._backend_url}{path}"
        begun, whole = False, asyncio.Event()

        async def pieces() -> AsyncIterator[bytes]:
            nonlocal begun
            async for piece in request.stream():
                yield piece
                begun = begun or bool(piece)
            whole.set()

        stream_cm = self._http.stream(
            request.method.upper(), target_url,
            content=pieces(), headers=self._forward_headers(request),
            timeout=httpx.Timeout(
                self.config.proxy.inference_timeout_seconds, read=None,
                connect=self.config.proxy.connect_timeout_seconds,
            ),
        )
        try:
            with without_a_slot() as grant:
                resp = await _begin(stream_cm, request, grant, whole)
        except Exception as e:
            _log_end(f"Streaming upload to {target_url}", e)
            self._requests_served += 1
            if _ollama_failed(e) and begun and not whole.is_set():
                # Ollama hangs up when it has the file already or can't store it.
                # Its answer is lost with the connection, but it was there to hang
                # up, so this must not count towards blocking everyone's requests.
                return JSONResponse(
                    {"error": f"Ollama ended the upload before all of it was sent: {e}"},
                    status_code=502,
                )
            return await self._failed_call(e)
        return self._relay(stream_cm, resp, target_url)

    def _relay(
        self, stream_cm: Any, resp: httpx.Response, url: str, *, v1: bool = False,
    ) -> _SlotStream:
        """Hand on an answer that has begun: its status, its type, its bytes as they come.

        A stop can end it. If it breaks off, the client is told why at its end: in a
        line as Ollama writes one or, for ``v1``, in an event if it is an event stream.
        """
        cb = self.circuit_breaker
        kind = resp.headers.get("content-type", "" if v1 else "application/x-ndjson")
        released = False
        stopped: str | None = None
        grant = asyncio.Event()  # a stand-in, given back by release()
        unscheduled.add(grant)

        async def release() -> None:
            nonlocal released
            if released:
                return
            released = True
            unscheduled.discard(grant)
            self._requests_served += 1
            with contextlib.suppress(Exception):
                await stream_cm.__aexit__(None, None, None)

        def stop(reason: str) -> None:
            nonlocal stopped
            stopped = reason
            self._finish_soon(release())

        let_broker_stop(grant, stop)

        async def generate() -> AsyncIterator[bytes]:
            try:
                async for chunk in resp.aiter_bytes():
                    yield chunk
                # A 500 to a download is a missing model or a full disk. It says nothing
                # about whether Ollama can answer the others, so it counts neither way.
                if cb and (v1 or resp.status_code < 500):
                    await cb.record_success()
            except Exception as e:
                why = e if stopped is None else WorkStoppedError(stopped)
                _log_end(f"Answer from {url}", why)
                last_line = await self._failed_line(why)
                if not v1:
                    yield last_line
                elif kind.startswith("text/event-stream"):
                    # A cut stream must not look like a whole one. The Anthropic and
                    # the OpenAI SDK both raise this event as an error.
                    said = stopped or why_call_failed(self.config, e, "Ollama's answer broke off")
                    event = {"type": "error", **openai_compat.error_envelope(said, 502)}
                    yield f"\n\nevent: error\ndata: {json.dumps(event)}\n\n".encode()
            finally:
                await release()

        return _SlotStream(
            generate(), release=release, status_code=resp.status_code,
            # As a header, because Starlette adds a charset to a media_type.
            headers={"content-type": kind} if kind else None,
        )

    async def _stream_response(
        self, request: Request, url: str, body: bytes,
        model: str = "", path: str = "", tier: PriorityTier = PriorityTier.AGENT,
        done_fn: Callable[[], None] | None = None,
        routing_meta: dict[str, str] | None = None,
        record_fn: Callable[[int], None] | None = None,
        dispatch_start: float | None = None,
        inference_tap: InferenceTapCollector | None = None,
        openai: openai_compat.NativeCall | None = None,
        grant_event: asyncio.Event | None = None,
    ) -> StreamingResponse | JSONResponse:
        """Stream Ollama's NDJSON response back to the client.

        With ``openai`` set the native lines are rewritten into OpenAI
        server-sent events as they arrive, and an upstream error status comes
        back as a JSON error envelope instead of a stream.

        This is the most critical path — `ollama run` depends on streaming
        tokens in real time. Any buffering makes it appear frozen.

        The upstream stream is opened *before* the StreamingResponse is
        constructed so the client sees the real upstream status — an Ollama
        5xx surfaces as a 5xx, not a 200 committed before upstream was
        contacted. A connection-level failure returns a 502 JSONResponse
        (done_fn/record_fn are honored on that path too, so the scheduler
        slot is never leaked).

        done_fn is called when the stream ends, after the upstream is closed,
        so the scheduler is unblocked only after the last byte has been sent
        to the client, preventing concurrent Ollama access. A stream that ends
        early (the client hung up, the body never started) frees the slot as
        its response ends; see :class:`_SlotStream`. record_fn (if given) is
        called there too, with the real outcome status, so /broker/latency
        sees the full stream duration instead of response-object construction
        time.

        The slot also goes back, and the upstream is closed first, when the client
        stops reading or the broker calls the work behind ``grant_event`` off. The
        client then finds an error line at the end of what it got.
        """
        headers = self._forward_headers(request)

        cb = self.circuit_breaker

        stream_cm = self._http.stream("POST", url, content=body, headers=headers)
        try:
            # Ollama answers when the first piece is there, a whole load later.
            resp = await _begin(stream_cm, request, grant_event)
        except Exception as e:
            _log_end(f"Request to {url}", e)
            failure = await self._failed_call(e)
            self._requests_served += 1
            if record_fn:
                record_fn(failure.status_code)
            if done_fn:
                done_fn()
            return failure

        if openai is not None and resp.status_code >= 400:
            return await self._openai_stream_error(
                stream_cm, resp, record_fn=record_fn, done_fn=done_fn,
            )

        # From here the open upstream and the slot belong to release(): the
        # generator's finally calls it, so does the response's, and so does the
        # guard below if the response cannot be built. outcome_status is the
        # generator's verdict so far, whichever caller gets there first.
        outcome_status = resp.status_code
        released = False
        stopped: str | None = None

        async def release() -> None:
            # Once only. The slot is freed even if closing the upstream is
            # cancelled.
            nonlocal released
            if released:
                return
            released = True
            try:
                with contextlib.suppress(Exception):
                    await stream_cm.__aexit__(None, None, None)
            finally:
                self._requests_served += 1
                if record_fn:
                    record_fn(outcome_status)
                if done_fn:
                    done_fn()  # Unblock scheduler — this request is done

        def stop(reason: str, status: int = 503) -> None:
            # Closes the upstream first. The body then runs into that and says why.
            nonlocal stopped, outcome_status
            if released:
                return
            stopped, outcome_status = reason, status
            self._finish_soon(release())

        def on_stall() -> None:
            if released:
                return  # the slot is back; the client may take its time now
            logger.warning(
                "The client of a streamed %s answer stopped reading for %.0f s; "
                "its slot is free again", model or "Ollama", _STALLED_SEND_SECONDS,
            )
            stop("the client stopped reading, so the answer was ended", _CLIENT_LEFT)

        let_broker_stop(grant_event, stop)

        translator: openai_compat.StreamTranslator | None = None

        def tap_line(line: bytes) -> None:
            if inference_tap is not None:
                with contextlib.suppress(Exception):
                    inference_tap.on_chunk(line, time.time())

        # TTFT tap: closure-captured flag, set on the first non-empty chunk.
        # Semantic is "Ollama-receive -> first-token" (post-grant); the value is
        # observed exactly once per streaming request. O(1) per chunk — the tap
        # never buffers: each chunk is yielded immediately whether or not it is
        # the first one. An empty keep-alive chunk does not count as a token.
        async def generate():
            nonlocal outcome_status
            ttft_observed = begun = False
            try:
                async for chunk in resp.aiter_bytes():
                    note_progress(grant_event)
                    # Feed the per-request tap (first-chunk time + the done:true
                    # token accounting), then yield the chunk as it came. Guarded
                    # so a malformed chunk can never break the stream. A
                    # translated stream feeds the tap whole native lines instead.
                    if inference_tap is not None and translator is None:
                        with contextlib.suppress(Exception):
                            inference_tap.on_chunk(chunk, time.time())
                    if not begun and chunk:
                        begun = True
                        if resp.status_code >= 400:
                            text = chunk[:2000].decode(errors="replace")
                            _note_refusal(grant_event, resp.status_code, text)
                        if resp.status_code < 400 and chunk.lstrip().startswith(b'{"error"'):
                            # The status was sent before Ollama knew. The records
                            # and the scheduler get the truth.
                            outcome_status = 502
                    if not ttft_observed and chunk and dispatch_start is not None:
                        ttft_observed = True
                        with contextlib.suppress(Exception):
                            metrics.observe_llm_ttft(model, time.time() - dispatch_start)
                    if translator is None:
                        yield chunk
                    else:
                        events = translator.feed(chunk)
                        if events:
                            yield events
                if translator is not None:
                    end = translator.finish()
                    if translator.broke_off:
                        outcome_status = 502
                    yield end
                if cb:
                    # A 5xx is an answer too: Ollama is there, and one broken
                    # model must not shut out the programs that use the others.
                    await cb.record_success()
            except Exception as e:
                if stopped is None:
                    logger.error("Streaming proxy error: %s: %s", type(e).__name__, e)
                    failure = await self._failed_call(e)
                    outcome_status = failure.status_code
                    error = json.loads(bytes(failure.body))["error"]
                else:
                    error = stopped
                if translator is not None:
                    yield translator.error_event(error)
                else:
                    yield json.dumps({"error": error}).encode() + b"\n"
            finally:
                await release()

        try:
            if openai is not None:
                translator = openai_compat.StreamTranslator(
                    openai, created=int(time.time()),
                    response_id=openai_compat.new_response_id(openai.client_path),
                    on_line=tap_line,
                )

            # As a header, because Starlette adds a charset to a media_type. Not every
            # answer is a stream: /api/embed gives one object, and so does an error.
            kind = "text/event-stream; charset=utf-8" if translator else (
                resp.headers.get("content-type") or "application/x-ndjson"
            )
            return _SlotStream(
                generate(),
                release=release,
                on_stall=on_stall,
                status_code=resp.status_code,
                headers={**_routing_headers(routing_meta), "content-type": kind},
            )
        except BaseException:
            # No response exists to own the upstream (it could not be built):
            # close it and free the slot before the error becomes the
            # client's 500.
            outcome_status = 500
            await release()
            raise

    async def _openai_stream_error(
        self, stream_cm: Any, resp: Any, *,
        record_fn: Callable[[int], None] | None,
        done_fn: Callable[[], None] | None,
    ) -> JSONResponse:
        """Answer an upstream error on a translated stream as a JSON envelope.

        OpenAI clients expect a JSON error body, not an event stream, when the
        status is an error. The native error body is one small JSON object.
        """
        try:
            raw = await resp.aread()
        except Exception:  # noqa: BLE001 — the status alone still answers
            raw = b""
        finally:
            with contextlib.suppress(Exception):
                await stream_cm.__aexit__(None, None, None)
        if self.circuit_breaker:
            await self.circuit_breaker.record_success()  # any answer, a 5xx too
        self._requests_served += 1
        if record_fn:
            record_fn(resp.status_code)
        if done_fn:
            done_fn()
        try:
            native = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            native = None
        return self._openai_error(_native_error_message(native, raw), resp.status_code)

    async def _forward_response(
        self, request: Request, url: str, body: bytes,
        model: str = "", path: str = "", tier: PriorityTier = PriorityTier.AGENT,
        routing_meta: dict[str, str] | None = None,
        inference_tap: InferenceTapCollector | None = None,
        openai: openai_compat.NativeCall | None = None,
        grant_event: asyncio.Event | None = None,
    ) -> JSONResponse:
        """Forward a non-streaming request and return the full response.

        With ``openai`` set the native answer is rewritten into the OpenAI
        shape, and an upstream error into OpenAI's error envelope.
        """
        headers = self._forward_headers(request)

        try:
            resp = await unless_client_leaves(
                request, self._http.post(url, content=body, headers=headers), grant_event,
            )
        except Exception as e:
            _log_end(f"Request to {url}", e)
            return await self._failed_call(e)

        self._requests_served += 1
        if resp.status_code >= 400:
            _note_refusal(grant_event, resp.status_code, resp.text[:2000])
        if self.circuit_breaker:
            # A 5xx is an answer too: Ollama is there, and one broken model must
            # not shut out the programs that use the others.
            await self.circuit_breaker.record_success()

        try:
            resp_json = resp.json()
        except Exception:
            # Upstream replied with a non-JSON body (Ollama 5xx can be plain
            # text). Forward the upstream status with the body wrapped
            # instead of dying or masking it as backend-unavailable.
            resp_json = {
                "error": f"upstream returned non-JSON response: {resp.text[:500]}",
            }

        # Feed the non-streaming token accounting into the tap so the six
        # inference signals reach record_recent_request (caller records after
        # this returns). Guarded — a missing/odd field never breaks forwarding.
        if inference_tap is not None and isinstance(resp_json, dict):
            with contextlib.suppress(Exception):
                inference_tap.on_complete_response(resp_json)

        response_headers = _routing_headers(routing_meta)

        # Token count headers from Ollama response
        if isinstance(resp_json, dict):
            prompt_tokens = resp_json.get("prompt_eval_count")
            completion_tokens = resp_json.get("eval_count")
            if prompt_tokens is not None:
                response_headers["X-Prompt-Tokens"] = str(prompt_tokens)
            if completion_tokens is not None:
                response_headers["X-Completion-Tokens"] = str(completion_tokens)

        status_code = resp.status_code
        if openai is not None:
            if status_code < 400 and not isinstance(resp_json, dict):
                status_code = 502  # a 200 carrying something no OpenAI client can parse
                resp_json = openai_compat.error_envelope(
                    "upstream returned a JSON answer that is not an object", status_code,
                )
            elif status_code >= 400:
                resp_json = openai_compat.error_envelope(
                    _native_error_message(resp_json, b""), status_code,
                )
            else:
                resp_json = openai_compat.from_native(
                    openai, resp_json, created=int(time.time()),
                    response_id=openai_compat.new_response_id(openai.client_path),
                )

        return JSONResponse(
            content=resp_json,
            status_code=status_code,
            headers=response_headers,
        )

    def _say_context_size(self, model: str, num_ctx: int) -> None:
        """Name in the log, once per model, the context size a request did not name.

        Nothing else tells: Ollama cuts a longer prompt without an error, and the
        program only seems to forget.
        """
        name = canonical_model_name(model)
        if name in self._context_said or len(self._context_said) >= _MAX_MODELS_SAID:
            return
        self._context_said.add(name)
        logger.info(
            "%s runs with a context of %d tokens when a request names no num_ctx (said "
            "once per model). Ollama cuts a longer prompt without an error. To change "
            "the size, set default_num_ctx for the model in the config.", name, num_ctx,
        )

    def _detect_priority(self, request: Request) -> PriorityTier:
        """Detect request priority from headers, intents, and heuristics.

        Priority sources (highest to lowest precedence):
        1. X-Broker-Priority header (explicit)
        2. X-Broker-Intent header (the priority of a declared intent)
        3. User-Agent heuristic (ollama CLI -> INTERACTIVE)
        4. Default (AGENT)
        """
        # Explicit header
        explicit = request.headers.get("x-broker-priority", "").lower()
        if explicit:
            try:
                return PriorityTier(explicit)
            except ValueError:
                pass

        # Intent-based priority: look up active intent by ID
        intent_id = request.headers.get("x-broker-intent", "")
        if intent_id and self._intent_lookup_fn:
            result = self._intent_lookup_fn(intent_id)
            if result is not None:
                tier, _ = result
                return tier

        # User-Agent heuristic: ollama CLI
        user_agent = request.headers.get("user-agent", "").lower()
        if "ollama" in user_agent:
            return PriorityTier.INTERACTIVE

        return PriorityTier.AGENT

    def _forward_headers(self, request: Request) -> list[tuple[bytes, bytes]]:
        """Extract headers to forward, excluding hop-by-hop and content-length.

        Content-Length is excluded because the proxy may modify the body
        (e.g., injecting use_mmap:false), changing its size. httpx will
        compute the correct Content-Length from the actual body. The
        model-management token is the broker's to check, never Ollama's. So is
        the Origin: the guard has decided on it, and Ollama's own list would
        refuse a page that server.allowed_origins lets in. A key of the broker's
        own stays here; any other one may be meant for a login in front of Ollama.

        They go on as the bytes that came in, which were decoded as latin-1: httpx can't
        send text with an accent in it.
        """
        ours = {"host", "content-length", "origin", _MANAGEMENT_HEADER.lower()}
        if carries_own_key(request, self.config.auth):
            ours.add("authorization")
        return [
            (k.encode("latin-1"), v.encode("latin-1")) for k, v in request.headers.items()
            if k.lower() not in _HOP_BY_HOP and k.lower() not in ours
        ]

    def _finish_soon(self, closing: Coroutine[Any, Any, None]) -> None:
        """Close an upstream from a place that can't wait for it."""
        task = asyncio.ensure_future(closing)
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    async def close(self) -> None:
        await self._http.aclose()


async def _begin(
    stream_cm: Any, request: Request, grant: asyncio.Event | None,
    body_read: asyncio.Event | None = None,
) -> httpx.Response:
    """Ollama's answer once it begins, unless its client leaves or the broker stops it."""
    return await unless_client_leaves(
        request, stream_cm.__aenter__(), grant, body_read=body_read,
        discard=lambda: stream_cm.__aexit__(None, None, None),
    )


def _client_left() -> JSONResponse:
    """For the records only: nobody is there to read it."""
    return JSONResponse({"error": "the client left"}, status_code=_CLIENT_LEFT)


def _log_end(what: str, why: Exception) -> None:
    """Log a call that ended without its answer. It is an error only if Ollama is behind it."""
    if isinstance(why, ClientDisconnect):
        logger.info("%s stopped: the client left", what)
    elif isinstance(why, WorkStoppedError):
        logger.warning("%s stopped: %s", what, why)
    else:
        logger.error("%s failed: %s: %s", what, type(why).__name__, why)


def _ollama_failed(error: Exception) -> bool:
    """True when the error is about reaching Ollama, not about the request itself.

    Only these count towards blocking everyone's requests: otherwise one program's
    odd request, sent a few times, would look like an Ollama that is down.
    """
    return isinstance(error, httpx.TransportError) and not isinstance(
        error, (httpx.LocalProtocolError, httpx.UnsupportedProtocol),
    )


def _as_sent(resp: httpx.Response, method: str) -> Response:
    """Ollama's answer as it came: its status, its content type and its bytes."""
    headers = {}
    if "content-type" in resp.headers:
        headers["content-type"] = resp.headers["content-type"]
    if method == "HEAD" and "content-length" in resp.headers:
        # No body follows. The length is that of the answer a GET would get.
        headers["content-length"] = resp.headers["content-length"]
    return Response(resp.content, status_code=resp.status_code, headers=headers)


def _field_fault(payload: dict[str, Any]) -> str | None:
    """What is wrong with the fields the broker itself acts on, or ``None``.

    *payload* has its field names in lower case already.
    """
    fault = name_fault("model", payload.get("model"))
    if fault is not None:
        return fault
    if not isinstance(payload.get("options"), dict | None):
        return "options must be an object"
    return None


def _is_import_path(path: str) -> bool:
    """True for the routes a local model import uses."""
    return path in ("/api/create", "/api/blobs") or path.startswith("/api/blobs/")


def _declared_length(request: Request) -> int | None:
    """The body size a request says it has, or ``None`` when it does not say.

    Chunked encoding wins over a Content-Length, so next to it the number says nothing.
    """
    if "transfer-encoding" in request.headers:
        return None
    text = request.headers.get("content-length", "")
    return int(text) if text.isascii() and text.isdigit() and len(text) < 20 else None


def _note_model_in(request: Request, body: bytes) -> None:
    """Note the model a passed-on request names, if it names one, for the metrics."""
    with contextlib.suppress(ValueError, RecursionError):
        payload = json.loads(body)
        if isinstance(payload, dict):
            note_model(request, payload.get("model"))


def _bare_unload(path: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """The unload in ``payload`` and nothing else, or ``None`` if it asks for work.

    ``ollama stop`` and ``ollama rm`` send ``keep_alive: 0`` with nothing to answer,
    also for a model that is not loaded. In the queue that would make room for it and
    unload the model in use. It loads nothing, so it goes to Ollama at once.

    It is written anew, so that nothing else in the request goes around the queue.
    """
    nothing = _NOTHING_ASKED.get(path)
    if nothing is None or any(payload.get(k) not in (None, v) for k, v in nothing.items()):
        return None
    keep_alive = payload.get("keep_alive")
    if isinstance(keep_alive, bool) or keep_alive not in _NO_TIME:
        return None
    stream = {"stream": payload["stream"]} if "stream" in payload else {}
    return {"model": payload.get("model"), **nothing, "keep_alive": 0, **stream}


def _header_value(value: str) -> str:
    """``value`` made safe for a response header, decodable with ``unquote``.

    Starlette encodes header values as latin-1, so a routed model name such as
    ``模型:7b`` raised after Ollama had answered and the client got a 500.
    Anything outside printable ASCII, and ``%`` itself, is percent-encoded as
    UTF-8; every other name passes through unchanged.
    """
    return quote(value, safe=_HEADER_SAFE)


def _routing_headers(routing_meta: dict[str, str] | None) -> dict[str, str]:
    """The routing and thrashing headers for an answer, values encoded."""
    headers: dict[str, str] = {}
    if not routing_meta:
        return headers
    # routing_meta may carry only _thrashing_warn (warn without routing)
    if "reason" in routing_meta:
        headers["X-Model-Requested"] = _header_value(routing_meta["requested"])
        headers["X-Model-Routed"] = _header_value(routing_meta["routed"])
        headers["X-Routing-Reason"] = _header_value(routing_meta["reason"])
    if "_thrashing_warn" in routing_meta:
        headers["X-Swap-Penalty-Warning"] = _header_value(routing_meta["_thrashing_warn"])
    return headers


def _bump(counts: dict[str, int], path: str) -> bool:
    """Count ``path``, folding paths past the cap into ``other``.

    Returns True when this started a new counter, so the caller warns once per
    counter even after paths begin folding into ``other``.
    """
    key = path if path in counts or len(counts) < _MAX_COUNTED_PATHS else "other"
    is_new = key not in counts
    counts[key] = counts.get(key, 0) + 1
    return is_new


def _native_error_message(native: Any, raw: bytes) -> str:
    """The message in a native error body, ``{"error": "..."}``, or the raw text."""
    if isinstance(native, dict):
        error = native.get("error")
        if isinstance(error, str):
            return error
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return error["message"]
    text = raw.decode(errors="replace").strip()[:500]
    return text or "upstream error"
