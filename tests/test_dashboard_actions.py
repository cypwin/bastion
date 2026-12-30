"""Tests for ``BastionDashboard`` action handlers.

Strategy A: mount the real Dashboard via Textual's Pilot, swap the
``BastionClient`` for an ``AsyncMock`` stub, pre-populate ``_last_data``, and
patch ``push_screen`` to invoke the modal callback synchronously with a
chosen value.  This exercises the action handler -> ``_do_*`` worker ->
client call path without driving the modal UI.

What is covered
---------------

* ``action_preload``: success / API error / empty-loaded fallback /
  no-broker-data / no-models toasts.
* ``action_unload``: success / status="failed" warning / API exception /
  no-broker-data / no-models toasts.
* ``action_drain``: drain toggle (running -> draining) and resume
  toggle (draining -> running), failure path, exception path,
  confirmation declined.
* ``action_service_restart``: POSTs /broker/control/restart via the client
  (ADR-006 slice 5 — no sudo/systemctl subprocess), unexpected-status warning,
  exception path, confirmation declined.
* ``action_help``: pushes a HelpModal.
* ``action_fan_control``: toggle-auto and empty-speed early returns.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Sequence
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bastion.dashboard.app import BastionDashboard
from bastion.dashboard.modals import (
    ConfirmActionModal,
    HelpModal,
    ModelSelectModal,
)
from bastion.hostproc import machine_fingerprint

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _stub_client() -> MagicMock:
    """Build a MagicMock with AsyncMock methods for every BastionClient call."""
    client = MagicMock()
    client.poll = AsyncMock(return_value={})
    client.get_recent = AsyncMock(return_value=[])
    client.get_queue = AsyncMock(return_value={})
    client.get_health = AsyncMock(return_value={})
    client.get_vram_ledger = AsyncMock(return_value={})
    client.get_watchdog = AsyncMock(return_value={})
    client.get_counters = AsyncMock(return_value={})
    client.get_thrashing = AsyncMock(return_value={})
    client.fetch_catalog = AsyncMock(return_value={"models": [], "installed_models": []})
    client.post_preload = AsyncMock(return_value={"status": "loaded"})
    client.post_unload = AsyncMock(return_value={"status": "unloaded"})
    client.post_drain = AsyncMock(return_value={"status": "draining"})
    client.post_resume = AsyncMock(return_value={"status": "running"})
    client.post_restart = AsyncMock(return_value={"status": "restarting"})
    client.close = AsyncMock(return_value=None)
    return client


class _CallbackRunner:
    """Replacement for ``App.push_screen`` that runs callbacks immediately.

    ``app.push_screen(screen, callback=cb)`` becomes ``cb(value)`` where
    ``value`` is supplied by the caller through ``next_value`` (single use)
    or ``values`` (FIFO queue for actions that push nested modals such as
    ``action_gpu_kill``).
    """

    def __init__(self) -> None:
        self.next_value: Any = None
        self.values: list[Any] = []
        self.pushed: list[Any] = []

    def __call__(
        self, screen: Any, callback: Any = None, *args: Any, **kwargs: Any
    ) -> None:
        self.pushed.append(screen)
        if callback is not None:
            value = self.values.pop(0) if self.values else self.next_value
            callback(value)


@contextlib.asynccontextmanager
async def _mounted_dashboard(
    last_data: dict[str, Any] | None = None,
    client: MagicMock | None = None,
):
    """Yield (app, pilot, runner) with the dashboard fully mounted.

    The HTTP client is stubbed, the initial refresh tick is suppressed so
    pre-populated ``_last_data`` survives, and ``push_screen`` is wrapped
    so callbacks run synchronously.
    """

    app = BastionDashboard(url="http://test", interval=3600.0)
    app._client = client or _stub_client()
    # Suppress the periodic tick so it doesn't overwrite our _last_data.
    app.refresh_data = AsyncMock(return_value=None)  # type: ignore[method-assign]

    runner = _CallbackRunner()

    # Capture notifications for assertions.
    notifications: list[dict[str, Any]] = []

    def _notify(message: str, *, severity: str = "information", **kwargs: Any) -> None:
        notifications.append({"message": message, "severity": severity})

    app.notify = _notify  # type: ignore[assignment]

    workers: list[Any] = []

    def _run_worker(coro: Any, **kwargs: Any) -> Any:
        # Drive the worker coroutine on the current event loop and store the task
        # so the test can await its completion deterministically.
        task = asyncio.ensure_future(coro)
        workers.append(task)
        return task

    app.run_worker = _run_worker  # type: ignore[assignment]

    async with app.run_test() as pilot:
        app._last_data = last_data
        app._fan_was_released = True  # the card surely runs its own fan
        # Patch push_screen now (it's set up on the App instance after mount).
        app.push_screen = runner  # type: ignore[assignment]
        app._notifications = notifications  # type: ignore[attr-defined]
        app._workers_list = workers  # type: ignore[attr-defined]
        try:
            yield app, pilot, runner
        finally:
            # Make sure any pending workers complete before unmount.
            if workers:
                await asyncio.gather(*workers, return_exceptions=True)


async def _drain_workers(app: Any) -> None:
    workers = getattr(app, "_workers_list", [])
    if workers:
        await asyncio.gather(*workers, return_exceptions=True)
        workers.clear()


# ---------------------------------------------------------------------------
# action_preload
# ---------------------------------------------------------------------------


async def test_action_preload_no_broker_data_notifies() -> None:
    async with _mounted_dashboard(last_data=None) as (app, _pilot, runner):
        app.action_preload()
        assert runner.pushed == []
        msgs = [n["message"] for n in app._notifications]
        assert any("No broker data" in m for m in msgs)


def _catalog(
    installed: list[str] | None, loaded: Sequence[str] = (), registered: Sequence[str] = (),
) -> dict[str, Any]:
    return {
        "models": [{"name": n, "currently_loaded": n in loaded} for n in registered],
        "loaded_models": list(loaded),
        "installed_models": installed,
    }


@pytest.mark.parametrize(
    ("catalog", "words"),
    [
        (_catalog([]), "no models installed"),
        (_catalog(["a:1"], loaded=["a:1"]), "already loaded"),
        (_catalog(None), "could not be listed"),
    ],
)
async def test_action_preload_no_candidates_says_why(catalog: dict, words: str) -> None:
    client = _stub_client()
    client.fetch_catalog = AsyncMock(return_value=catalog)
    async with _mounted_dashboard(last_data={"state": "running"}, client=client) as (
        app, _pilot, runner,
    ):
        app.action_preload()
        await _drain_workers(app)
        assert runner.pushed == []
        assert any(words in n["message"] for n in app._notifications), app._notifications


async def test_action_preload_offers_installed_models_that_are_not_loaded() -> None:
    client = _stub_client()
    client.fetch_catalog = AsyncMock(return_value=_catalog(
        ["qwen3:14b", "llama3.1:8b", "new:1b"], loaded=["llama3.1:8b"], registered=["gone:7b"],
    ))
    async with _mounted_dashboard(last_data={"state": "running"}, client=client) as (
        app, _pilot, runner,
    ):
        runner.next_value = "qwen3:14b"
        app.action_preload()
        await _drain_workers(app)
        await _drain_workers(app)
        assert isinstance(runner.pushed[0], ModelSelectModal)
        assert runner.pushed[0].model_list == ["new:1b", "qwen3:14b"]
        client.post_preload.assert_awaited_once_with("qwen3:14b")


async def test_action_preload_falls_back_to_the_registry_when_ollama_cannot_be_asked() -> None:
    client = _stub_client()
    client.fetch_catalog = AsyncMock(return_value=_catalog(
        None, loaded=["b:1"], registered=["a:1", "b:1"],
    ))
    async with _mounted_dashboard(last_data={"state": "running"}, client=client) as (
        app, _pilot, runner,
    ):
        app.action_preload()
        await _drain_workers(app)
        assert runner.pushed[0].model_list == ["a:1"]


async def test_action_preload_cancelled_no_client_call() -> None:
    client = _stub_client()
    client.fetch_catalog = AsyncMock(return_value=_catalog(["qwen3:14b"]))
    async with _mounted_dashboard(last_data={"state": "running"}, client=client) as (
        app, _pilot, runner,
    ):
        runner.next_value = ""  # cancel
        app.action_preload()
        await _drain_workers(app)
        client.post_preload.assert_not_called()


async def test_action_preload_names_the_cause_when_the_broker_does_not_answer() -> None:
    client = _stub_client()
    client.fetch_catalog = AsyncMock(side_effect=RuntimeError("connection refused"))
    async with _mounted_dashboard(last_data={"state": "running"}, client=client) as (
        app, _pilot, runner,
    ):
        app.action_preload()
        await _drain_workers(app)
        assert runner.pushed == []
        assert any("connection refused" in n["message"] for n in app._notifications)


async def test_do_preload_error_response_warning() -> None:
    client = _stub_client()
    client.post_preload = AsyncMock(return_value={"detail": "vram full"})
    async with _mounted_dashboard(client=client) as (app, _pilot, _runner):
        await app._do_preload("qwen3:14b")
        msgs = app._notifications
        assert any("Preload failed" in n["message"] for n in msgs)
        assert any(n["severity"] == "warning" for n in msgs)


async def test_do_preload_exception_error_severity() -> None:
    client = _stub_client()
    client.post_preload = AsyncMock(side_effect=RuntimeError("offline"))
    async with _mounted_dashboard(client=client) as (app, _pilot, _runner):
        await app._do_preload("qwen3:14b")
        msgs = app._notifications
        assert any("Preload failed" in n["message"] for n in msgs)
        assert any(n["severity"] == "error" for n in msgs)


# ---------------------------------------------------------------------------
# action_unload
# ---------------------------------------------------------------------------


async def test_action_unload_no_broker_data_notifies() -> None:
    async with _mounted_dashboard(last_data=None) as (app, _pilot, runner):
        app.action_unload()
        assert runner.pushed == []
        assert any("No broker data" in n["message"] for n in app._notifications)


async def test_action_unload_no_loaded_models_notifies() -> None:
    async with _mounted_dashboard(
        last_data={"loaded_models": []}
    ) as (app, _pilot, runner):
        app.action_unload()
        assert runner.pushed == []
        assert any(
            "No models loaded" in n["message"] for n in app._notifications
        )


async def test_action_unload_success_calls_client() -> None:
    client = _stub_client()
    client.post_unload = AsyncMock(return_value={"status": "unloaded"})
    async with _mounted_dashboard(
        last_data={"loaded_models": [{"name": "qwen3:14b"}]},
        client=client,
    ) as (app, _pilot, runner):
        runner.next_value = "qwen3:14b"
        app.action_unload()
        await _drain_workers(app)
        client.post_unload.assert_awaited_once_with("qwen3:14b")
        assert any("Unload" in n["message"] for n in app._notifications)


async def test_do_unload_failed_status_warning() -> None:
    """status='failed' must surface as a warning toast."""
    client = _stub_client()
    client.post_unload = AsyncMock(return_value={"status": "failed", "detail": "busy"})
    async with _mounted_dashboard(client=client) as (app, _pilot, _runner):
        await app._do_unload("qwen3:14b")
        msgs = app._notifications
        assert any("Unload failed" in n["message"] for n in msgs)
        assert any(n["severity"] == "warning" for n in msgs)


async def test_do_unload_exception_error_severity() -> None:
    client = _stub_client()
    client.post_unload = AsyncMock(side_effect=RuntimeError("boom"))
    async with _mounted_dashboard(client=client) as (app, _pilot, _runner):
        await app._do_unload("qwen3:14b")
        msgs = app._notifications
        assert any("Unload failed" in n["message"] for n in msgs)
        assert any(n["severity"] == "error" for n in msgs)


# ---------------------------------------------------------------------------
# action_drain
# ---------------------------------------------------------------------------


async def test_action_drain_running_calls_post_drain() -> None:
    client = _stub_client()
    client.post_drain = AsyncMock(return_value={"status": "draining"})
    async with _mounted_dashboard(
        last_data={"state": "running"},
        client=client,
    ) as (app, _pilot, runner):
        runner.next_value = True  # user confirms
        app.action_drain()
        await _drain_workers(app)
        client.post_drain.assert_awaited_once()
        client.post_resume.assert_not_called()
        assert isinstance(runner.pushed[0], ConfirmActionModal)


async def test_action_drain_draining_calls_post_resume() -> None:
    client = _stub_client()
    client.post_resume = AsyncMock(return_value={"status": "running"})
    async with _mounted_dashboard(
        last_data={"state": "draining"},
        client=client,
    ) as (app, _pilot, runner):
        runner.next_value = True
        app.action_drain()
        await _drain_workers(app)
        client.post_resume.assert_awaited_once()
        client.post_drain.assert_not_called()


async def test_action_drain_declined_no_client_call() -> None:
    client = _stub_client()
    async with _mounted_dashboard(
        last_data={"state": "running"},
        client=client,
    ) as (app, _pilot, runner):
        runner.next_value = False
        app.action_drain()
        await _drain_workers(app)
        client.post_drain.assert_not_called()


async def test_do_drain_unknown_status_warning() -> None:
    client = _stub_client()
    client.post_drain = AsyncMock(return_value={"detail": "weird"})
    async with _mounted_dashboard(client=client) as (app, _pilot, _runner):
        await app._do_drain(current_state="running")
        msgs = app._notifications
        assert any("Drain toggle failed" in n["message"] for n in msgs)
        assert any(n["severity"] == "warning" for n in msgs)


async def test_do_drain_resume_surfaces_override_warning() -> None:
    """Resuming through a live watchdog fault says so, at warning severity."""
    client = _stub_client()
    client.post_resume = AsyncMock(return_value={
        "status": "running",
        "warning": "resumed during a watchdog fault: GPU lockup",
    })
    async with _mounted_dashboard(client=client) as (app, _pilot, _runner):
        await app._do_drain(current_state="draining")
        msgs = app._notifications
        assert any(
            "GPU lockup" in n["message"] and n["severity"] == "warning" for n in msgs
        )


async def test_do_drain_exception_error_severity() -> None:
    client = _stub_client()
    client.post_drain = AsyncMock(side_effect=RuntimeError("oops"))
    async with _mounted_dashboard(client=client) as (app, _pilot, _runner):
        await app._do_drain(current_state="running")
        msgs = app._notifications
        assert any("Drain toggle failed" in n["message"] for n in msgs)
        assert any(n["severity"] == "error" for n in msgs)


# ---------------------------------------------------------------------------
# action_help — trivial smoke test
# ---------------------------------------------------------------------------


async def test_action_help_pushes_help_modal() -> None:
    async with _mounted_dashboard() as (app, _pilot, runner):
        app.action_help()
        assert len(runner.pushed) == 1
        assert isinstance(runner.pushed[0], HelpModal)


# ---------------------------------------------------------------------------
# action_fan_control
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _fan_that_follows_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """One reading shows the card's choice. A real fan first has to settle."""
    monkeypatch.setattr("bastion.dashboard.app._FAN_SETTLES_S", 0.0)


