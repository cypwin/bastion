"""When the broker may say that a model is not installed, and when it must not.

A mistyped name used to go into the queue. The scheduler booked a guessed size for
it, unloaded the model another program was using, and only then did Ollama answer 404.
``tests/test_requests_on_the_wire.py`` shows the whole way of such a request; here is
what the tracker makes of Ollama's possible answers. In doubt the request goes on to
the queue, as it always did.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from bastion.models import BrokerConfig
from bastion.vram import VRAMTracker

GONE = "model 'typo:7b' not found"


class _Ollama:
    """Lists ``here:7b`` and answers ``/api/show`` with whatever the test sets."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.tags: Callable[[], httpx.Response] = lambda: httpx.Response(
            200, json={"models": [{"name": "here:7b", "size": 5 * 1024**3}]},
        )
        self.show: Callable[[], httpx.Response] = lambda: httpx.Response(
            404, json={"error": GONE},
        )

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request.url.path)
        await asyncio.sleep(0)
        return self.tags() if request.url.path == "/api/tags" else self.show()


@pytest.fixture
def ollama() -> _Ollama:
    return _Ollama()


@pytest.fixture
def tracker(ollama: _Ollama) -> VRAMTracker:
    tracker = VRAMTracker(BrokerConfig())
    tracker._http = httpx.AsyncClient(transport=httpx.MockTransport(ollama))
    return tracker


def _down() -> httpx.Response:
    raise httpx.ConnectError("refused")


@pytest.mark.asyncio
async def test_the_words_are_ollamas(tracker: VRAMTracker, ollama: _Ollama) -> None:
    no = await tracker.why_not_installed("typo:7b")
    assert no is not None
    assert (no.status, str(no)) == (404, GONE)
    assert ollama.asked == ["/api/tags", "/api/show"]


@pytest.mark.asyncio
async def test_a_name_ollama_can_not_read_is_a_no_too(
    tracker: VRAMTracker, ollama: _Ollama,
) -> None:
    ollama.show = lambda: httpx.Response(400, json={"error": "invalid model name"})
    no = await tracker.why_not_installed("llama3 8b")
    assert no is not None
    assert (no.status, str(no)) == (400, "invalid model name")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["here:", "library/here:", "here: "])
async def test_an_empty_tag_does_not_stand_for_latest(
    tracker: VRAMTracker, ollama: _Ollama, name: str,
) -> None:
    """A program that writes ``f"{name}:{tag}"`` sends one. Ollama refuses it."""
    ollama.tags = lambda: httpx.Response(
        200, json={"models": [{"name": "here:latest", "size": 1024**3}]},
    )
    ollama.show = lambda: httpx.Response(400, json={"error": "invalid model name"})
    assert await tracker.why_not_installed("here") is None
    no = await tracker.why_not_installed(name)
    assert no is not None
    assert (no.status, str(no)) == (400, "invalid model name")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["here:7b", "Here:7B", "library/here:7b"])
async def test_an_installed_model_costs_one_look_at_the_list(
    tracker: VRAMTracker, ollama: _Ollama, name: str,
) -> None:
    for _ in range(5):
        assert await tracker.why_not_installed(name) is None
    assert ollama.asked == ["/api/tags"]


@pytest.mark.asyncio
async def test_requests_that_come_in_together_read_the_list_once(
    tracker: VRAMTracker, ollama: _Ollama,
) -> None:
    await asyncio.gather(*(tracker.why_not_installed("here:7b") for _ in range(20)))
    assert ollama.asked == ["/api/tags"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tags",
    [
        _down,
        lambda: httpx.Response(500, json={"error": "no"}),
        lambda: httpx.Response(404, text="404 page not found"),
        lambda: httpx.Response(200, text="not json"),
    ],
    ids=["down", "500", "no such route", "not json"],
)
async def test_without_a_list_nobody_is_refused(
    tracker: VRAMTracker, ollama: _Ollama, tags: Any,
) -> None:
    ollama.tags = tags
    assert await tracker.why_not_installed("typo:7b") is None
    assert ollama.asked == ["/api/tags"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "show",
    [
        _down,
        lambda: httpx.Response(200, json={"parameters": ""}),
        lambda: httpx.Response(500, json={"error": "busy"}),
        lambda: httpx.Response(404, text="404 page not found"),
        lambda: httpx.Response(404, json={"detail": "Not Found"}),
        lambda: httpx.Response(404, json=[]),
        lambda: httpx.Response(400, json={"error": "unknown field 'model'"}),
        lambda: httpx.Response(400, json=[]),
    ],
    ids=[
        "down", "pulled since", "500", "no such route", "another server", "a list",
        "another 400", "a 400 with a list",
    ],
)
async def test_a_name_missing_from_the_list_needs_ollamas_no(
    tracker: VRAMTracker, ollama: _Ollama, show: Any,
) -> None:
    ollama.show = show
    assert await tracker.why_not_installed("typo:7b") is None


@pytest.mark.asyncio
async def test_a_model_newer_than_the_list_is_booked_at_its_real_size(
    tracker: VRAMTracker, ollama: _Ollama,
) -> None:
    await tracker.why_not_installed("here:7b")
    ollama.tags = lambda: httpx.Response(
        200, json={"models": [{"name": "fresh:1b", "size": 1024**3}]},
    )
    ollama.show = lambda: httpx.Response(200, json={"parameters": ""})
    assert await tracker.why_not_installed("fresh:1b") is None
    assert tracker.estimate_vram_gb("fresh:1b") == pytest.approx(1.25)
