"""A2A (Agent-to-Agent) protocol handler for BASTION.

Implements the A2A protocol interface, turning BASTION into a discoverable
GPU broker that A2A-compliant agents can find and use for model inference,
batch processing, and model reservations.

The implementation provides four main skills:
  - infer: Single-prompt inference through the scheduler pipeline
  - status: Current broker/queue state (wraps /broker/status)
  - batch_infer: Batch inference with single-model-load guarantee (stub)
  - preload: Model reservation to prevent eviction (stub)

Task lifecycle follows the A2A spec:
  submitted -> working -> completed (or failed)
  submitted -> canceled (via DELETE)

SSE streaming is supported via /a2a/tasks/{task_id}/stream for real-time
status and artifact updates.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import math
import threading
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import httpx

from bastion import audit
from bastion.circuitbreaker import CircuitBreaker
from bastion.constants import refused_untouched
from bastion.health import gpu_block_reason, gpu_limit_reason
from bastion.metrics import (
    emit_a2a_error,
    emit_a2a_task,
    observe_a2a_queue_wait,
    observe_a2a_task_duration,
    observe_llm_ttft,
    update_a2a_tasks_active,
)
from bastion.modelname import model_key, name_fault
from bastion.models import (
    A2ATaskRecord,
    A2ATaskState,
    BrokerConfig,
    LeaseState,
    ModelLease,
    PriorityTier,
    QueuedRequest,
    Reservation,
)
from bastion.proxy import (
    OLLAMA_RETRY_AFTER_SECONDS,
    ollama_gone_text,
    ollama_silent_text,
    why_call_failed,
)
from bastion.slot import SHUTTING_DOWN, let_broker_stop, note_progress, wait_for_grant
from bastion.taskstore import CUT_OFF, CompactedResult, TaskStore, TaskStoreFullError
from bastion.telemetry import end_span, record_task_process, record_task_submit
from bastion.vram import (
    NEEDS_MORE_THAN_BUDGET,
    VRAM_STATE_UNKNOWN_REASON,
    ModelNotInstalledError,
    VRAMTracker,
    default_num_ctx,
    registry_lookup,
)

logger = logging.getLogger(__name__)

# How long an event stream may be silent before it sends a sign of life.
HEARTBEAT_SECONDS = 15.0

# How often a batch that has to rest looks whether it may go on.
_REST_POLL_SECONDS = 0.1

# How often leases and reservations that have run out are dropped.
_SWEEP_SECONDS = 30.0


class _NoopAsyncCm:
    """Async context-manager wrapper that yields a pre-existing object.

    Used to wrap a shared ``httpx.AsyncClient`` so that it can be used in
    the same ``async with`` pattern as a freshly created client, without
    actually closing the shared instance on ``__aexit__``.
    """

    def __init__(self, obj: Any) -> None:
        self._obj = obj

    async def __aenter__(self) -> Any:
        return self._obj

    async def __aexit__(self, *args: Any) -> None:
        pass  # Do NOT close the shared client


def message_fault(message: dict[str, Any]) -> str | None:
    """What is wrong with the shape of a message that starts a task, or ``None``.

    A field that is null counts as one that was left out: that is how several
    clients write it.
    """
    parts = message.get("parts")
    if parts is None:
        parts = []
    if not isinstance(parts, list) or not all(isinstance(part, dict) for part in parts):
        return "parts must be a list of objects"
    data = next((part.get("data") for part in parts if part.get("kind") == "data"), None)
    if not isinstance(data, dict | None):
        return "the data of a part must be an object"
    for place in (message, data or {}):
        for name in ("skill_id", "skillId", "contextId"):
            fault = name_fault(name, place.get(name))
            if fault is not None:
                return fault
        for name in ("input_params", "params"):
            params = place.get(name)
            if not isinstance(params, dict | None):
                return f"{name} must be an object"
            fault = name_fault("model", (params or {}).get("model"))
            if fault is not None:
                return fault
    return None


def _grant_refusal(
    grant_event: asyncio.Event, model: str, vram: VRAMTracker, held: str | None = None,
) -> str | None:
    """Why the scheduler withdrew a grant, or ``None`` when it is a real one.

    *held* is the scheduler's reason for keeping the model off the card.

    The queue sweeper marks a stale request's grant ``swept``, and a refused
    or failed dispatch marks it ``rejected`` with the reason, before setting
    it so the waiter wakes. Forwarding after either would send Ollama a
    request the scheduler refused, e.g. one too big for the VRAM budget. The
    proxy reads the same marks and gives the same answers.
    """
    if getattr(grant_event, "swept", False):
        return "Request swept from the scheduler queue after the staleness TTL"
    rejection = getattr(grant_event, "rejected", None)
    if not rejection:
        return None
    if rejection == SHUTTING_DOWN:
        return CUT_OFF
    if rejection == "exceeds_vram_budget":
        return vram.over_budget(model) or NEEDS_MORE_THAN_BUDGET.format(model=model)
    if rejection == "kept_out":
        return f"model '{model}' {held or 'is kept off the card for a while'}"
    return f"Scheduler dispatch failed ({rejection}); retry later"


def _why_not_queued(error: RuntimeError, stopping: bool) -> str:
    """Why a task did not get into the queue. Two of the reasons explain themselves."""
    text = str(error)
    if stopping and text.startswith("Draining"):
        return CUT_OFF
    if isinstance(error, ModelNotInstalledError) or text.startswith("Draining"):
        return text
    return f"Queue full: {text}"


def _refused_untouched(error: httpx.HTTPError) -> bool:
    return (
        isinstance(error, httpx.HTTPStatusError)
        and refused_untouched(error.response.status_code, error.response.text)
    )


class A2AHandler:
    """A2A protocol handler for BASTION.

    Manages the A2A task lifecycle, routes incoming tasks to skill handlers,
    and integrates with the existing AffinityQueue/Scheduler pipeline.

    Parameters
    ----------
    config : BrokerConfig
        Broker configuration (a2a section provides A2A-specific settings).
    enqueue_fn : callable
        Callback to place requests in the AffinityQueue. Same function used
        by OllamaProxy. Signature: async def(QueuedRequest) -> asyncio.Event
    vram_tracker : VRAMTracker
        VRAM state tracker for capability negotiation.
    scheduler : Scheduler
        Scheduler reference (for reservation priority elevation if needed).
    circuit_breaker : CircuitBreaker, optional
        Circuit breaker instance for fast-fail when Ollama is down.
        When the circuit is open, ``create_task`` returns a JSON-RPC
        error (-32050) instead of accepting new inference tasks.
    http_client : httpx.AsyncClient, optional
        Shared httpx client (optionally wrapped with CircuitBreakerTransport).
        When provided, A2A handlers use this instead of creating per-request
        clients.
    in_use_fn : callable, optional
        Says whether a request for a model runs or waits. A lease on such a model
        is not idle.
    """

    def __init__(
        self,
        config: BrokerConfig,
        enqueue_fn: Callable[
            [QueuedRequest],
            Awaitable[tuple[asyncio.Event, Callable[[], None], Callable[[], None]]],
        ],
        vram_tracker: VRAMTracker,
        scheduler: Any,  # Avoid circular import
        circuit_breaker: CircuitBreaker | None = None,
        http_client: httpx.AsyncClient | None = None,
        task_store: TaskStore | None = None,
        in_use_fn: Callable[[str], bool] | None = None,
    ) -> None:
        self._config = config
        self._enqueue_fn = enqueue_fn
        self._vram = vram_tracker
        self._scheduler = scheduler
        self._circuit_breaker = circuit_breaker
        self._http_client = http_client

        # Whether nothing listens on Ollama's address, and what holds a model back.
        # Wired by server.py to what the proxy asks as well.
        self._ollama_gone_fn: Callable[[], bool] | None = None
        self._why_waiting_fn: Callable[[str], str | None] | None = None

        # Hardened task store — accepts pre-wrapped PersistentTaskStore
        self._store = task_store or TaskStore(
            maxsize=10_000,
            task_ttl_seconds=config.a2a.task_ttl_seconds,
            completed_ttl_seconds=config.a2a.task_ttl_seconds,
        )
        self._store.start_cleanup()

        # Active model reservations (reservation_id -> Reservation)
        self._reservations: dict[str, Reservation] = {}

        self._in_use_fn = in_use_fn

        # Hybrid leases (lease_id -> ModelLease) — upgrade from simple reservations
        self._leases: dict[str, ModelLease] = {}
        self._fencing_counter: int = 0
        # Guards check-and-create atomicity (try_create_lease) and the
        # fencing counter against threaded callers. RLock because
        # try_create_lease calls create_lease while holding it.
        self._lease_lock = threading.RLock()

        # Skill routing table
        self._skill_handlers: dict[str, Callable] = {
            "infer": self._handle_infer,
            "status": self._handle_status,
            "batch_infer": self._handle_batch_infer,
            "preload": self._handle_preload,
        }

        # GC prevention: hold strong references to fire-and-forget tasks
        self._background_tasks: set[asyncio.Task] = set()
        # The running handler of each task, so that a cancel can end its work
        self._running: dict[str, asyncio.Task] = {}
        # Set when the broker stops. A batch begins no further prompt then
        self.stopping = False

        # Start background cleanup task for expired reservations
        self._spawn_background_task(self._cleanup_expired_reservations())

        logger.info("A2A handler initialized (enabled=%s)", config.a2a.enabled)

    def _spawn_background_task(self, coro: Any) -> asyncio.Task:
        """Create an asyncio Task with GC prevention.

        Stores a strong reference in ``_background_tasks`` and auto-removes
        it via ``add_done_callback`` when the task finishes.
        """
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    # ── Task Lifecycle ──────────────────────────────────────────────────

    async def create_task(self, message: dict) -> dict:
        """Create a new A2A task from an incoming message.

        Parameters
        ----------
        message : dict
            A2A Message object (simplified format or full SDK format).

        Returns
        -------
        dict
            A2A Task object with id, status, contextId.

        Flow
        ----
        1. Generate task_id (uuid4 hex, 12 chars)
        2. Extract skill_id from message
        3. Validate skill_id against handlers
        4. Refuse the task when Ollama can't be reached (JSON-RPC error -32050)
        5. Create A2ATaskRecord in "submitted" state
        6. Launch skill handler as asyncio.Task (fire-and-forget)
        7. Return A2A Task object
        """
        task_id = uuid.uuid4().hex[:12]
        context_id = message.get("contextId") or uuid.uuid4().hex[:12]

        # Extract skill_id and input_params from message
        skill_id = message.get("skill_id") or message.get("skillId", "")
        input_params = message.get("input_params") or message.get("params") or {}

        # Fallback: try to extract from parts if present (A2A SDK format)
        if not skill_id and message.get("parts"):
            for part in message["parts"]:
                if part.get("kind") == "data":
                    data = part.get("data") or {}
                    skill_id = data.get("skill_id") or data.get("skillId", "")
                    if not input_params:
                        input_params = data.get("params") or {}
                    break

        # Validate skill_id
        if not skill_id:
            # Create task in failed state
            record = A2ATaskRecord(
                task_id=task_id,
                context_id=context_id,
                state=A2ATaskState.FAILED,
                skill_id="unknown",
                input_params={},
                error="Missing skill_id in message",
            )
            try:
                self._store.create(record)
            except TaskStoreFullError as e:
                return {"error": str(e), "retry_after": e.retry_after}
            emit_a2a_task(skill="unknown", state="failed")
            emit_a2a_error(method="create_task", error_code="missing_skill")
            return self._task_to_dict(record)

        if skill_id not in self._skill_handlers:
            record = A2ATaskRecord(
                task_id=task_id,
                context_id=context_id,
                state=A2ATaskState.FAILED,
                skill_id=skill_id,
                input_params=input_params,
                error=f"Unknown skill: {skill_id}",
            )
            try:
                self._store.create(record)
            except TaskStoreFullError as e:
                return {"error": str(e), "retry_after": e.retry_after}
            emit_a2a_task(skill="unknown", state="failed")
            emit_a2a_error(method="create_task", error_code="unknown_skill")
            return self._task_to_dict(record)

        # The status skill asks the broker alone, and says what is wrong.
        if skill_id != "status" and self._no_ollama():
            return self._refused_without_ollama()

        # Create task record in submitted state
        record = A2ATaskRecord(
            task_id=task_id,
            context_id=context_id,
            state=A2ATaskState.SUBMITTED,
            skill_id=skill_id,
            input_params=input_params,
        )
        try:
            self._store.create(record)
        except TaskStoreFullError as e:
            return {"error": str(e), "retry_after": e.retry_after}

        # Emit metric: task submitted
        emit_a2a_task(skill=skill_id, state="submitted")
        update_a2a_tasks_active(state="submitted", count=self._store.count_by_state("submitted"))

        # Emit telemetry: PRODUCER span for task submission
        model = input_params.get("model", "") if isinstance(input_params, dict) else ""
        trace_ctx = record_task_submit(task_id, skill_id, model)

        # Launch skill handler (GC-prevented background task)
        handler = self._skill_handlers[skill_id]
        running = self._spawn_background_task(
            self._run_skill_handler(handler, record, trace_ctx),
        )
        self._running[task_id] = running
        running.add_done_callback(lambda _: self._running.pop(task_id, None))

        logger.info("A2A task created: %s (skill=%s)", task_id, skill_id)
        return self._task_to_dict(record)

    def _no_ollama(self) -> bool:
        """Whether Ollama can't be reached now, by the proxy's own two signs."""
        return (
            (self._circuit_breaker is not None and self._circuit_breaker.state == "open")
            or (self._ollama_gone_fn is not None and self._ollama_gone_fn())
        )

    def _refused_without_ollama(self) -> dict:
        """The JSON-RPC error for a task no Ollama is there to serve."""
        emit_a2a_error(method="create_task", error_code="-32050")
        return {
            "jsonrpc": "2.0",
            "error": {
                "code": -32050,
                "message": "Backend resource unavailable",
                "data": {
                    "reason": ollama_gone_text(self._config.ollama.base_url),
                    "retryAfter": OLLAMA_RETRY_AFTER_SECONDS,
                },
            },
        }

    async def get_task(self, task_id: str) -> dict | None:
        """Return current task state, artifacts, and status.

        Parameters
        ----------
        task_id : str
            Task ID to retrieve.

        Returns
        -------
        dict or None
            A2A Task object, or None if not found. Returns a summary
            dict for compacted (terminal) tasks.
        """
        result = self._store.get(task_id)
        if result is None:
            return None
        if isinstance(result, CompactedResult):
            return {
                "id": result.task_id,
                "status": {
                    "state": result.status,
                    "message": result.error,
                },
                "artifacts": list(result.output_artifacts),
                "result_summary": result.result_summary,
            }
        return self._task_to_dict(result)

    async def cancel_task(self, task_id: str) -> bool:
        """Cancel a task if it's still in submitted/working state, and end its work.

        A request that waits leaves the queue. One that runs is broken off, and its
        slot goes back.

        Parameters
        ----------
        task_id : str
            Task ID to cancel.

        Returns
        -------
        bool
            True if canceled, False if not found or already completed/failed.
        """
        record = self._store.get_active(task_id)
        if record is None:
            return False

        # Can only cancel submitted or working tasks
        if record.state not in (A2ATaskState.SUBMITTED, A2ATaskState.WORKING):
            return False

        try:
            self._store.update_state(task_id, A2ATaskState.CANCELED)
        except (KeyError, ValueError):
            return False
        await self._notify_subscribers(
            task_id,
            {"statusUpdate": self._status_update_event(record)},
        )
        running = self._running.get(task_id)
        if running is not None:
            running.cancel()
        logger.info("A2A task canceled: %s", task_id)
        return True

    def _stop_work(self, record: A2ATaskRecord, reason: str) -> None:
        """End a running task on the broker's own account; it fails with *reason*.

        If the broker stops, whoever asks later is told that, and not how far it got.
        """
        record.error = CUT_OFF if self.stopping else reason
        running = self._running.get(record.task_id)
        if running is not None:
            running.cancel()

    @property
    def tasks_running(self) -> bool:
        """Whether any task is still at work, or waits for its turn."""
        return bool(self._running)

    def end_unwatched(self) -> None:
        """End the tasks whose answers nobody could fetch any more, for a stop.

        The port is shut. So an answer reaches its agent only through an event stream
        that is open, or from the database after a restart.
        """
        if self._store.outlives_the_broker:
            return
        for task_id, task in self._running.items():
            if not self._store.is_watched(task_id):
                task.cancel()

    async def close(self, grace_seconds: float = 0.0) -> None:
        """Let the tasks somebody can read finish for a while, then end all that runs."""
        self.stopping = True
        self.end_unwatched()
        if self._running:
            await asyncio.wait(set(self._running.values()), timeout=grace_seconds)
        self._store.stop_cleanup()
        for task in list(self._background_tasks):
            task.cancel()
        await asyncio.gather(*self._background_tasks, return_exceptions=True)

    def is_task_terminal(self, task_id: str) -> bool:
        """True if the task exists but is already in a terminal state.

        Lets the DELETE route distinguish "already terminal" (409) from
        "never existed / evicted" (404) after :meth:`cancel_task` returns
        False. Tombstoned tasks report False — their state is gone, so
        404 is the honest answer.
        """
        record = self._store.get_active(task_id)
        if record is not None:
            return record.state in (
                A2ATaskState.COMPLETED,
                A2ATaskState.FAILED,
                A2ATaskState.CANCELED,
            )
        return isinstance(self._store.get(task_id), CompactedResult)

    async def subscribe_task(self, task_id: str, request: Any = None) -> AsyncGenerator[dict, None]:
        """SSE event generator for task status/artifact updates.

        Hardened implementation with:
        - Bounded queues with drop-oldest on full
        - Client disconnect detection via request.is_disconnected()
        - Proper heartbeat as SSE comment format
        - Sentinel value (None) for clean shutdown
        - CancelledError re-raise (asyncio contract)

        Parameters
        ----------
        task_id : str
            Task ID to subscribe to.
        request : Request, optional
            FastAPI Request object for disconnect detection.

        Yields
        ------
        dict or None
            SSE event dict (statusUpdate or artifactUpdate), heartbeat marker,
            or None sentinel.
        """
        if not self._store.has_task(task_id):
            raise ValueError(f"Task not found: {task_id}")

        queue = self._store.subscribe(task_id)

        try:
            # Send initial status from active store if available
            record = self._store.get_active(task_id)
            if record is not None:
                yield {"statusUpdate": self._status_update_event(record)}
            else:
                over = await self.get_task(task_id)
                if over is not None:
                    # Nothing more will come, so there is nothing to wait for
                    yield {"statusUpdate": {
                        "taskId": task_id, "status": over["status"], "final": True,
                    }}
                return

            # Stream updates with heartbeat and disconnect detection
            while True:
                # Check for client disconnect
                if (
                    request is not None
                    and hasattr(request, 'is_disconnected')
                    and await request.is_disconnected()
                ):
                    logger.debug("SSE client disconnected for task %s", task_id)
                    break

                try:
                    event = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_SECONDS)
                except TimeoutError:
                    if self._store.get_active(task_id) is None:
                        break  # given up on; no event will follow
                    # Send heartbeat marker (handled by _sse_wrapper as SSE comment)
                    yield {"_heartbeat": True}
                    continue

                # Sentinel value for clean shutdown
                if event is None:
                    break

                yield event

                # Stop streaming if task is terminal
                if "statusUpdate" in event:
                    state = event["statusUpdate"]["status"]["state"]
                    if state in ("completed", "failed", "canceled"):
                        break

        except asyncio.CancelledError:
            logger.debug("SSE generator cancelled for task %s", task_id)
            raise  # MUST re-raise per asyncio contract

        finally:
            self._store.unsubscribe(task_id, queue)

    # ── Skill Handlers ──────────────────────────────────────────────────

    async def _options_for(self, model: str, options: Any) -> tuple[dict[str, Any], bool]:
        """The options to send, and whether *model* runs in the cloud.

        A cloud model gets none of the settings that are meant for this card.
        """
        if self._vram is not None and await self._vram.runs_elsewhere(model):
            return options or {}, True
        return self._config.request_overrides.with_use_mmap(options), False

    async def _why_no_turn(
        self, record: A2ATaskRecord, grant_event: asyncio.Event,
        cancel_fn: Callable[[], None], model: str,
    ) -> str | None:
        """Wait for the scheduler's grant: ``None`` once it is there, else why none comes."""
        limit = self._config.proxy.queue_timeout_seconds
        try:
            if await wait_for_grant(grant_event, limit, self._ollama_gone_fn):
                held = self._scheduler.why_kept_out(model) if self._scheduler else None
                refusal = _grant_refusal(grant_event, model, self._vram, held)
                if refusal is None:
                    let_broker_stop(grant_event, functools.partial(self._stop_work, record))
                else:
                    logger.warning(
                        "A2A %s grant withdrawn, not forwarding: %s", record.task_id, refusal,
                    )
                return refusal
            why = ollama_gone_text(self._config.ollama.base_url)
        except asyncio.CancelledError:
            cancel_fn()  # Take the request back so it is never dispatched for nobody
            raise
        except TimeoutError:
            held = gpu_block_reason(self._config.gpu)
            if held is None and self._why_waiting_fn is not None:
                held = self._why_waiting_fn(model)
            why = f"Queue timeout after {limit}s" + (f". {held}" if held else "")
        cancel_fn()  # Clean up ghost request from all tracking structures
        return why

    async def _await_grant(
        self, record: A2ATaskRecord, grant_event: asyncio.Event,
        cancel_fn: Callable[[], None], model: str,
    ) -> bool:
        """Wait for the scheduler's grant; fail the task and return False without one."""
        why = await self._why_no_turn(record, grant_event, cancel_fn, model)
        if why is None:
            return True
        record.error = why
        if self._safe_transition(record.task_id, A2ATaskState.FAILED):
            await self._notify_subscribers(
                record.task_id,
                {"statusUpdate": self._status_update_event(record)},
            )
        return False

    def _safe_transition(self, task_id: str, new_state: A2ATaskState) -> bool:
        """Transition task state through the TaskStore.

        Uses ``TaskStore.update_state`` to validate the transition, set
        ``record.state`` and ``record.updated_at``, and compact terminal
        tasks into the completed store.

        Returns True on success.  Returns False if the task was already
        compacted (KeyError, logged at DEBUG — expected churn) or the
        transition is invalid (ValueError, logged at WARNING — a live task
        attempting an illegal transition signals a state-machine race).
        """
        try:
            self._store.update_state(task_id, new_state)
            return True
        except KeyError:
            logger.debug(
                "State transition skipped for %s -> %s: task not in active store",
                task_id, new_state.value,
            )
            return False
        except ValueError as exc:
            logger.warning(
                "Invalid state transition for %s -> %s: %s",
                task_id, new_state.value, exc,
            )
            return False

    async def _run_skill_handler(
        self,
        handler: Callable,
        record: A2ATaskRecord,
        trace_context: dict[str, str] | None = None,
    ) -> None:
        """Wrapper to run a skill handler and catch exceptions.

        Transitions task to working, calls handler, handles errors.

        Parameters
        ----------
        handler : Callable
            The skill handler coroutine.
        record : A2ATaskRecord
            Task record being processed.
        trace_context : dict, optional
            Serialized trace context from task submission (for span linking).
        """
        # Start a CONSUMER telemetry span linked to the producer
        model = (
            record.input_params.get("model", "")
            if isinstance(record.input_params, dict)
            else ""
        )
        process_span = record_task_process(
            record.task_id, record.skill_id, model, trace_context,
        )

        try:
            # Transition to working (validates SUBMITTED -> WORKING)
            if not self._safe_transition(record.task_id, A2ATaskState.WORKING):
                end_span(process_span, error="Task no longer active")
                return
            await self._notify_subscribers(
                record.task_id,
                {"statusUpdate": self._status_update_event(record)},
            )

            # Record queue wait time (submitted -> working)
            observe_a2a_queue_wait(
                skill=record.skill_id,
                model=model or "none",
                wait_seconds=time.time() - record.created_at,
            )

            # Run the handler
            await handler(record)

            # Record end-to-end task duration on success
            observe_a2a_task_duration(
                skill=record.skill_id,
                model=model or "none",
                state=record.state.value,
                duration=time.time() - record.created_at,
            )

            # End the telemetry span (success)
            end_span(process_span)

        except asyncio.CancelledError:
            if record.state is not A2ATaskState.CANCELED:  # the broker's own doing
                record.error = record.error or (
                    CUT_OFF if self.stopping else "The broker stopped this task"
                )
                if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                    await self._notify_subscribers(
                        record.task_id,
                        {"statusUpdate": self._status_update_event(record)},
                    )
            end_span(process_span, error="stopped before it was done")
            raise
        except Exception as e:
            logger.exception(
                "A2A skill handler error (task=%s, skill=%s)",
                record.task_id, record.skill_id,
            )
            record.error = str(e)
            if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                await self._notify_subscribers(
                    record.task_id,
                    {"statusUpdate": self._status_update_event(record)},
                )
            observe_a2a_task_duration(
                skill=record.skill_id, model=model or "none",
                state="failed", duration=time.time() - record.created_at,
            )
            end_span(process_span, error=str(e))

    async def _handle_infer(self, record: A2ATaskRecord) -> None:
        """Handle the 'infer' skill: single prompt -> result.

        Flow
        ----
        1. Extract model, prompt, system_prompt, options from input_params
        2. Build Ollama-format payload
        3. Create QueuedRequest and enqueue via _enqueue_fn
        4. Await grant event (scheduler loads model)
        5. Forward to Ollama via httpx
        6. Collect response (streaming or non-streaming)
        7. Store result as artifact on the task record
        8. Transition task to "completed"
        """
        params = record.input_params
        model = params.get("model")
        prompt = params.get("prompt", "")
        system_prompt = params.get("system_prompt")
        options = params.get("options", {})
        stream = params.get("stream") or False  # Ollama would read a null as true

        if not model:
            record.error = "Missing 'model' parameter"
            if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                await self._notify_subscribers(
                    record.task_id,
                    {"statusUpdate": self._status_update_event(record)},
                )
            return

        # Build Ollama payload. Same use_mmap rule as the proxy: a hypothesized crash
        # mitigation (one machine; see docs/crash-prevention.md)
        options, _ = await self._options_for(model, options)
        ollama_payload = {
            "model": model,
            "prompt": prompt,
            "stream": stream,
            "options": options,
        }
        if system_prompt:
            ollama_payload["system"] = system_prompt

        # Enqueue request
        queued = QueuedRequest(
            model=model,
            endpoint="/api/generate",
            body=json.dumps(ollama_payload).encode(),
            priority=self._config.priorities.agent,
            base_priority=self._config.priorities.agent,
            tier=PriorityTier.AGENT,
            client_info=f"a2a:{record.task_id}",
        )

        try:
            grant_event, done_fn, cancel_fn = await self._enqueue_fn(queued)
        except RuntimeError as e:
            record.error = _why_not_queued(e, self.stopping)
            if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                await self._notify_subscribers(
                    record.task_id,
                    {"statusUpdate": self._status_update_event(record)},
                )
            return

        # Wait for grant (with timeout)
        if not await self._await_grant(record, grant_event, cancel_fn, model):
            return

        # Forward to Ollama
        ollama_url = f"{self._config.ollama.base_url}/api/generate"

        answered = False
        try:
            if stream:
                # Use streaming bridge
                await self._stream_ollama_to_sse(
                    record, ollama_url, ollama_payload, grant_event,
                )
                answered = record.error is None
            else:
                # Non-streaming response — use shared client if available
                if self._http_client is not None:
                    resp = await self._http_client.post(ollama_url, json=ollama_payload)
                    resp.raise_for_status()
                    result = resp.json()
                else:
                    timeout = httpx.Timeout(
                        connect=self._config.proxy.connect_timeout_seconds,
                        read=self._config.proxy.inference_timeout_seconds,
                        write=10.0,
                        pool=10.0,
                    )
                    async with httpx.AsyncClient(trust_env=False, timeout=timeout) as client:
                        resp = await client.post(ollama_url, json=ollama_payload)
                        resp.raise_for_status()
                        result = resp.json()

                response_text = result.get("response", "")
                answered = True
                record.output_artifacts = [{
                    "artifact_id": "result",
                    "parts": [{"kind": "text", "text": response_text}],
                    "metadata": {
                        "model": model,
                        "eval_count": result.get("eval_count"),
                        "total_duration": result.get("total_duration"),
                    },
                }]
                await self._notify_subscribers(record.task_id, {"artifactUpdate": {
                    "taskId": record.task_id,
                    "artifact": record.output_artifacts[0],
                    "timestamp": time.time(),
                }})

                # Mark completed (compacts to completed store)
                if self._safe_transition(record.task_id, A2ATaskState.COMPLETED):
                    await self._notify_subscribers(
                        record.task_id,
                        {"statusUpdate": self._status_update_event(record)},
                    )

                # Tiered audit with A2A identity
                audit.emit_tiered(
                    event_type="a2a_infer_complete",
                    data={
                        "task_id": record.task_id,
                        "model": model,
                        "eval_count": result.get("eval_count"),
                        "total_duration": result.get("total_duration"),
                        "status": "completed",
                    },
                    a2a_identity={
                        "skill_id": record.skill_id,
                        "task_id": record.task_id,
                        "context_id": record.context_id,
                    },
                    prompt=prompt,
                    response=response_text,
                )

                logger.info("A2A infer completed: %s (model=%s)", record.task_id, model)

        except httpx.HTTPError as e:
            record.error = why_call_failed(self._config, e, "Ollama error")
            if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                await self._notify_subscribers(
                    record.task_id,
                    {"statusUpdate": self._status_update_event(record)},
                )
            logger.error("A2A infer failed: %s (error=%s)", record.task_id, e)

        finally:
            # Release the scheduler slot on every exit: _dispatch_request
            # waits on this completion before it swaps or dispatches the
            # model's next request (else the inference_timeout + 60 s watchdog).
            grant_event.failed = not answered  # type: ignore[attr-defined]
            done_fn()

    async def _stream_ollama_to_sse(
        self,
        record: A2ATaskRecord,
        ollama_url: str,
        payload: dict,
        grant_event: asyncio.Event | None = None,
    ) -> None:
        """Bridge Ollama NDJSON streaming to A2A SSE events.

        Parameters
        ----------
        record : A2ATaskRecord
            Task record to update with streaming results.
        ollama_url : str
            Ollama endpoint URL to stream from.
        payload : dict
            Request payload to send to Ollama.
        grant_event : asyncio.Event, optional
            The grant the stream runs under; each line is a sign that it goes on.

        Flow
        ----
        1. Open httpx streaming connection to Ollama with the payload
        2. For each NDJSON line from Ollama:
           a. Parse JSON chunk
           b. Extract token from chunk.get("response") (generate) or
              chunk.get("message", {}).get("content") (chat)
           c. Create artifact update event with the token
           d. Push via _notify_subscribers()
        3. On stream end (chunk.get("done") == True):
           a. Create final artifact with accumulated response
           b. Push final status update (state=completed)
           c. Store artifact on task record
        """
        timeout = httpx.Timeout(
            connect=self._config.proxy.connect_timeout_seconds,
            read=self._config.proxy.inference_timeout_seconds,
            write=10.0,
            pool=10.0,
        )

        accumulated_text = ""
        token_index = 0
        model = payload.get("model", "")
        stream_start_time: float = 0.0

        try:
            # Use shared client if available; otherwise create a per-request one
            use_shared = self._http_client is not None
            client_cm = (
                _NoopAsyncCm(self._http_client)
                if use_shared
                else httpx.AsyncClient(trust_env=False, timeout=timeout)
            )
            async with client_cm as client, client.stream("POST", ollama_url, json=payload) as resp:
                    try:
                        resp.raise_for_status()
                    except httpx.HTTPStatusError as e:
                        # HTTP error from Ollama
                        record.error = f"Ollama HTTP {e.response.status_code}: {e}"
                        if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                            await self._notify_subscribers(
                                record.task_id,
                                {"statusUpdate": self._status_update_event(record)},
                            )
                        logger.error("A2A stream failed (HTTP): %s (error=%s)", record.task_id, e)
                        return

                    stream_start_time = time.time()

                    async for line in resp.aiter_lines():
                        note_progress(grant_event)
                        if not line.strip():
                            continue

                        try:
                            chunk = json.loads(line)
                        except json.JSONDecodeError as e:
                            # Malformed JSON, log and skip
                            logger.warning(
                                "A2A stream: malformed JSON chunk (task=%s): %s",
                                record.task_id, e,
                            )
                            continue

                        if chunk.get("error"):
                            # A load that fails this late comes as a line, after a 200.
                            raise httpx.RemoteProtocolError(str(chunk["error"]))

                        # Extract token text
                        token = ""
                        if "response" in chunk:
                            # /api/generate format
                            token = chunk.get("response", "")
                        elif "message" in chunk:
                            # /api/chat format
                            token = chunk.get("message", {}).get("content", "")

                        if token:
                            # Record time to first token
                            if token_index == 0 and stream_start_time > 0:
                                observe_llm_ttft(model, time.time() - stream_start_time)

                            accumulated_text += token

                            # Push artifact update with token
                            await self._notify_subscribers(
                                record.task_id,
                                {
                                    "artifactUpdate": {
                                        "taskId": record.task_id,
                                        "artifact": {
                                            "artifact_id": f"token-{token_index}",
                                            "parts": [{"kind": "text", "text": token}],
                                        },
                                        "timestamp": datetime.now(UTC).isoformat(),
                                    }
                                },
                            )
                            token_index += 1

                        # Check for stream completion
                        if chunk.get("done"):
                            # Store final artifact
                            record.output_artifacts = [
                                {
                                    "artifact_id": "result",
                                    "parts": [{"kind": "text", "text": accumulated_text}],
                                    "metadata": {
                                        "model": model,
                                        "stream": True,
                                        "eval_count": chunk.get("eval_count"),
                                        "total_duration": chunk.get("total_duration"),
                                    },
                                }
                            ]

                            # Mark completed (compacts to completed store)
                            if self._safe_transition(record.task_id, A2ATaskState.COMPLETED):
                                await self._notify_subscribers(
                                    record.task_id,
                                    {"statusUpdate": self._status_update_event(record)},
                                )
                            logger.info(
                                "A2A stream completed: %s (model=%s, tokens=%d)",
                                record.task_id,
                                model,
                                token_index,
                            )
                            break
                    else:
                        raise httpx.RemoteProtocolError(
                            "Ollama ended the answer before it was complete"
                        )

        except httpx.HTTPError as e:
            # Connection error or other HTTP issue
            record.error = why_call_failed(self._config, e, "Ollama stream error")
            if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                await self._notify_subscribers(
                    record.task_id,
                    {"statusUpdate": self._status_update_event(record)},
                )
            logger.error("A2A stream failed: %s (error=%s)", record.task_id, e)

        except asyncio.CancelledError:
            # Client disconnected or task canceled
            logger.info("A2A stream canceled: %s", record.task_id)
            raise

        except Exception as e:
            # Unexpected error
            record.error = f"Stream processing error: {e}"
            if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                await self._notify_subscribers(
                    record.task_id,
                    {"statusUpdate": self._status_update_event(record)},
                )
            logger.exception("A2A stream unexpected error: %s", record.task_id)

    async def _handle_status(self, record: A2ATaskRecord) -> None:
        """Handle the 'status' skill: return broker status.

        Wraps /broker/status as an A2A task response.
        Returns queue depth, loaded models, GPU health as a DataPart.
        """
        try:
            # Query current state
            loaded_raw = await self._vram.get_loaded_models() if self._vram else []
            # State-unknown sentinel (None) coerced to [] so the status skill
            # keeps answering during Ollama outages; vram_state tells clients
            # the list is unverified rather than genuinely empty.
            loaded = loaded_raw if loaded_raw is not None else []
            vram_state = "unknown" if loaded_raw is None else "ok"
            queue_depth = (
                self._scheduler.queue.total_size
                if self._scheduler and hasattr(self._scheduler, "queue")
                else 0
            )
            queue_by_model = (
                self._scheduler.queue.queue_depth_by_model()
                if self._scheduler and hasattr(self._scheduler, "queue")
                else {}
            )

            status_data = {
                "queue_depth": queue_depth,
                "queue_by_model": queue_by_model,
                "loaded_models": [m.name for m in loaded],
                "vram_state": vram_state,
                "current_model": self._scheduler.current_model if self._scheduler else None,
            }

            record.output_artifacts = [{
                "artifact_id": "status",
                "parts": [{"kind": "data", "data": status_data}],
            }]
            if self._safe_transition(record.task_id, A2ATaskState.COMPLETED):
                await self._notify_subscribers(
                    record.task_id,
                    {"statusUpdate": self._status_update_event(record)},
                )
            logger.info("A2A status completed: %s", record.task_id)

        except Exception as e:
            record.error = str(e)
            logger.exception(
                "A2A status handler error (task=%s)", record.task_id
            )
            if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                await self._notify_subscribers(
                    record.task_id,
                    {"statusUpdate": self._status_update_event(record)},
                )

    async def _handle_batch_infer(self, record: A2ATaskRecord) -> None:
        """Handle the 'batch_infer' skill: N prompts -> N results.

        Flow
        ----
        1. Parse BatchInferRequest from input_params
        2. Validate batch size <= config.a2a.max_batch_size
        3. Enqueue FIRST prompt through scheduler to ensure model is loaded
        4. After grant, create a Reservation to prevent model eviction during batch
        5. Process remaining prompts DIRECTLY via Ollama while the model stays loaded; one
           that has to load it again goes through the queue like the first
        6. Collect partial results with per-prompt status (index, status, response/error)
        7. Push artifact updates via _notify_subscribers as each prompt completes
        8. When all done, create BatchInferResult artifact
        9. Clean up reservation
        10. Transition task to completed
        """
        done_fn: Callable[[], None] | None = None
        answered = False
        try:
            # Parse and validate request
            params = record.input_params
            model = params.get("model")
            prompts = params.get("prompts", [])
            system_prompt = params.get("system_prompt")
            options = params.get("options", {})
            priority = params.get("priority", self._config.priorities.agent)

            if not model:
                record.error = "Missing 'model' parameter"
                if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                    await self._notify_subscribers(
                        record.task_id,
                        {"statusUpdate": self._status_update_event(record)},
                    )
                return

            if not prompts:
                record.error = "Missing or empty 'prompts' parameter"
                if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                    await self._notify_subscribers(
                        record.task_id,
                        {"statusUpdate": self._status_update_event(record)},
                    )
                return

            if len(prompts) > self._config.a2a.max_batch_size:
                record.error = (
                    f"Batch size {len(prompts)} exceeds max"
                    f" {self._config.a2a.max_batch_size}"
                )
                if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                    await self._notify_subscribers(
                        record.task_id,
                        {"statusUpdate": self._status_update_event(record)},
                    )
                return

            # Initialize results tracking
            results: list[dict[str, Any]] = []
            succeeded = 0
            failed = 0
            options, elsewhere = await self._options_for(model, options)
            refused: str | None = None  # Ollama's last answer, if it was such a no

            async def push_progress() -> None:
                await self._notify_subscribers(record.task_id, {"artifactUpdate": {
                    "taskId": record.task_id,
                    "artifact": {
                        "artifact_id": "batch-progress",
                        "parts": [{"kind": "data", "data": {
                            "results": results.copy(),
                            "total": len(prompts),
                            "succeeded": succeeded,
                            "failed": failed,
                        }}],
                    },
                    "timestamp": time.time(),
                }})

            # Step 1: Enqueue first prompt through scheduler to load model
            first_ollama_payload = {
                "model": model,
                "prompt": prompts[0],
                "stream": False,
                "options": options,
            }
            if system_prompt:
                first_ollama_payload["system"] = system_prompt

            def queued(payload: dict[str, Any]) -> QueuedRequest:
                return QueuedRequest(
                    model=model,
                    endpoint="/api/generate",
                    body=json.dumps(payload).encode(),
                    priority=priority,
                    base_priority=priority,
                    tier=PriorityTier.AGENT,
                    client_info=f"a2a:batch:{record.task_id}",
                )

            try:
                grant_event, done_fn, cancel_fn = await self._enqueue_fn(
                    queued(first_ollama_payload),
                )
            except RuntimeError as e:
                record.error = _why_not_queued(e, self.stopping)
                if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                    await self._notify_subscribers(
                        record.task_id,
                        {"statusUpdate": self._status_update_event(record)},
                    )
                return

            # Wait for grant with timeout
            if not await self._await_grant(record, grant_event, cancel_fn, model):
                return

            if self._scheduler is not None:
                self._scheduler.observe_strain()

            # Step 2: Create reservation to prevent model eviction
            reservation = Reservation(
                model=model,
                remaining_requests=len(prompts),
                priority=PriorityTier.INTERACTIVE,
                expires_at=time.time() + self._config.a2a.reservation_timeout_seconds,
            )
            self._reservations[reservation.reservation_id] = reservation
            logger.info(
                "Created reservation %s for batch task %s (model=%s, prompts=%d)",
                reservation.reservation_id,
                record.task_id,
                model,
                len(prompts),
            )

            # Step 3: Process all prompts via Ollama
            ollama_url = f"{self._config.ollama.base_url}/api/generate"
            timeout = httpx.Timeout(
                connect=self._config.proxy.connect_timeout_seconds,
                read=self._config.proxy.inference_timeout_seconds,
                write=10.0,
                pool=10.0,
            )

            # Use shared client if available; otherwise create per-request
            use_shared = self._http_client is not None
            client_cm = (
                _NoopAsyncCm(self._http_client)
                if use_shared
                else httpx.AsyncClient(trust_env=False, timeout=timeout)
            )

            try:
                async with client_cm as client:
                    # First prompt
                    try:
                        resp = await client.post(ollama_url, json=first_ollama_payload)
                        resp.raise_for_status()
                        result = resp.json()
                        response_text = result.get("response", "")
                        results.append(
                            {"index": 0, "status": "completed", "response": response_text}
                        )
                        answered = True
                        succeeded += 1
                        reservation.remaining_requests -= 1
                    except httpx.HTTPError as e:
                        why = why_call_failed(self._config, e, "Ollama error")
                        results.append({"index": 0, "status": "failed", "error": why})
                        failed += 1
                        refused = why if _refused_untouched(e) else None

                    await push_progress()

                    # Step 4: Process remaining prompts directly via Ollama
                    for idx, prompt in enumerate(prompts[1:], start=1):
                        ollama_payload = {
                            "model": model,
                            "prompt": prompt,
                            "stream": False,
                            "options": options,
                        }
                        if system_prompt:
                            ollama_payload["system"] = system_prompt

                        # The scheduler granted the batch once; from here on the
                        # prompts skip it, so check the card before each (ADR-014)
                        # and rest where it would have made a request wait. A cloud
                        # model has no part in the card.
                        if elsewhere:
                            blocked = CUT_OFF if self.stopping else None
                        else:
                            blocked = await self._rest_before_prompt(grant_event)
                        absent = (
                            blocked is None and not elsewhere and self._vram is not None
                            and await self._vram.has_to_load(model)
                        )
                        if absent and refused is not None:
                            # It is not loaded because Ollama said no, and that holds for
                            # the other prompts too. In line each would cost a load's turn.
                            blocked = refused
                        elif absent:
                            # Ollama has dropped the model. The prompt would load it
                            # past every limit, so it waits in line like the first one.
                            grant_event.failed = not answered  # type: ignore[attr-defined]
                            done_fn()
                            done_fn = None
                            try:
                                grant_event, done_fn, cancel_fn = await self._enqueue_fn(
                                    queued(ollama_payload),
                                )
                                answered = False
                                blocked = await self._why_no_turn(
                                    record, grant_event, cancel_fn, model,
                                )
                            except RuntimeError as e:
                                blocked = _why_not_queued(e, self.stopping)
                        if blocked is not None:
                            results.extend(
                                {"index": i, "status": "failed", "error": blocked}
                                for i in range(idx, len(prompts))
                            )
                            failed += len(prompts) - idx
                            logger.warning(
                                "Batch %s stopped at prompt %d of %d: %s",
                                record.task_id, idx, len(prompts), blocked,
                            )
                            await push_progress()
                            break

                        try:
                            resp = await client.post(ollama_url, json=ollama_payload)
                            resp.raise_for_status()
                            result = resp.json()
                            response_text = result.get("response", "")
                            results.append(
                                {
                                    "index": idx,
                                    "status": "completed",
                                    "response": response_text,
                                }
                            )
                            answered = True
                            refused = None
                            succeeded += 1
                            reservation.remaining_requests -= 1
                        except httpx.HTTPError as e:
                            why = why_call_failed(self._config, e, "Ollama error")
                            results.append({"index": idx, "status": "failed", "error": why})
                            failed += 1
                            refused = why if _refused_untouched(e) else None

                        await push_progress()

            finally:
                # Step 5: Clean up reservation
                if reservation.reservation_id in self._reservations:
                    del self._reservations[reservation.reservation_id]
                    logger.info(
                        "Cleaned up reservation %s for batch task %s",
                        reservation.reservation_id,
                        record.task_id,
                    )

            # Step 6: Create final artifact
            record.output_artifacts = [
                {
                    "artifact_id": "batch-result",
                    "parts": [
                        {
                            "kind": "data",
                            "data": {
                                "results": results,
                                "total": len(prompts),
                                "succeeded": succeeded,
                                "failed": failed,
                            },
                        }
                    ],
                    "metadata": {"model": model, "batch_size": len(prompts)},
                }
            ]

            # Mark completed (compacts to completed store)
            if self._safe_transition(record.task_id, A2ATaskState.COMPLETED):
                await self._notify_subscribers(
                    record.task_id,
                    {"statusUpdate": self._status_update_event(record)},
                )
            # Tiered audit with A2A identity
            audit.emit_tiered(
                event_type="a2a_batch_infer_complete",
                data={
                    "task_id": record.task_id,
                    "model": model,
                    "batch_size": len(prompts),
                    "succeeded": succeeded,
                    "failed": failed,
                    "status": "completed",
                },
                a2a_identity={
                    "skill_id": record.skill_id,
                    "task_id": record.task_id,
                    "context_id": record.context_id,
                },
            )

            logger.info(
                "A2A batch_infer completed: %s (model=%s, prompts=%d, succeeded=%d, failed=%d)",
                record.task_id,
                model,
                len(prompts),
                succeeded,
                failed,
            )

        except httpx.HTTPError as e:
            record.error = why_call_failed(self._config, e, "Ollama error")
            if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                await self._notify_subscribers(
                    record.task_id,
                    {"statusUpdate": self._status_update_event(record)},
                )
            logger.error("A2A batch_infer failed: %s (error=%s)", record.task_id, e)

        finally:
            # The whole batch is the granted work: holding the slot until the
            # last prompt keeps the scheduler from swapping another model in
            # while the direct-to-Ollama prompts still run.
            if done_fn is not None:
                grant_event.failed = not answered  # type: ignore[attr-defined]
                done_fn()

    def _longest_reservation(self) -> float:
        """The longest lifetime an agent may ask for, never below the configured default."""
        limits = self._config.a2a
        return max(limits.reservation_max_timeout_seconds, limits.reservation_timeout_seconds)

    async def _rest_before_prompt(self, grant_event: asyncio.Event) -> str | None:
        """Wait as long as the scheduler would let the next request of a batch wait.

        Returns ``None`` to go on, or why the card takes no more of this batch: the
        broker stops, the card can't be read, or it had to rest for longer than a
        request waits in the queue.
        """
        begun = time.monotonic()
        note_progress(grant_event)
        await asyncio.sleep(self._config.scheduler.min_inference_gap_seconds)
        while True:
            blocked = CUT_OFF if self.stopping else gpu_block_reason(self._config.gpu)
            if blocked is not None:
                return blocked
            held = gpu_limit_reason(self._config.gpu)
            if held is None and self._scheduler is not None:
                rest = self._scheduler.strain_decision()
                held = rest.reason if rest.hold is True else None
            if held is None:
                return None
            if time.monotonic() - begun >= self._config.proxy.queue_timeout_seconds:
                return f"The card had to rest for too long: {held}"
            note_progress(grant_event)
            await asyncio.sleep(_REST_POLL_SECONDS)

    async def _handle_preload(self, record: A2ATaskRecord) -> None:
        """Handle the 'preload' skill: reserve model for N requests.

        Flow
        ----
        1. Parse ReservationRequest from input_params
        2. Validate that the model is in config.models or installed
        3. Check VRAM availability via VRAMTracker.can_load_model(), and the card's heat
        4. Queue a load request; once granted, send it to Ollama inside the slot
        5. Create Reservation:
           - remaining_requests = req.num_requests
           - expires_at = now + (req.timeout_seconds or config.a2a.reservation_timeout_seconds)
           - priority = req.priority
        6. Store in self._reservations[reservation_id]
        7. Return artifact with reservation_id, model, num_requests, expires_at
        8. Transition task to completed
        """
        done_fn: Callable[[], None] | None = None
        loaded = False
        try:
            # Parse and validate request
            params = record.input_params
            model = params.get("model")
            num_requests = params.get("num_requests", 10)
            timeout_seconds = params.get(
                "timeout_seconds", self._config.a2a.reservation_timeout_seconds
            )
            priority = params.get("priority", PriorityTier.INTERACTIVE)

            if not model:
                record.error = "Missing 'model' parameter"
                if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                    await self._notify_subscribers(
                        record.task_id,
                        {"statusUpdate": self._status_update_event(record)},
                    )
                return

            # Declared or installed: a name that is neither can't be loaded, and
            # trying would unload another model for it
            known = registry_lookup(self._config.models, model)
            if known is None and not await self._is_installed(model):
                record.error = f"Unknown model: {model} is neither in the config nor installed"
                if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                    await self._notify_subscribers(
                        record.task_id,
                        {"statusUpdate": self._status_update_event(record)},
                    )
                return

            # Validate num_requests
            if num_requests <= 0 or num_requests > self._config.a2a.reservation_max_requests:
                record.error = (
                    f"num_requests must be between 1 and"
                    f" {self._config.a2a.reservation_max_requests}"
                )
                if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                    await self._notify_subscribers(
                        record.task_id,
                        {"statusUpdate": self._status_update_event(record)},
                    )
                return

            # The lease's lifetime, and how long Ollama keeps the model loaded:
            # keep_alive -1 would pin it in Ollama for good.
            if (
                isinstance(timeout_seconds, bool)
                or not isinstance(timeout_seconds, int | float)
                or not math.isfinite(timeout_seconds)
                or timeout_seconds <= 0
            ):
                record.error = "timeout_seconds must be a positive number of seconds"
                if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                    await self._notify_subscribers(
                        record.task_id,
                        {"statusUpdate": self._status_update_event(record)},
                    )
                return

            longest = self._longest_reservation()
            if timeout_seconds > longest:
                record.error = (
                    f"timeout_seconds may be {longest:g} at most"
                    " (a2a.reservation_max_timeout_seconds)"
                )
                if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                    await self._notify_subscribers(
                        record.task_id,
                        {"statusUpdate": self._status_update_event(record)},
                    )
                return

            # Check VRAM availability
            can_load, reason = await self._vram.can_load_model(model)
            # It leaves heat to its callers. A small model that is always allowed waits
            # in the queue instead, where the scheduler holds it until the card is cool.
            if can_load and not (known is not None and known.always_allowed):
                hot = gpu_limit_reason(self._config.gpu, heat_only=True)
                if hot is not None:
                    can_load, reason = False, hot
            if not can_load:
                if reason == VRAM_STATE_UNKNOWN_REASON:
                    reason = ollama_silent_text(self._config.ollama.base_url)
                record.error = f"Cannot load model {model}: {reason}"
                if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                    await self._notify_subscribers(
                        record.task_id,
                        {"statusUpdate": self._status_update_event(record)},
                    )
                return

            # The load the scheduler books a swap, VRAM and a swap-brake token
            # for. Same options as the proxy, so the next /api request does not
            # reload the model (and a long-context tag is not loaded at its full
            # built-in context, outside the booking).
            load_options = self._config.request_overrides.with_use_mmap(None)
            num_ctx = default_num_ctx(self._config, model)
            if num_ctx is not None:
                load_options["num_ctx"] = num_ctx
            load_payload = {
                "model": model,
                "prompt": "",
                "stream": False,
                "keep_alive": timeout_seconds,
                "options": load_options,
            }

            queued = QueuedRequest(
                model=model,
                endpoint="/api/generate",
                body=json.dumps(load_payload).encode(),
                priority=(
                    priority if isinstance(priority, float)
                    else self._config.priorities.interactive
                ),
                base_priority=(
                    priority if isinstance(priority, float)
                    else self._config.priorities.interactive
                ),
                tier=PriorityTier.INTERACTIVE,
                client_info=f"a2a:preload:{record.task_id}",
            )

            try:
                grant_event, done_fn, cancel_fn = await self._enqueue_fn(queued)
            except RuntimeError as e:
                record.error = _why_not_queued(e, self.stopping)
                if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                    await self._notify_subscribers(
                        record.task_id,
                        {"statusUpdate": self._status_update_event(record)},
                    )
                return

            # Wait for grant (the scheduler has made room for the model)
            if not await self._await_grant(record, grant_event, cancel_fn, model):
                return

            # Load the model inside the granted slot: the scheduler holds its
            # next dispatch for this model until done_fn.
            timeout = httpx.Timeout(
                connect=self._config.proxy.connect_timeout_seconds,
                read=self._config.proxy.inference_timeout_seconds,
                write=10.0,
                pool=10.0,
            )
            client_cm = (
                _NoopAsyncCm(self._http_client)
                if self._http_client is not None
                else httpx.AsyncClient(trust_env=False, timeout=timeout)
            )
            async with client_cm as client:
                resp = await client.post(
                    f"{self._config.ollama.base_url}/api/generate", json=load_payload,
                )
                resp.raise_for_status()
                loaded = True

            # Create reservation (backward compat)
            reservation = Reservation(
                model=model,
                remaining_requests=num_requests,
                priority=PriorityTier.INTERACTIVE,
                expires_at=time.time() + timeout_seconds,
            )
            self._reservations[reservation.reservation_id] = reservation

            logger.info(
                "Created reservation %s for model %s (requests=%d, timeout=%ds)",
                reservation.reservation_id,
                model,
                num_requests,
                timeout_seconds,
            )

            # Create hybrid lease (upgrade from simple reservation)
            lease = self.create_lease(
                model=model,
                max_requests=num_requests,
                ttl_seconds=timeout_seconds,
                idle_timeout=60.0,
                reservation_id=reservation.reservation_id,
            )

            # Return artifact with reservation and lease details
            record.output_artifacts = [
                {
                    "artifact_id": "reservation",
                    "parts": [
                        {
                            "kind": "data",
                            "data": {
                                "reservation_id": reservation.reservation_id,
                                "lease_id": lease.lease_id,
                                "fencing_token": lease.fencing_token,
                                "model": model,
                                "num_requests": num_requests,
                                "remaining_requests": num_requests,
                                "expires_at": reservation.expires_at,
                                "idle_timeout": 60.0,
                            },
                        }
                    ],
                    "metadata": {"model": model, "priority": str(priority)},
                }
            ]

            # Mark completed (compacts to completed store)
            if self._safe_transition(record.task_id, A2ATaskState.COMPLETED):
                await self._notify_subscribers(
                    record.task_id,
                    {"statusUpdate": self._status_update_event(record)},
                )
            # Tiered audit with A2A identity
            audit.emit_tiered(
                event_type="a2a_preload_complete",
                data={
                    "task_id": record.task_id,
                    "model": model,
                    "reservation_id": reservation.reservation_id,
                    "lease_id": lease.lease_id,
                    "num_requests": num_requests,
                    "status": "completed",
                },
                a2a_identity={
                    "skill_id": record.skill_id,
                    "task_id": record.task_id,
                    "context_id": record.context_id,
                },
            )

            logger.info(
                "A2A preload completed: %s (model=%s, reservation=%s)",
                record.task_id,
                model,
                reservation.reservation_id,
            )

        except Exception as e:
            record.error = why_call_failed(self._config, e, "Preload error")
            if self._safe_transition(record.task_id, A2ATaskState.FAILED):
                await self._notify_subscribers(
                    record.task_id,
                    {"statusUpdate": self._status_update_event(record)},
                )
            logger.error("A2A preload failed: %s (error=%s)", record.task_id, e)

        finally:
            # The load ran inside the slot; it goes back once the reservation
            # and lease exist, or on any failure.
            if done_fn is not None:
                grant_event.failed = not loaded  # type: ignore[attr-defined]
                done_fn()

    async def _is_installed(self, model: str) -> bool:
        """True when Ollama lists the model, or can't be asked: loading it will tell."""
        if self._vram is None:
            return True
        installed = await self._vram.installed_models()
        return installed is None or model_key(model) in {model_key(m) for m in installed}

    # ── Reservation Management ──────────────────────────────────────────

    def has_active_reservation(self, model: str) -> bool:
        """Check if any active reservation exists for a model.

        Called by the scheduler before evicting a model.
        Also checks hybrid leases for active reservations.

        Parameters
        ----------
        model : str
            Model name to check.

        Returns
        -------
        bool
            True if an active reservation or lease exists, False otherwise.
        """
        now = time.time()
        # A lease that has just run out is swept only every 30 s.
        over = {
            lease.reservation_id for lease in self._leases.values() if self._run_out(lease)[0]
        }
        for r in self._reservations.values():
            if (
                r.reservation_id not in over
                and model_key(r.model) == model_key(model)
                and r.remaining_requests > 0
                and now < r.expires_at
            ):
                return True
        # Also check hybrid leases
        return bool(self.has_active_lease(model))

    # ── Lease Management ───────────────────────────────────────────────

    def _next_fencing_token(self) -> int:
        """Generate next monotonically increasing fencing token."""
        self._fencing_counter += 1
        return self._fencing_counter

    def create_lease(
        self,
        model: str,
        max_requests: int = 100,
        ttl_seconds: float = 600.0,
        idle_timeout: float = 60.0,
        reservation_id: str | None = None,
    ) -> ModelLease:
        """Create a new model lease with fencing token.

        Parameters
        ----------
        model : str
            Model name to lease.
        max_requests : int
            Maximum number of requests allowed on this lease.
        ttl_seconds : float
            Absolute TTL in seconds from now.
        idle_timeout : float
            Seconds of inactivity before lease expires.
        reservation_id : str, optional
            A reservation that ends together with the lease.

        Returns
        -------
        ModelLease
            The newly created lease with a unique fencing token.

        Notes
        -----
        Creates unconditionally — multiple leases per model are allowed.
        Callers wanting single-grant-per-model semantics must use
        :meth:`try_create_lease`; checking :meth:`has_active_lease` first
        is a TOCTOU race.
        """
        with self._lease_lock:
            lease = ModelLease(
                model=model,
                max_requests=max_requests,
                remaining_requests=max_requests,
                expiry=time.monotonic() + ttl_seconds,
                idle_timeout=idle_timeout,
                fencing_token=self._next_fencing_token(),
                reservation_id=reservation_id,
            )
            self._leases[lease.lease_id] = lease
        logger.info(
            "Lease created: %s model=%s requests=%d ttl=%.0fs idle=%.0fs token=%d",
            lease.lease_id, model, max_requests, ttl_seconds, idle_timeout, lease.fencing_token,
        )
        return lease

    def try_create_lease(
        self,
        model: str,
        max_requests: int = 100,
        ttl_seconds: float = 600.0,
        idle_timeout: float = 60.0,
    ) -> ModelLease | None:
        """Atomically create a lease iff no active lease exists for the model.

        Closes the TOCTOU window in the
        ``if not has_active_lease(model): create_lease(model)`` pattern:
        the check and the create happen under the same lock, so two
        concurrent acquirers can never both be granted.

        Parameters are identical to :meth:`create_lease`.

        Returns
        -------
        ModelLease | None
            The new lease, or ``None`` if an active lease already holds
            the model (the caller lost the race or arrived late).
        """
        with self._lease_lock:
            if self.has_active_lease(model):
                return None
            return self.create_lease(
                model=model,
                max_requests=max_requests,
                ttl_seconds=ttl_seconds,
                idle_timeout=idle_timeout,
            )

    def validate_lease(self, lease_id: str, fencing_token: int) -> tuple[bool, str]:
        """Validate a lease is active and fencing token matches.

        Parameters
        ----------
        lease_id : str
            Lease ID to validate.
        fencing_token : int
            Expected fencing token (must match current lease token).

        Returns
        -------
        tuple[bool, str]
            (valid, reason) — True if lease is active and token matches.
        """
        if lease_id not in self._leases:
            return False, "Lease not found"

        lease = self._leases[lease_id]

        if lease.fencing_token != fencing_token:
            return (
                False,
                f"Stale fencing token: got {fencing_token},"
                f" expected {lease.fencing_token}",
            )

        should_release, reason = self._run_out(lease)
        if should_release:
            return False, f"Lease expired: {reason}"

        return True, "OK"

    def release_lease(self, lease_id: str) -> bool:
        """Explicitly release a lease.

        Parameters
        ----------
        lease_id : str
            Lease ID to release.

        Returns
        -------
        bool
            True if lease was found and released, False otherwise.
        """
        if lease_id not in self._leases:
            return False

        lease = self._leases[lease_id]
        lease.state = LeaseState.RELEASED
        del self._leases[lease_id]
        self._reservations.pop(lease.reservation_id or "", None)
        logger.info("Lease released: %s model=%s", lease_id, lease.model)
        return True

    def _run_out(self, lease: ModelLease) -> tuple[bool, str]:
        """Whether a lease is over, and why. A model at work is not idle.

        One answer can take longer than the idle limit, and so can the wait for it.
        """
        over, reason = lease.should_release()
        if reason == "IDLE" and self._in_use_fn is not None and self._in_use_fn(lease.model):
            lease.touch()
            return False, ""
        return over, reason

    def drop_ended_leases(self, model: str | None = None) -> None:
        """Forget the leases that are over, and their reservations: all, or one model's.

        Also called before a request for *model* joins the queue. From then on the model
        is in use, and a lease that ended before must not take that for its own.
        """
        for lid, lease in list(self._leases.items()):
            if model is not None and model_key(lease.model) != model_key(model):
                continue
            over, reason = self._run_out(lease)
            if over:
                lease.state = LeaseState.EXPIRED
                del self._leases[lid]
                self._reservations.pop(lease.reservation_id or "", None)
                logger.debug("Cleaned up expired lease: %s (reason=%s)", lid, reason)

    def note_use(self, model: str) -> None:
        """A request for a leased model counts as a sign of life from its holder."""
        for lease in self._leases.values():
            if model_key(lease.model) == model_key(model) and not self._run_out(lease)[0]:
                lease.touch()

    def has_active_lease(self, model: str) -> bool:
        """Check if any active lease exists for a model.

        Parameters
        ----------
        model : str
            Model name to check.

        Returns
        -------
        bool
            True if an active lease exists, False otherwise.
        """
        with self._lease_lock:
            for lease in self._leases.values():
                should_release, _ = self._run_out(lease)
                same = model_key(lease.model) == model_key(model)
                if same and not should_release:
                    return True
            return False

    def get_snapshot(self, max_tasks: int = 5, max_leases: int = 5) -> dict:
        """Return a compact snapshot of current A2A state for dashboards.

        Returns
        -------
        dict
            {
              "summary": {"total": int, "submitted": int, "working": int,
                          "completed": int, "failed": int, "canceled": int},
              "tasks": [{"task_id": str, "state": str, "skill_id": str,
                         "model": str}, ...],  # most recent first, up to max_tasks
              "leases": [{"lease_id": str, "model": str, "state": str,
                          "remaining_requests": int,
                          "ttl_remaining": float}, ...]  # up to max_leases
            }
        """
        states = ["submitted", "working", "completed", "failed", "canceled"]
        summary: dict[str, int] = {s: self._store.count_by_state(s) for s in states}
        summary["total"] = sum(summary.values())

        # Most-recent active tasks
        active = self._store.list_active()[:max_tasks]
        tasks = [
            {
                "task_id": r.task_id,
                "state": r.state.value,
                "skill_id": r.skill_id,
                "model": (r.input_params or {}).get("model", ""),
            }
            for r in active
        ]

        leases_snapshot: list[dict] = []
        now = time.monotonic()
        for lease in list(self._leases.values())[:max_leases]:
            state_val = lease.state.value if hasattr(lease.state, "value") else str(lease.state)
            leases_snapshot.append(
                {
                    "lease_id": lease.lease_id,
                    "model": lease.model,
                    "state": state_val,
                    "remaining_requests": lease.remaining_requests,
                    "ttl_remaining": max(0.0, lease.expiry - now),
                }
            )

        return {"summary": summary, "tasks": tasks, "leases": leases_snapshot}

    async def _cleanup_expired_reservations(self) -> None:
        """Periodically clean up expired reservations and leases.

        Runs every 30 seconds to remove reservations that have expired
        or have no remaining requests, and leases that should be released.
        """
        while True:
            await asyncio.sleep(_SWEEP_SECONDS)
            now = time.time()
            # Clean up reservations
            expired_res = [
                rid
                for rid, r in self._reservations.items()
                if now >= r.expires_at or r.remaining_requests <= 0
            ]
            for rid in expired_res:
                del self._reservations[rid]
                logger.debug("Cleaned up expired reservation: %s", rid)

            self.drop_ended_leases()

    # ── Agent Card ──────────────────────────────────────────────────────

    def build_public_card(self) -> dict:
        """Build the Tier 1 public agent card (no auth required).

        Returns a stripped-down card with NO infrastructure details:
        no model names, no VRAM data, no queue depth, no GPU info.
        Only generic identity, protocol capabilities, broad skill
        categories, and authentication requirements.

        Returns
        -------
        dict
            A2A AgentCard with generic info and securitySchemes only.
        """
        card: dict[str, Any] = {
            "name": "BASTION GPU Inference Broker",
            "description": "GPU inference broker with scheduling, batching, and model management",
            "url": self._config.server.external_url,
            "version": __import__("bastion").__version__,
            "serviceEndpoint": f"{self._config.server.external_url}/a2a",
            "protocolVersion": "0.1",
            "capabilities": {
                "streaming": True,
                "pushNotifications": False,
            },
            "skills": [
                {"id": "infer", "name": "Single Prompt Inference"},
                {"id": "batch_infer", "name": "Batch Inference"},
                {"id": "preload", "name": "Preload Model"},
                {"id": "status", "name": "Broker Status"},
            ],
        }

        # Always advertise security schemes so unauthenticated callers
        # know how to authenticate for the extended card / task endpoints.
        card["securitySchemes"] = {
            "BearerToken": {
                "type": "http",
                "scheme": "bearer",
                "description": "A2A bearer token for task and extended card endpoints",
            }
        }
        card["security"] = [{"BearerToken": []}]

        return card

    async def build_extended_card(self) -> dict:
        """Build the Tier 2 extended agent card (A2A auth required).

        Returns detailed capability info for authenticated A2A agents:
        specific model families, capability parameters, availability
        status, and supported model list. Still does NOT expose raw
        VRAM numbers, queue depth, or GPU hardware details (those
        remain in Tier 3: /broker/status).

        Returns
        -------
        dict
            A2A AgentCard with model details and availability status.
        """
        # Determine availability based on circuit breaker state
        if self._circuit_breaker and self._circuit_breaker.state == "open":
            availability = "unavailable"
        elif self._circuit_breaker and self._circuit_breaker.state == "half_open":
            availability = "degraded"
        else:
            availability = "available"

        # Build supported models list from config
        supported_models: list[dict[str, Any]] = []
        for model_name, model_info in self._config.models.items():
            entry: dict[str, Any] = {
                "name": model_name,
                "vram_gb": model_info.vram_gb,
                "default_num_ctx": model_info.default_num_ctx,
                "tags": model_info.tags,
            }
            supported_models.append(entry)

        card: dict[str, Any] = {
            "name": "BASTION GPU Inference Broker",
            "description": "GPU inference broker with scheduling, batching, and model management",
            "url": self._config.server.external_url,
            "version": __import__("bastion").__version__,
            "serviceEndpoint": f"{self._config.server.external_url}/a2a",
            "protocolVersion": "0.1",
            "capabilities": {
                "streaming": True,
                "pushNotifications": False,
                "batch": True,
                "reservations": True,
            },
            "availability": availability,
            "supported_models": supported_models,
            "skills": [
                {
                    "id": "infer",
                    "name": "Single Prompt Inference",
                    "description": "Execute a single prompt through the scheduler",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "model": {
                                "type": "string",
                                "description": "Model name to use for inference",
                            },
                            "prompt": {
                                "type": "string",
                                "description": "Prompt text to process",
                            },
                            "system_prompt": {
                                "type": "string",
                                "description": "Optional system prompt",
                            },
                            "options": {
                                "type": "object",
                                "description": "Ollama options (temperature, etc.)",
                            },
                            "stream": {
                                "type": "boolean",
                                "description": "Enable SSE streaming",
                                "default": False,
                            },
                        },
                        "required": ["model", "prompt"],
                    },
                    "outputSchema": {
                        "type": "object",
                        "properties": {
                            "response": {"type": "string"},
                            "model": {"type": "string"},
                            "eval_count": {"type": "integer"},
                            "total_duration": {"type": "integer"},
                        },
                    },
                },
                {
                    "id": "status",
                    "name": "Broker Status",
                    "description": (
                        "Get the queue depth, the queue per model, the loaded models and the "
                        "current model. Takes no input. Returns no GPU temperature, power or "
                        "VRAM figures; GET /broker/status has those."
                    ),
                    "inputSchema": {"type": "object", "properties": {}},
                    "outputSchema": {
                        "type": "object",
                        "properties": {
                            "queue_depth": {"type": "integer"},
                            "queue_by_model": {"type": "object"},
                            "loaded_models": {"type": "array", "items": {"type": "string"}},
                            "vram_state": {
                                "type": "string",
                                "enum": ["ok", "unknown"],
                                "description": (
                                    "unknown: Ollama could not be read, so an empty "
                                    "loaded_models does not mean that nothing is loaded"
                                ),
                            },
                            "current_model": {"type": "string"},
                        },
                    },
                },
                {
                    "id": "batch_infer",
                    "name": "Batch Inference",
                    "description": (
                        "Run several prompts on one model with a single model load. Each prompt "
                        "gets its own entry in results (index, status, and response or error), "
                        "so one failed prompt does not fail the batch. An empty or oversized "
                        "prompts list fails the whole task."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "model": {
                                "type": "string",
                                "description": "Model name to use for every prompt",
                            },
                            "prompts": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": (
                                    f"1 to {self._config.a2a.max_batch_size} prompt texts"
                                ),
                            },
                            "system_prompt": {
                                "type": "string",
                                "description": "Optional system prompt, sent with every prompt",
                            },
                            "options": {
                                "type": "object",
                                "description": "Ollama options, applied to every prompt",
                            },
                        },
                        "required": ["model", "prompts"],
                    },
                    "outputSchema": {
                        "type": "object",
                        "properties": {
                            "results": {"type": "array"},
                            "total": {"type": "integer"},
                            "succeeded": {"type": "integer"},
                            "failed": {"type": "integer"},
                        },
                    },
                },
                {
                    "id": "preload",
                    "name": "Preload Model",
                    "description": (
                        "Load a model now and reserve it, so the scheduler does not evict it "
                        "before your requests arrive. The reservation ends at expires_at. The "
                        "task fails if the model cannot be loaded."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "model": {
                                "type": "string",
                                "description": (
                                    "A name from supported_models, or any installed model"
                                ),
                            },
                            "num_requests": {
                                "type": "integer",
                                "description": (
                                    "How many requests you expect to send, 1 to "
                                    f"{self._config.a2a.reservation_max_requests}"
                                ),
                                "default": 10,
                            },
                            "timeout_seconds": {
                                "type": "number",
                                "description": (
                                    "How long to hold the reservation, in seconds; must be "
                                    f"greater than 0 and at most {self._longest_reservation():g}"
                                ),
                                "default": self._config.a2a.reservation_timeout_seconds,
                            },
                        },
                        "required": ["model"],
                    },
                    "outputSchema": {
                        "type": "object",
                        "properties": {
                            "reservation_id": {"type": "string"},
                            "model": {"type": "string"},
                            "expires_at": {"type": "number"},
                        },
                    },
                },
            ],
        }

        # Without tokens of their own the agent routes take the broker's key.
        if self._config.a2a.tokens or self._config.auth.enabled:
            card["securitySchemes"] = {
                "BearerToken": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": "A2A bearer token for task and extended card endpoints",
                }
            }
            card["security"] = [{"BearerToken": []}]

        return card

    # ── Helpers ─────────────────────────────────────────────────────────

    def _task_to_dict(self, record: A2ATaskRecord) -> dict:
        """Convert A2ATaskRecord to A2A Task dict format.

        Parameters
        ----------
        record : A2ATaskRecord
            Internal task record.

        Returns
        -------
        dict
            A2A Task object.
        """
        return {
            "id": record.task_id,
            "contextId": record.context_id,
            "status": {
                "state": record.state.value,
                "message": record.error if record.error else None,
            },
            "artifacts": record.output_artifacts,
            "created_at": record.created_at,
            "updated_at": record.updated_at,
        }

    def _status_update_event(self, record: A2ATaskRecord) -> dict:
        """Build a TaskStatusUpdateEvent for SSE.

        Parameters
        ----------
        record : A2ATaskRecord
            Task record.

        Returns
        -------
        dict
            SSE event dict.
        """
        event = {
            "taskId": record.task_id,
            "status": {
                "state": record.state.value,
                "message": record.error if record.error else None,
            },
            "timestamp": record.updated_at,
        }
        # Mark terminal states so generators can detect end-of-stream
        if record.state in (A2ATaskState.COMPLETED, A2ATaskState.FAILED, A2ATaskState.CANCELED):
            event["final"] = True
        return event

    async def _notify_subscribers(self, task_id: str, event: dict) -> None:
        """Push event to all SSE subscribers via the TaskStore.

        Delegates to TaskStore.notify_subscribers which handles bounded
        queues with drop-oldest strategy.
        """
        await self._store.notify_subscribers(task_id, event)