def _card(heat: float = 40, fan: float = 20) -> dict[str, Any]:
    """The broker's answer: the card's temperature, and how fast its fan runs."""
    return {"gpu": {"temperature_c": heat, "fan_speed_pct": fan}}


def _see_the_cards_choice(app: BastionDashboard, heat: float = 40, fan: float = 20) -> None:
    """While the CPU is cool the card runs its own fan, and the curve sees what it chooses.

    The curve holds a speed only where it knows that the card would not choose more.
    """
    app._collector.read_cpu_temp = MagicMock(return_value=40.0)
    app._check_auto_fan(_card(heat, fan))


async def test_action_fan_control_empty_speed_noop() -> None:
    """Cancel from fan modal must not call set_fan_speed."""
    with patch("bastion.dashboard.app.set_fan_speed") as set_fan:
        async with _mounted_dashboard() as (app, _pilot, runner):
            runner.next_value = ""
            app.action_fan_control()
            set_fan.assert_not_called()


async def test_action_fan_control_toggle_auto_flips_flag() -> None:
    """toggle-auto must flip _auto_fan_enabled and not call set_fan_speed."""
    with patch("bastion.dashboard.app.set_fan_speed") as set_fan:
        async with _mounted_dashboard() as (app, _pilot, runner):
            # Pin the starting state rather than inheriting the constructor
            # default — this covers the toggle, not what it starts at. The
            # default is pinned in test_dashboard_auto_fan_default.py.
            app._auto_fan_enabled = False
            runner.next_value = "toggle-auto"
            app.action_fan_control()
            assert app._auto_fan_enabled is True
            # Toggle back -- should also reset state to idle.
            app._auto_fan_state = "cooling"
            runner.next_value = "toggle-auto"
            app.action_fan_control()
            assert app._auto_fan_enabled is False
            assert app._auto_fan_state == "idle"
            set_fan.assert_not_called()


