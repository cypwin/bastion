"""A scheduler slot and the work that holds it.

The scheduler grants a request a slot, and unloads the model or sends it more work
only when the slot comes back. So the two have to end together: work that nobody
waits for any more is stopped, and a slot goes back only once its work has ended.

What the two sides tell each other hangs on the grant event, the one object both
have in hand.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable, Iterator
from typing import Any, TypeVar

from starlette.requests import ClientDisconnect, Request

T = TypeVar("T")

# The mark on a grant withdrawn because the broker stops.
SHUTTING_DOWN = "shutting_down"

# How often a waiting request looks whether Ollama has gone.
_LOOK_FOR_OLLAMA_SECONDS = 1.0


class WorkStoppedError(Exception):
    """The broker ended this work itself. The text says why, for the client."""


def note_progress(grant: asyncio.Event | None) -> None:
    """Say that the work behind *grant* has just moved on."""
    if grant is not None:
        grant.progress_at = time.monotonic()  # type: ignore[attr-defined]


def let_broker_stop(grant: asyncio.Event | None, stop: Callable[[str], None]) -> None:
    """Name what ends the work behind *grant*. It is given the reason."""
    if grant is not None:
        grant.stop_work = stop  # type: ignore[attr-defined]


# Stand-in grants of the work that runs now without a slot.
unscheduled: set[asyncio.Event] = set()


@contextlib.contextmanager
def without_a_slot() -> Iterator[asyncio.Event]:
    """A stand-in grant for work the scheduler does not see, so that a stop can end it."""
    grant = asyncio.Event()
    unscheduled.add(grant)
    try:
        yield grant
    finally:
        unscheduled.discard(grant)


def stop_work(grant: asyncio.Event, reason: str) -> None:
    """End the work behind *grant*, if it said how."""
    stop = getattr(grant, "stop_work", None)
    if stop is not None:
        stop(reason)


async def wait_for_end(grant: asyncio.Event, done: Any, quiet_seconds: float) -> bool:
    """Wait until the work is over. False when it gave no sign for *quiet_seconds*.

    Counted from the last sign and not from the start: a long answer is no fault.
    """
    begun = time.monotonic()
    while True:
        last_sign = max(begun, getattr(grant, "progress_at", begun))
        left = last_sign + quiet_seconds - time.monotonic()
        if left <= 0:
            return False
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(done.wait(), timeout=left)
            return True


async def _hangs_up(request: Request | None, body_read: asyncio.Event | None = None) -> bool:
    """Return True once the client has hung up, False if this request can't tell."""
    if request is None:
        return False
    if body_read is not None:
        await body_read.wait()
    try:
        message = await request.receive()
    except Exception:  # noqa: BLE001 - a request without a connection behind it
        return False
    return message["type"] == "http.disconnect"


async def wait_for_grant(
    grant: asyncio.Event, timeout: float, ollama_gone_fn: Callable[[], bool] | None = None,
    request: Request | None = None,
) -> bool:
    """Wait for the scheduler's word on *grant*, but only as long as it can be of use.

    True once *grant* is set. That may be a refusal, and then the event is marked: swept,
    or rejected, which a stop of the broker does as well. False when Ollama has gone, for
    then no word comes. Raises ``ClientDisconnect`` when the client of *request* left, and
    ``TimeoutError`` after *timeout* seconds.
    """
    until = time.monotonic() + timeout
    word = asyncio.ensure_future(grant.wait())
    hang_up = asyncio.ensure_future(_hangs_up(request))
    awaited: set[asyncio.Future[Any]] = {word, hang_up}
    try:
        while True:
            left = max(0.0, until - time.monotonic())
            await asyncio.wait(
                awaited, timeout=min(left, _LOOK_FOR_OLLAMA_SECONDS),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if grant.is_set():
                return True
            if hang_up.done():
                if hang_up.result():
                    raise ClientDisconnect
                awaited.discard(hang_up)
            if ollama_gone_fn is not None and ollama_gone_fn():
                return False
            if time.monotonic() >= until:
                raise TimeoutError
    finally:
        for task in (word, hang_up):
            task.cancel()
        await asyncio.gather(word, hang_up, return_exceptions=True)


async def unless_client_leaves(
    request: Request | None, work: Awaitable[T], grant: asyncio.Event | None = None,
    *, body_read: asyncio.Event | None = None,
    discard: Callable[[], Awaitable[Any]] | None = None,
) -> T:
    """The result of *work*, which ends early when nobody waits for it any more.

    The body must have been read: from then on the next message is the hang-up. If *work*
    itself passes the body on as it arrives, *body_read* is set at its end; until then
    *work* hears of a client that leaves, and a second reader would take pieces of the
    body. For work that goes on without its client, *request* is ``None``.
    Raises ``ClientDisconnect`` when the client left and :class:`WorkStoppedError`
    when the broker stopped the work through *grant*. *discard* closes what the work
    opened, should this wait be cancelled just as it finishes.
    """
    job = asyncio.ensure_future(work)
    hang_up = asyncio.ensure_future(_hangs_up(request, body_read))
    stopped: list[str] = []

    def stop(reason: str) -> None:
        stopped.append(reason)
        job.cancel()

    let_broker_stop(grant, stop)
    try:
        await asyncio.wait({job, hang_up}, return_when=asyncio.FIRST_COMPLETED)
        if not job.done() and not hang_up.result():
            await asyncio.wait({job})
        if not job.done():
            raise ClientDisconnect
        if stopped and job.cancelled():
            raise WorkStoppedError(stopped[0])
        return job.result()
    except asyncio.CancelledError:
        finished = job.done() and not job.cancelled() and job.exception() is None
        if finished and discard is not None:
            await discard()
        raise
    finally:
        # Wait for the end of both: the slot goes back right after this.
        for task in (job, hang_up):
            task.cancel()
        await asyncio.gather(job, hang_up, return_exceptions=True)
