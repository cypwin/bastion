"""The dashboard asks for the management token on the keys that need it, and only there.

[s] restart and [d] drain/resume call routes behind the management token. These
tests press the real keys in a mounted dashboard whose HTTP client talks to a
real ``create_app()`` over an ASGI transport, so a header lost anywhere between
the key and the route fails here.
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from textual.widgets import Input

import bastion.server as server
from bastion.dashboard.app import BastionDashboard
from bastion.dashboard.client import error_text
from bastion.dashboard.modals import ConfirmActionModal, TokenPromptModal
from bastion.management_gate import ENV_VAR, HEADER
from bastion.models import AuthConfig, BrokerConfig

TOKEN = "bst_right-token-for-tests"
SHA = hashlib.sha256(TOKEN.encode()).hexdigest()
CONTROL_PATHS = [
    "/broker/control/restart", "/broker/drain", "/broker/resume", "/broker/swap-brake",
]
GATE_ON = {"state": "on", "control_paths": CONTROL_PATHS}


@pytest.fixture
def acted(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    monkeypatch.delenv(ENV_VAR, raising=False)
    calls: list[str] = []
    scheduler = MagicMock()
    scheduler.drain = AsyncMock(side_effect=lambda *a, **k: calls.append("drain"))
    scheduler.resume = AsyncMock(side_effect=lambda *a, **k: calls.append("resume"))
    monkeypatch.setattr(server, "_scheduler", scheduler)
    monkeypatch.setattr(server, "_process_monitor", None)
    monkeypatch.setattr(server, "_proxy", None)
    monkeypatch.setattr(server, "_queue", None)
    server.set_restart_handler(lambda: calls.append("restart"))
    yield calls
    server.set_restart_handler(None)


@asynccontextmanager
async def _dashboard(
    data: dict[str, Any], sha: str | None = SHA,
) -> AsyncIterator[tuple[BastionDashboard, Any, list[tuple[str, str]], list[httpx.Request]]]:
    broker = server.create_app(BrokerConfig(auth=AuthConfig(management_token_sha256=sha)))
    sent: list[httpx.Request] = []

    async def record(request: httpx.Request) -> None:
        sent.append(request)

    app = BastionDashboard(url="http://127.0.0.1:11434", interval=3600.0, auto_fan=False)
    await app._client._client.aclose()
    app._client._client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=broker), event_hooks={"request": [record]},
    )
    app.refresh_data = AsyncMock(return_value=None)  # type: ignore[method-assign]
    notes: list[tuple[str, str]] = []
    app.notify = (  # type: ignore[assignment,method-assign]
        lambda message, *, severity="information", **kw: notes.append((severity, message))
    )
    async with app.run_test() as pilot:
        app._last_data = data
        yield app, pilot, notes, sent


async def _settle(app: BastionDashboard, pilot: Any) -> None:
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "state", "effect"),
    [("d", "running", "drain"), ("d", "draining", "resume"), ("s", "running", "restart")],
)
async def test_key_asks_for_the_token_and_the_broker_acts(
    key: str, state: str, effect: str, acted: list[str],
) -> None:
    async with _dashboard({"state": state, "management_gate": GATE_ON}) as (app, pilot, notes, _):
        await pilot.press(key)
        await pilot.pause()
        assert isinstance(app.screen, TokenPromptModal)
        assert app.screen.query_one(Input).password, "the token must not show on screen"
        await pilot.press(*TOKEN)
        await pilot.press("enter")
        await _settle(app, pilot)
    assert acted == [effect]
    assert not [n for n in notes if n[0] != "information"], notes


@pytest.mark.asyncio
async def test_wrong_token_shows_the_brokers_own_words(acted: list[str]) -> None:
    async with _dashboard({"state": "running", "management_gate": GATE_ON}) as (
        app, pilot, notes, _,
    ):
        await pilot.press("d")
        await pilot.pause()
        await pilot.press(*"wrong", "enter")
        await _settle(app, pilot)
    assert acted == []
    assert any("wrong management token" in message for _sev, message in notes), notes


@pytest.mark.asyncio
@pytest.mark.parametrize("keys", [["escape"], ["enter"]])
async def test_no_token_sends_nothing(keys: list[str], acted: list[str]) -> None:
    async with _dashboard({"state": "running", "management_gate": GATE_ON}) as (
        app, pilot, _notes, sent,
    ):
        await pilot.press("s")
        await pilot.pause()
        await pilot.press(*keys)
        await _settle(app, pilot)
    assert acted == []
    assert sent == []


@pytest.mark.asyncio
async def test_the_token_is_not_kept_after_use(acted: list[str]) -> None:
    async with _dashboard({"state": "running", "management_gate": GATE_ON}) as (
        app, pilot, _notes, _sent,
    ):
        await pilot.press("d")
        await pilot.pause()
        await pilot.press(*TOKEN, "enter")
        await _settle(app, pilot)
        await pilot.press("d")
        await pilot.pause()
        assert isinstance(app.screen, TokenPromptModal)
        assert app.screen.query_one(Input).value == ""
        assert TOKEN not in str(vars(app))
        assert TOKEN not in str(app._client._client.headers)


# ── Controls: every other case keeps the plain confirm dialog ───────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "gate",
    [
        None,  # a broker with no gate block
        {"state": "off", "control_paths": CONTROL_PATHS},
        {"state": "on"},  # an older broker: its controls take no token
        {"state": "misconfigured", "control_paths": CONTROL_PATHS},  # no token would help
    ],
)
async def test_plain_confirm_when_a_token_would_not_help(
    gate: dict[str, Any] | None, acted: list[str],
) -> None:
    async with _dashboard({"state": "running", "management_gate": gate}, sha=None) as (
        app, pilot, _notes, _sent,
    ):
        await pilot.press("d")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmActionModal)


@pytest.mark.asyncio
async def test_a_gate_the_dashboard_did_not_know_about_is_explained(acted: list[str]) -> None:
    """With no status yet, [s] still works out what the broker wants from its refusal."""
    async with _dashboard({}) as (app, pilot, notes, _):
        await pilot.press("s")
        await pilot.pause()
        await pilot.click("#confirm-yes")
        await _settle(app, pilot)
    assert acted == []
    assert any("needs the management token" in message for _sev, message in notes), notes


def test_error_text_prefers_the_brokers_message() -> None:
    request = httpx.Request("POST", "http://x/broker/drain")

    def status_error(response: httpx.Response) -> httpx.HTTPStatusError:
        return httpx.HTTPStatusError("generic text", request=request, response=response)

    assert error_text(status_error(httpx.Response(403, json={"detail": "no"}))) == "no (HTTP 403)"
    assert error_text(status_error(httpx.Response(503, json={"error": "off"}))) == "off (HTTP 503)"
    assert error_text(status_error(httpx.Response(500, text="<html>"))) == "HTTP 500"
    assert error_text(RuntimeError("oops")) == "oops"
    assert error_text(httpx.ConnectError("")) == "ConnectError"


@pytest.mark.asyncio
async def test_a_token_that_cannot_be_sent_is_not_shown(acted: list[str]) -> None:
    """httpx quotes the bad header value in its error, and that is the token."""
    async with _dashboard({"state": "running", "management_gate": GATE_ON}) as (
        app, pilot, notes, _sent,
    ):
        def refuse(request: httpx.Request) -> httpx.Response:
            value = request.headers.get(HEADER)
            raise httpx.LocalProtocolError(f"Illegal header value {value!r}")

        await app._client._client.aclose()
        app._client._client = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
        await app._do_drain("running", "bst_SECRET\x00tail")
        await _settle(app, pilot)
    assert acted == []
    said = " ".join(message for _severity, message in notes)
    assert "SECRET" not in said
    assert "character" in said