async def test_action_fan_control_speed_calls_helper() -> None:
    with patch(
        "bastion.dashboard.app.set_fan_speed", return_value=(True, "ok")
    ) as set_fan:
        async with _mounted_dashboard() as (app, _pilot, runner):
            runner.next_value = "70"
            app.action_fan_control()
            set_fan.assert_called_once_with("70")


async def test_action_fan_control_failure_notifies_error() -> None:
    with patch(
        "bastion.dashboard.app.set_fan_speed", return_value=(False, "no sudo")
    ):
        async with _mounted_dashboard() as (app, _pilot, runner):
            runner.next_value = "100"
            app.action_fan_control()
            msgs = app._notifications
            assert any("Fan control failed" in n["message"] for n in msgs)
            assert any(n["severity"] == "error" for n in msgs)


async def test_manual_fan_pick_holds_against_the_curve() -> None:
    """A hand-picked speed must survive the curve's next band change.

    The curve used to overwrite it as soon as the CPU crossed a band — a
    spike from 62C to 71C dropped a hand-picked 90% to the curve's 50%.
    """
    with patch(
        "bastion.dashboard.app.set_fan_speed", return_value=(True, "ok")
    ) as set_fan, patch(
        "bastion.dashboard.app.fan_control_available", return_value=True
    ):
        async with _mounted_dashboard() as (app, _pilot, runner):
            app._auto_fan_enabled = True
            _see_the_cards_choice(app)
            app._auto_fan_speed = "30"
            app._auto_fan_state = "cooling"
            runner.next_value = "90"
            app.action_fan_control()
            assert app._manual_fan_speed == "90"
            for temp in (71.0, 81.0, 50.0):
                app._collector.read_cpu_temp = MagicMock(return_value=temp)
                app._check_auto_fan(_card())
            set_fan.assert_called_once_with("90")


