"""A dialog starts where an Enter too many does nothing, and its way out is on screen.

``[g]``, Enter, Enter used to end the model server, and ``[s]``, Enter restarted the broker:
the dialogs that act started on the button that acts.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from textual.app import App
from textual.screen import ModalScreen
from textual.widgets import Button

from bastion.dashboard import modals
from bastion.dashboard.app import BastionDashboard
from bastion.dashboard.modals import (
    ConfirmActionModal,
    ConfirmGPUKillModal,
    FanControlModal,
    GPUProcessListModal,
    HelpModal,
    ModelSelectModal,
    TokenPromptModal,
    what_it_is,
)
from bastion.hostproc import machine_fingerprint

SIZES = [(80, 24), (120, 35), (200, 55)]


@asynccontextmanager
async def _dashboard(**routes: Any) -> AsyncIterator[tuple[BastionDashboard, Any]]:
    """The real app over a broker that gives these answers."""

    def answer(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        status = {"state": "running", "gpu": {}} if name == "status" else {}
        return httpx.Response(200, json=routes.get(name, status))

    app = BastionDashboard(url="http://t", interval=3600.0, auto_fan=False)
    await app._client._client.aclose()
    app._client._client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    async with app.run_test(size=(80, 24)) as pilot:
        await app.refresh_data()
        await pilot.pause()
        yield app, pilot


def _screen(app: App[Any]) -> str:
    return app.export_screenshot().replace("&#160;", " ")


_ROWS = [
    {"pid": str(100 + n), "name": "x", "vram_mb": "1", "role": None, "start_ticks": None}
    for n in range(9)
]


def _dialogs() -> list[ModalScreen[Any]]:
    return [
        ConfirmActionModal("Restart Broker", "?"), TokenPromptModal("Drain Mode", "?"),
        ModelSelectModal("Load", [f"m{n}" for n in range(14)]), HelpModal(), FanControlModal(),
        GPUProcessListModal(_ROWS), ConfirmGPUKillModal("1", "x", "1"),
    ]


def test_every_dialog_is_in_the_list() -> None:
    known = {type(one).__name__ for one in _dialogs()}
    assert known == {
        name for name, one in vars(modals).items()
        if isinstance(one, type) and issubclass(one, ModalScreen) and one is not ModalScreen
    }


@pytest.mark.parametrize("which", range(7), ids=[type(one).__name__ for one in _dialogs()])
async def test_an_enter_too_many_does_nothing(which: int) -> None:
    dialog = _dialogs()[which]
    answers: list[Any] = []
    app: App[None] = App()
    with patch.object(modals, "fan_control_available", return_value=True):
        async with app.run_test(size=(80, 24)) as pilot:
            app.push_screen(dialog, callback=answers.append)
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
    # Help has nothing to confirm: it closes.
    assert answers == [True] if isinstance(dialog, HelpModal) else not any(answers) and answers


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("which", range(7), ids=[type(one).__name__ for one in _dialogs()])
async def test_the_way_out_of_a_dialog_is_on_screen(which: int, size: tuple[int, int]) -> None:
    """With a long list the button had been pushed out of a small window."""
    app: App[None] = App()
    async with app.run_test(size=size) as pilot:
        app.push_screen(_dialogs()[which])
        await pilot.pause()
        way_out = list(app.screen.query(Button))[-1].region
        assert way_out.height == 3 and way_out.bottom <= size[1] and way_out.right <= size[0]


async def test_the_help_starts_at_its_first_line_and_scrolls() -> None:
    app: App[None] = App()
    async with app.run_test(size=(80, 24)) as pilot:
        app.push_screen(HelpModal())
        await pilot.pause()
        assert "Show this help" in _screen(app)
        await pilot.press(*["down"] * 9)
        await pilot.pause()
        assert "Restart the broker" in _screen(app)


@pytest.mark.parametrize(("name", "role", "mark"), [
    ("ollama", "ollama", "model server"),
    ("ollama", "runner", "model server"),
    ("", "runner", "model server"),  # its name can't be seen from here, its role can
    ("ollama", None, "model server"),  # the broker can't say whose processes these are
    ("python3", "bastion", "this broker"),
    ("gnome-shell", None, "your desktop"),
    ("Xwayland", None, "your desktop"),
    ("mutter-x11-fram", None, "your desktop"),
    ("kwin_wayland", None, "your desktop"),
    ("firefox", None, ""),
])
def test_a_program_that_others_need_is_marked(name: str, role: str | None, mark: str) -> None:
    got, cost = what_it_is(name, role)
    assert got == mark and bool(cost) == bool(mark)


async def test_the_kill_list_and_its_question_say_what_would_end() -> None:
    listed = {
        "machine": machine_fingerprint(),
        "gpu_processes": [
            {"pid": 4121, "name": "ollama", "vram_mb": 19968, "start_ticks": 1,
             "is_inference_owned": True, "role": "runner"},
            {"pid": 2210, "name": "gnome-shell", "vram_mb": 1240, "start_ticks": 1},
            {"pid": 5533, "name": "firefox", "vram_mb": 890, "start_ticks": 1},
        ],
    }
    names = {4121: "ollama", 2210: "gnome-shell", 5533: "firefox"}
    with (
        patch("bastion.dashboard.app.kernel_name", side_effect=names.get),
        patch("os.kill") as kill,
    ):
        async with _dashboard(processes=listed) as (app, pilot):
            await pilot.press("g")
            await pilot.pause()
            labels = {str(b.id): str(b.label) for b in app.screen.query(Button)}
            assert "model server" in labels["gpuproc-4121"]
            assert "your desktop" in labels["gpuproc-2210"]
            assert labels["gpuproc-5533"].rstrip().endswith("890 MB")
            app.screen.query_one("#gpuproc-4121", Button).press()
            await pilot.pause()
            assert "Every answer it is writing" in _screen(app)
            assert app.focused is not None and app.focused.id == "kill-cancel"
            await pilot.press("enter")
        kill.assert_not_called()


async def test_g_enter_enter_leaves_the_model_server_alone() -> None:
    listed = {"machine": machine_fingerprint(), "gpu_processes": [
        {"pid": 4121, "name": "ollama", "vram_mb": 19968, "is_inference_owned": True,
         "role": "runner"},
    ]}
    with patch("os.kill") as kill:
        async with _dashboard(processes=listed) as (app, pilot):
            await pilot.press("g", "enter", "enter")
            await pilot.pause()
            assert not isinstance(app.screen, ModalScreen)
        kill.assert_not_called()


async def test_s_and_d_with_one_enter_ask_the_broker_nothing() -> None:
    async with _dashboard() as (app, pilot):
        app._client.post_restart = AsyncMock()  # type: ignore[method-assign]
        app._client.post_drain = AsyncMock()  # type: ignore[method-assign]
        await pilot.press("s", "enter", "d", "enter")
        await pilot.pause()
        app._client.post_restart.assert_not_awaited()
        app._client.post_drain.assert_not_awaited()