async def test_curve_raises_above_a_hand_pick_and_returns_to_it() -> None:
    """The pick is a floor: heat may raise the fan, cooling brings it back
    to the pick — never below it, and never back to BIOS auto."""
    with patch(
        "bastion.dashboard.app.set_fan_speed", return_value=(True, "ok")
    ) as set_fan, patch(
        "bastion.dashboard.app.fan_control_available", return_value=True
    ):
        async with _mounted_dashboard() as (app, _pilot, runner):
            app._auto_fan_enabled = True
            _see_the_cards_choice(app)
            runner.next_value = "30"
            app.action_fan_control()
            app._collector.read_cpu_temp = MagicMock(return_value=81.0)
            app._check_auto_fan(_card())
            app._collector.read_cpu_temp = MagicMock(return_value=40.0)
            app._check_auto_fan(_card())
            app._check_auto_fan(_card())
            assert [c.args[0] for c in set_fan.call_args_list] == ["30", "90", "30"]
            assert app._manual_fan_speed == "30"


async def test_hand_pick_still_honours_the_gpu_floor_with_a_cool_cpu() -> None:
    """While a pick holds, the GPU firmware curve is suspended, so a hot GPU
    must raise the fan even when the CPU is off the curve."""
    with patch(
        "bastion.dashboard.app.set_fan_speed", return_value=(True, "ok")
    ) as set_fan, patch(
        "bastion.dashboard.app.fan_control_available", return_value=True
    ):
        async with _mounted_dashboard() as (app, _pilot, runner):
            app._auto_fan_enabled = True
            runner.next_value = "30"
            app.action_fan_control()
            app._collector.read_cpu_temp = MagicMock(return_value=40.0)
            app._check_auto_fan({"gpu": {"temperature_c": 86.0}})
            assert set_fan.call_args_list[-1].args == ("100",)


async def test_auto_button_releases_the_hold_and_restarts_the_curve() -> None:
    """Auto clears the hand-picked hold; the curve starts again from idle."""
    with patch(
        "bastion.dashboard.app.set_fan_speed", return_value=(True, "ok")
    ) as set_fan, patch(
        "bastion.dashboard.app.fan_control_available", return_value=True
    ):
        async with _mounted_dashboard() as (app, _pilot, runner):
            app._auto_fan_enabled = True
            _see_the_cards_choice(app)
            app._manual_fan_speed = "90"
            app._auto_fan_speed = "50"
            app._auto_fan_state = "cooling"
            runner.next_value = "auto"
            app.action_fan_control()
            assert app._manual_fan_speed is None
            assert app._auto_fan_speed is None
            assert app._auto_fan_state == "idle"
            app._collector.read_cpu_temp = MagicMock(return_value=62.0)
            app._card_decides_until = 0.0  # the card has had its fan back for a while
            app._check_auto_fan(_card())
            assert set_fan.call_args_list[-1].args == ("30",)


async def test_failed_manual_pick_leaves_the_curve_running() -> None:
    """A pick that never reached the fan must not pause the curve."""
    with patch(
        "bastion.dashboard.app.set_fan_speed", return_value=(False, "no sudo")
    ):
        async with _mounted_dashboard() as (app, _pilot, runner):
            runner.next_value = "90"
            app.action_fan_control()
            assert app._manual_fan_speed is None


# ---------------------------------------------------------------------------
# action_service_restart -- POST /broker/control/restart (ADR-006 slice 5)
# ---------------------------------------------------------------------------


async def test_service_restart_declined_no_client_call() -> None:
    async with _mounted_dashboard() as (app, _pilot, runner):
        runner.next_value = False  # user cancels
        app.action_service_restart()
        await _drain_workers(app)
        app._client.post_restart.assert_not_called()


async def test_service_restart_posts_endpoint_no_subprocess() -> None:
    """The sudo systemctl shellout is gone: restart goes through the
    auth-gated control endpoint, and no subprocess is ever spawned."""
    with patch("asyncio.create_subprocess_exec") as cse:
        async with _mounted_dashboard() as (app, _pilot, runner):
            runner.next_value = True
            app.action_service_restart()
            await _drain_workers(app)
            app._client.post_restart.assert_awaited_once()
            cse.assert_not_called()
            assert any(
                "restart requested" in n["message"].lower()
                for n in app._notifications
            )
            assert isinstance(runner.pushed[0], ConfirmActionModal)


async def test_service_restart_unexpected_status_warns() -> None:
    client = _stub_client()
    client.post_restart = AsyncMock(
        return_value={"status": "weird", "detail": "unexpected"}
    )
    async with _mounted_dashboard(client=client) as (app, _pilot, runner):
        runner.next_value = True
        app.action_service_restart()
        await _drain_workers(app)
        msgs = app._notifications
        assert any(
            "Restart failed" in n["message"] and n["severity"] == "warning"
            for n in msgs
        )


async def test_service_restart_exception_notifies() -> None:
    client = _stub_client()
    client.post_restart = AsyncMock(
        side_effect=RuntimeError("503 Service Unavailable")
    )
    async with _mounted_dashboard(client=client) as (app, _pilot, runner):
        runner.next_value = True
        app.action_service_restart()
        await _drain_workers(app)
        msgs = app._notifications
        assert any("Restart failed" in n["message"] for n in msgs)
        assert any(n["severity"] == "error" for n in msgs)


# ---------------------------------------------------------------------------
# Simple action smoke tests -- layout / sparkline / history
# ---------------------------------------------------------------------------


async def test_action_layout_switches() -> None:
    async with _mounted_dashboard() as (app, _pilot, _runner):
        app.action_layout_compact()
        assert app._layout_mode == "compact"
        app.action_layout_standard()
        assert app._layout_mode == "standard"
        app.action_layout_full()
        assert app._layout_mode == "full"


async def test_action_toggle_secondary_requires_full_layout() -> None:
    async with _mounted_dashboard() as (app, _pilot, _runner):
        app._layout_mode = "standard"
        app.action_toggle_secondary()
        assert any(
            "Secondary panels require" in n["message"]
            for n in app._notifications
        )
        # In full mode it should actually toggle.
        app._layout_mode = "full"
        before = app._show_secondary
        app.action_toggle_secondary()
        assert app._show_secondary is not before


async def test_action_sparkline_and_history_actions() -> None:
    from bastion.dashboard import helpers as _helpers

    saved_spark = _helpers.SPARKLINE_WIDTH
    saved_hist = _helpers.HISTORY_LEN
    try:
        async with _mounted_dashboard() as (app, _pilot, _runner):
            app.action_sparkline_wider()
            app.action_sparkline_narrower()
            app.action_history_longer()
            app.action_history_shorter()
            # No exception is the assertion; notifications cover wider/narrower.
            assert len(app._notifications) >= 4
    finally:
        _helpers.SPARKLINE_WIDTH = saved_spark
        _helpers.HISTORY_LEN = saved_hist


async def test_action_refresh_resets_backoff_and_calls_refresh() -> None:
    async with _mounted_dashboard() as (app, _pilot, _runner):
        app._backoff_until = 999.0
        await app.action_refresh()
        assert app._backoff_until == 0.0
        # refresh_data was stubbed in _mounted_dashboard.
        app.refresh_data.assert_awaited()  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# action_gpu_kill -- exercises nested-modal flow + os.kill dispatch
# ---------------------------------------------------------------------------


async def test_action_gpu_kill_empty_pid_noop() -> None:
    """Cancel from process-list modal must not call os.kill."""
    with patch("os.kill") as os_kill:
        async with _mounted_dashboard() as (app, _pilot, runner):
            runner.next_value = ""  # cancel from process-list modal
            app.action_gpu_kill()
            os_kill.assert_not_called()


_STARTED = 4242


def _same_program() -> Any:
    """Every PID is still the program that the broker listed."""
    return patch("bastion.dashboard.app.start_ticks", return_value=_STARTED)


def _gpu_snapshot(rows: list[dict]) -> dict:
    """Build a ProcessSnapshot-shaped dict with the given gpu_processes rows.

    The kill flow now reads ``app._last_process_snapshot`` (spec 5.3), not a
    subprocess, so the action tests seed the cached snapshot directly. Its programs
    run on this machine and started at :data:`_STARTED`, as ``_same_program`` says too.
    """
    return {
        "top_processes": [],
        "gpu_processes": [{**row, "start_ticks": _STARTED} for row in rows],
        "machine": machine_fingerprint(),
        "own_pids": {},
        "watchlist_hits": [],
        "recent_churn_events": [],
        "collected_at": 1.0,
        "gpu_collected_at": 1.0,
    }


async def test_action_gpu_kill_pid_not_found_warns() -> None:
    """If the PID disappears between modals, surface a warning."""
    with patch("os.kill") as os_kill:
        async with _mounted_dashboard() as (app, _pilot, runner):
            app._last_process_snapshot = _gpu_snapshot([])
            runner.next_value = "12345"  # user selects a PID
            app.action_gpu_kill()
            os_kill.assert_not_called()
            msgs = app._notifications
            assert any("no longer exists" in n["message"] for n in msgs)


async def test_action_gpu_kill_sigterm_sent() -> None:
    rows = [{"pid": 12345, "name": "ollama", "vram_mb": 8192}]
    with _same_program(), patch("os.kill") as os_kill:
        async with _mounted_dashboard() as (app, _pilot, runner):
            app._last_process_snapshot = _gpu_snapshot(rows)
            runner.values = ["12345", "kill"]
            app.action_gpu_kill()
            import signal as _sig
            os_kill.assert_called_once_with(12345, _sig.SIGTERM)
            assert any("Sent SIGTERM" in n["message"] for n in app._notifications)


async def test_action_gpu_kill_sigkill_sent_on_force() -> None:
    rows = [{"pid": 67890, "name": "python", "vram_mb": 2048}]
    with _same_program(), patch("os.kill") as os_kill:
        async with _mounted_dashboard() as (app, _pilot, runner):
            app._last_process_snapshot = _gpu_snapshot(rows)
            runner.values = ["67890", "kill-9"]
            app.action_gpu_kill()
            import signal as _sig
            os_kill.assert_called_once_with(67890, _sig.SIGKILL)


async def test_action_gpu_kill_permission_error_notifies() -> None:
    rows = [{"pid": 12345, "name": "ollama", "vram_mb": 8192}]
    with _same_program(), patch("os.kill", side_effect=PermissionError("denied")):
        async with _mounted_dashboard() as (app, _pilot, runner):
            app._last_process_snapshot = _gpu_snapshot(rows)
            runner.values = ["12345", "kill"]
            app.action_gpu_kill()
            msgs = app._notifications
            assert any("Kill failed" in n["message"] for n in msgs)
            assert any(n["severity"] == "error" for n in msgs)


async def test_action_gpu_kill_inner_cancel_no_call() -> None:
    """User cancels the confirm modal -> os.kill must not be called."""
    rows = [{"pid": 12345, "name": "ollama", "vram_mb": 8192}]
    with patch("os.kill") as os_kill:
        async with _mounted_dashboard() as (app, _pilot, runner):
            app._last_process_snapshot = _gpu_snapshot(rows)
            runner.values = ["12345", ""]
            app.action_gpu_kill()
            os_kill.assert_not_called()


# ---------------------------------------------------------------------------
# _check_auto_fan
# ---------------------------------------------------------------------------


async def test_check_auto_fan_disabled_does_nothing() -> None:
    """Auto-fan disabled -> immediate return, no fan call."""
    with patch("bastion.dashboard.app.set_fan_speed") as set_fan, patch(
        "bastion.dashboard.app.fan_control_available", return_value=True
    ):
        async with _mounted_dashboard() as (app, _pilot, _runner):
            app._auto_fan_enabled = False
            app._check_auto_fan({})
            set_fan.assert_not_called()


async def test_check_auto_fan_no_temp_no_action() -> None:
    """Missing temperature reading -> no fan action."""
    with patch("bastion.dashboard.app.set_fan_speed") as set_fan, patch(
        "bastion.dashboard.app.fan_control_available", return_value=True
    ):
        async with _mounted_dashboard() as (app, _pilot, _runner):
            app._auto_fan_enabled = True
            app._collector.read_cpu_temp = MagicMock(return_value=None)
            app._check_auto_fan({})
            set_fan.assert_not_called()


@pytest.mark.parametrize(
    "temp,expected_speed",
    [
        (59.9, None),   # below the curve — stays on BIOS auto
        (60.0, "30"),
        (69.9, "30"),
        (70.0, "50"),
        (80.0, "90"),
        (85.0, "90"),   # boundary: 100% only OVER 85C (operator spec)
        (85.1, "100"),
    ],
)
async def test_check_auto_fan_escalation_curve(temp, expected_speed) -> None:
    """From idle, each curve band applies its speed (60/70/80/85+)."""
    with patch(
        "bastion.dashboard.app.set_fan_speed", return_value=(True, "ok")
    ) as set_fan, patch(
        "bastion.dashboard.app.fan_control_available", return_value=True
    ):
        async with _mounted_dashboard() as (app, _pilot, _runner):
            app._auto_fan_enabled = True
            app._collector.read_cpu_temp = MagicMock(return_value=temp)
            app._check_auto_fan(_card())
            if expected_speed is None:
                set_fan.assert_not_called()
                assert app._auto_fan_state == "idle"
            else:
                set_fan.assert_called_once_with(expected_speed)
                assert app._auto_fan_speed == expected_speed
                assert app._auto_fan_state == "cooling"


async def test_check_auto_fan_escalates_from_lower_band() -> None:
    """Already at 30%, temperature jumps into the 80C band -> 90%."""
    with patch(
        "bastion.dashboard.app.set_fan_speed", return_value=(True, "ok")
    ) as set_fan, patch(
        "bastion.dashboard.app.fan_control_available", return_value=True
    ):
        async with _mounted_dashboard() as (app, _pilot, _runner):
            app._auto_fan_enabled = True
            _see_the_cards_choice(app)
            app._auto_fan_speed = "30"
            app._auto_fan_state = "cooling"
            app._collector.read_cpu_temp = MagicMock(return_value=81.0)
            app._check_auto_fan(_card())
            set_fan.assert_called_once_with("90")
            assert app._auto_fan_speed == "90"


async def test_check_auto_fan_holds_band_within_hysteresis() -> None:
    """At 90% (80C band), 76C is within the 5C hysteresis -> no change."""
    with patch(
        "bastion.dashboard.app.set_fan_speed", return_value=(True, "ok")
    ) as set_fan, patch(
        "bastion.dashboard.app.fan_control_available", return_value=True
    ):
        async with _mounted_dashboard() as (app, _pilot, _runner):
            app._auto_fan_enabled = True
            _see_the_cards_choice(app)
            app._auto_fan_speed = "90"
            app._auto_fan_state = "cooling"
            app._collector.read_cpu_temp = MagicMock(return_value=76.0)
            app._check_auto_fan(_card())
            set_fan.assert_not_called()
            assert app._auto_fan_speed == "90"


async def test_check_auto_fan_steps_down_past_hysteresis() -> None:
    """At 90%, 74C (>5C below the 80C trigger) -> step down to 50%."""
    with patch(
        "bastion.dashboard.app.set_fan_speed", return_value=(True, "ok")
    ) as set_fan, patch(
        "bastion.dashboard.app.fan_control_available", return_value=True
    ):
        async with _mounted_dashboard() as (app, _pilot, _runner):
            app._auto_fan_enabled = True
            _see_the_cards_choice(app)
            app._auto_fan_speed = "90"
            app._auto_fan_state = "cooling"
            app._collector.read_cpu_temp = MagicMock(return_value=74.0)
            app._check_auto_fan(_card())
            set_fan.assert_called_once_with("50")
            assert app._auto_fan_speed == "50"
            assert app._auto_fan_state == "cooling"


async def test_check_auto_fan_returns_to_bios_auto_when_cool() -> None:
    """At 30% (60C band), 54C (>5C below 60) -> back to BIOS auto + idle."""
    with patch(
        "bastion.dashboard.app.set_fan_speed", return_value=(True, "ok")
    ) as set_fan, patch(
        "bastion.dashboard.app.fan_control_available", return_value=True
    ):
        async with _mounted_dashboard() as (app, _pilot, _runner):
            app._auto_fan_enabled = True
            app._auto_fan_speed = "30"
            app._auto_fan_state = "cooling"
            app._collector.read_cpu_temp = MagicMock(return_value=54.0)
            app._check_auto_fan(_card())
            set_fan.assert_called_once_with("auto")
            assert app._auto_fan_speed is None
            assert app._auto_fan_state == "idle"


async def test_check_auto_fan_gpu_floor_raises_engagement_speed() -> None:
    """CPU triggers at 62C (30% band) but GPU sits at 84C -> engage at 90%,
    never below what the GPU's own band demands (its firmware curve is
    suspended while we override)."""
    with patch(
        "bastion.dashboard.app.set_fan_speed", return_value=(True, "ok")
    ) as set_fan, patch(
        "bastion.dashboard.app.fan_control_available", return_value=True
    ):
        async with _mounted_dashboard() as (app, _pilot, _runner):
            app._auto_fan_enabled = True
            app._collector.read_cpu_temp = MagicMock(return_value=62.0)
            app._check_auto_fan(_card(84.0, fan=70))
            set_fan.assert_called_once_with("90")


async def test_check_auto_fan_gpu_floor_escalates_active_override() -> None:
    """Override active at 30% (CPU band), GPU climbs over 85C -> 100%."""
    with patch(
        "bastion.dashboard.app.set_fan_speed", return_value=(True, "ok")
    ) as set_fan, patch(
        "bastion.dashboard.app.fan_control_available", return_value=True
    ):
        async with _mounted_dashboard() as (app, _pilot, _runner):
            app._auto_fan_enabled = True
            app._auto_fan_speed = "30"
            app._auto_fan_state = "cooling"
            app._collector.read_cpu_temp = MagicMock(return_value=62.0)
            app._check_auto_fan({"gpu": {"temperature_c": 86.0}})
            set_fan.assert_called_once_with("100")


async def test_check_auto_fan_gpu_floor_holds_within_hysteresis() -> None:
    """At 90% on the GPU floor, GPU 76C is within hysteresis -> no change."""
    with patch(
        "bastion.dashboard.app.set_fan_speed", return_value=(True, "ok")
    ) as set_fan, patch(
        "bastion.dashboard.app.fan_control_available", return_value=True
    ):
        async with _mounted_dashboard() as (app, _pilot, _runner):
            app._auto_fan_enabled = True
            _see_the_cards_choice(app, 80, 65)
            app._auto_fan_speed = "90"
            app._auto_fan_state = "cooling"
            app._collector.read_cpu_temp = MagicMock(return_value=62.0)
            app._check_auto_fan({"gpu": {"temperature_c": 76.0}})
            set_fan.assert_not_called()


async def test_check_auto_fan_cpu_release_wins_over_hot_gpu() -> None:
    """CPU fully below the curve -> release to BIOS auto even with a hot
    GPU: GPUFanControlState=0 resumes the firmware's own (finer) curve."""
    with patch(
        "bastion.dashboard.app.set_fan_speed", return_value=(True, "ok")
    ) as set_fan, patch(
        "bastion.dashboard.app.fan_control_available", return_value=True
    ):
        async with _mounted_dashboard() as (app, _pilot, _runner):
            app._auto_fan_enabled = True
            app._auto_fan_speed = "90"
            app._auto_fan_state = "cooling"
            app._collector.read_cpu_temp = MagicMock(return_value=50.0)
            app._check_auto_fan({"gpu": {"temperature_c": 84.0}})
            set_fan.assert_called_once_with("auto")
            assert app._auto_fan_speed is None


async def test_check_auto_fan_failure_warns_and_backs_off() -> None:
    """A failed curve write is shown, and not retried on the very next tick.

    The write blocks the UI for up to the wrapper's timeout, and a broken
    setup fails every time, so retrying each 2 s refresh would freeze it. Only
    the way back to the card is tried at once, as the fan may be half taken.
    """
    with patch(
        "bastion.dashboard.app.set_fan_speed",
        return_value=(False, "Error: GPUFanControlState refused"),
    ) as set_fan, patch(
        "bastion.dashboard.app.fan_control_available", return_value=True
    ):
        async with _mounted_dashboard() as (app, _pilot, _runner):
            app._auto_fan_enabled = True
            app._collector.read_cpu_temp = MagicMock(return_value=62.0)
            app._check_auto_fan(_card())
            app._check_auto_fan(_card())
            assert [c.args[0] for c in set_fan.call_args_list] == ["30", "auto"]
            assert any(
                "GPUFanControlState refused" in n["message"]
                and n["severity"] == "warning"
                for n in app._notifications
            )
            assert app._auto_fan_state == "idle"


async def test_check_auto_fan_hot_gpu_alone_does_not_engage() -> None:
    """GPU hot but CPU below the curve and no override active -> do nothing;
    the GPU firmware curve is in control."""
    with patch(
        "bastion.dashboard.app.set_fan_speed", return_value=(True, "ok")
    ) as set_fan, patch(
        "bastion.dashboard.app.fan_control_available", return_value=True
    ):
        async with _mounted_dashboard() as (app, _pilot, _runner):
            app._auto_fan_enabled = True
            app._collector.read_cpu_temp = MagicMock(return_value=45.0)
            app._check_auto_fan({"gpu": {"temperature_c": 88.0}})
            set_fan.assert_not_called()


async def test_check_auto_fan_failed_set_keeps_state() -> None:
    """A failed set_fan_speed must not update the tracked speed/state."""
    with patch(
        "bastion.dashboard.app.set_fan_speed", return_value=(False, "err")
    ), patch(
        "bastion.dashboard.app.fan_control_available", return_value=True
    ):
        async with _mounted_dashboard() as (app, _pilot, _runner):
            app._auto_fan_enabled = True
            app._collector.read_cpu_temp = MagicMock(return_value=82.0)
            app._check_auto_fan(_card())
            assert app._auto_fan_speed is None  # retried next tick
            assert app._auto_fan_state == "idle"


# ---------------------------------------------------------------------------
# Worker direct tests -- _do_preload / _do_unload happy + edge
# ---------------------------------------------------------------------------


async def test_do_preload_status_empty_string_warns() -> None:
    """Empty status string is treated as 'unknown response'."""
    client = _stub_client()
    client.post_preload = AsyncMock(return_value={"status": ""})
    async with _mounted_dashboard(client=client) as (app, _pilot, _runner):
        await app._do_preload("qwen3:14b")
        # status falsy -> falls into else branch
        msgs = [n["message"] for n in app._notifications]
        assert any("Preload failed" in m for m in msgs)


@pytest.mark.parametrize(
    "current_state,expected_method",
    [
        ("running", "post_drain"),
        ("draining", "post_resume"),
    ],
)
async def test_do_drain_dispatch_by_state(
    current_state: str, expected_method: str
) -> None:
    client = _stub_client()
    async with _mounted_dashboard(client=client) as (app, _pilot, _runner):
        await app._do_drain(current_state=current_state)
        getattr(client, expected_method).assert_awaited()
