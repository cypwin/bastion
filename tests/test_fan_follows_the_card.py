"""The dashboard's fan curve must never leave a card with less air than the card wants.

Setting a speed takes the fan away from the card's own control. So the curve holds one only
on a temperature the broker has just read, never one below what the card would choose
itself, and only on a machine whose owner set up fan control.

The way is the real one: the dashboard asks a running broker over a socket, the broker asks
``nvidia-smi``, and the fan is set with ``sudo``. Those two tools are stand-ins that share
one pretended card, which chooses its own fan speed as long as nobody holds it.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from textual.pilot import Pilot
from textual.widgets import Label

import bastion.dashboard.app as app_module
import bastion.dashboard.modals as modals
from bastion.dashboard.app import BastionDashboard
from bastion.dashboard.client import BastionClient
from bastion.dashboard.modals import FanControlModal
from tests.live_card import OWN_FAN_CURVE, Broker, Machine, card, running_broker


@pytest.fixture(scope="module")
def shared(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Machine, Broker]]:
    machine = Machine(tmp_path_factory.mktemp("fan"), card("NVIDIA GeForce RTX 3090", 24576))
    with running_broker(machine) as broker:
        yield machine, broker


@pytest.fixture(autouse=True)
def _tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    helper = tmp_path / "helper.py"
    helper.write_text("# the installer puts the root-owned copy of the wrapper here\n")
    monkeypatch.setattr(modals, "FAN_HELPER_PATH", helper)
    monkeypatch.delenv("BASTION_FAN_CONTROL", raising=False)
    # Each test refreshes by hand.
    monkeypatch.setattr(BastionDashboard, "_tick", AsyncMock(return_value=None))
    # The pretended card's fan follows the heat at once.
    monkeypatch.setattr(app_module, "_FAN_SETTLES_S", 0.0)


class Screen:
    """The dashboard, the pretended card behind it, and what it told its user."""

    def __init__(self, app: BastionDashboard, pilot: Pilot[Any], machine: Machine) -> None:
        self.app = app
        self.pilot = pilot
        self.machine = machine
        self.said: list[str] = []
        self.cpu = 40.0
        app._collector.read_cpu_temp = lambda: self.cpu  # type: ignore[method-assign]
        app.notify = self._notify  # type: ignore[method-assign,assignment]

    def _notify(self, message: str, **_kwargs: Any) -> None:
        self.said.append(message)

    async def look(self, *, cpu: float | None = None, gpu: int | None = None) -> int | None:
        """Refresh at these temperatures; return the speed the fan is held at then."""
        self.cpu = self.cpu if cpu is None else cpu
        if gpu is not None:
            self.machine.heat(gpu)
        self.app._backoff_until = 0.0
        await self.app.refresh_data()
        return self.machine.held

    async def text(self) -> str:
        """What the screen shows."""
        await self.pilot.pause()
        return "\n".join(strip.text for strip in self.app.screen._compositor.render_strips())

    async def fan_dialog(self) -> str:
        """What ``[f]`` says about the curve."""
        self.app.action_fan_control()
        await self.pilot.pause()
        said = str(self.app.screen.query_one("#fan-auto-detail", Label).render())
        self.app.pop_screen()
        return said

    async def gives_it_back(self) -> bool:
        """Whether the fan is the card's again within three seconds of refreshes."""
        for _ in range(30):
            if await self.look() is None:
                return True
            await asyncio.sleep(0.1)
        return False

    def pick(self, choice: str) -> None:
        real = self.app.push_screen
        self.app.push_screen = lambda _screen, callback=None: callback(choice)  # type: ignore
        self.app.action_fan_control()
        self.app.push_screen = real  # type: ignore[method-assign]


@asynccontextmanager
async def _screen(
    machine: Machine, broker: Broker, monkeypatch: pytest.MonkeyPatch, *,
    released: bool = True, **options: Any,
) -> AsyncIterator[Screen]:
    """Open the dashboard. *released*: it has already made sure that nobody holds the fan."""
    monkeypatch.setenv("PATH", machine.path)
    machine.reset()
    for _ in range(100):  # the broker lists the cards right after its start
        gpu = broker.status()["gpu"]
        if gpu["temperature_c"] == 45 and gpu.get("cards_found", 1):
            break
        await asyncio.sleep(0.1)
    app = BastionDashboard(url=broker.url, **options)
    app._fan_was_released = released
    async with app.run_test(size=(160, 60)) as pilot:
        screen = Screen(app, pilot, machine)
        for _ in range(100):  # the process list says which machine the broker runs on
            await screen.look()
            if (app._last_process_snapshot or {}).get("machine"):
                break
            await asyncio.sleep(0.1)
        await screen.look()
        yield screen
        await pilot.pause()


# ── An old or missing temperature ───────────────────────────────────────


async def test_the_fan_goes_back_to_the_card_when_the_broker_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine = Machine(tmp_path / "own", card("NVIDIA GeForce RTX 3090", 24576))
    with running_broker(machine) as broker:
        async with _screen(machine, broker, monkeypatch) as screen:
            assert await screen.look(cpu=62, gpu=55) == 30
            broker.stop()
            assert await screen.look(gpu=88) is None
            told = [line for line in screen.said if "runs its fan itself again" in line]
            assert len(told) == 1 and "no fresh GPU temperature" in told[0]
            for _ in range(3):
                assert await screen.look() is None
            await screen.app.refresh_data()  # in the pause between two tries
            assert machine.written == ["30", "auto"]


async def test_the_fan_goes_back_to_the_card_when_the_card_cannot_be_read(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The broker answers, without a temperature. That used to count as 0 °C."""
    machine, broker = shared
    async with _screen(machine, broker, monkeypatch) as screen:
        assert await screen.look(cpu=62, gpu=82) == 90
        machine.change(lost=True)
        assert await screen.look() is None
        assert machine.written == ["90", "auto"], "it was lowered to 30 first"

        machine.change(lost=False)
        for _ in range(100):  # the broker looks again every two seconds
            if broker.status()["gpu"]["temperature_c"]:
                break
            await asyncio.sleep(0.1)
        assert await screen.look() is None, "the card has just got its fan back"
        screen.app._card_decides_until = 0.0
        assert await screen.look() == 90


async def test_the_fan_goes_back_to_the_card_when_a_refresh_hangs(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine, broker = shared
    monkeypatch.setattr(app_module, "_FAN_TRUSTS_A_READING_S", 0.5)
    async with _screen(machine, broker, monkeypatch, interval=0.2) as screen:
        assert await screen.look(cpu=62, gpu=55) == 30
        await asyncio.sleep(0.8)  # and no refresh in all that time
        assert machine.held is None


async def test_a_refresh_too_slow_for_the_curve_leaves_the_fan_alone(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine, broker = shared
    async with _screen(machine, broker, monkeypatch, interval=60) as screen:
        assert await screen.look(cpu=90, gpu=55) is None
        assert machine.written == []
        assert [line for line in screen.said if "every 60 s is too slow" in line]


async def test_a_missing_cpu_temperature_gives_the_fan_back_too(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine, broker = shared
    async with _screen(machine, broker, monkeypatch) as screen:
        assert await screen.look(cpu=62, gpu=55) == 30
        screen.app._collector.read_cpu_temp = lambda: None  # type: ignore[method-assign]
        assert await screen.look() is None


# ── The curve ends by itself ────────────────────────────────────────────


async def test_a_moment_without_a_fan_speed_does_not_leave_a_hot_card_at_the_pick(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dialog calls a pick the least, which heat can raise. That has to stay true."""
    machine, broker = shared
    async with _screen(machine, broker, monkeypatch) as screen:
        await screen.look(gpu=85)
        screen.pick("30")
        assert await screen.look() == 90, "the card chooses 75 % there"
        machine.change(no_fan_speed=True)
        assert await screen.look() is None
        assert [line for line in screen.said if "no fresh fan speed" in line]
        assert await screen.look(gpu=92) is None, "the card wants 100 %"

        machine.change(no_fan_speed=False)
        await screen.look(gpu=85)
        screen.app._card_decides_until = 0.0
        assert await screen.look() == 90, "the curve goes on, with the pick as its least"
        assert await screen.look(gpu=45) == 30


async def test_a_card_without_a_fan_speed_ends_the_curve_and_the_pick(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine, broker = shared
    async with _screen(machine, broker, monkeypatch) as screen:
        screen.pick("30")
        assert await screen.look() == 30
        machine.change(no_fan_speed=True)
        for heat in (45, 70, 85, 92, 92, 92, 92, 92):
            assert await screen.look(gpu=heat) is None, f"card at {heat}"
        told = [line for line in screen.said if "does not say how fast its fan runs" in line]
        assert len(told) == 1 and not screen.app._auto_fan_enabled


# ── A write that fails ──────────────────────────────────────────────────


async def test_a_step_up_that_fails_gives_the_fan_back_at_once(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine, broker = shared
    async with _screen(machine, broker, monkeypatch) as screen:
        assert await screen.look(cpu=62, gpu=55) == 30
        machine.change(fails=1)
        assert await screen.look(cpu=72) is None, "it was held at 30 for a minute"
        assert machine.failed == ["50"]
        for _ in range(3):
            assert await screen.look(gpu=90) is None
        assert len([line for line in screen.said if "Auto-fan failed" in line]) == 1


async def test_a_fan_that_is_not_given_back_is_an_alert_until_it_is(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine, broker = shared
    monkeypatch.setattr(app_module, "_RELEASE_AGAIN_S", 0.6)
    async with _screen(machine, broker, monkeypatch) as screen:
        assert await screen.look(cpu=62, gpu=55) == 30
        machine.change(lost=True, fails=2)
        assert await screen.look() == 30
        assert await screen.look() == 30, "not again at once: a try can block the screen"
        assert machine.failed == ["auto"]
        assert "fan may still be held at 30%" in await screen.text()
        assert await screen.gives_it_back() and machine.failed == ["auto", "auto"]
        assert "may still be held" not in await screen.text()
        assert len([line for line in screen.said if "may still be held" in line]) == 1


async def test_a_release_that_fails_while_a_refresh_hangs_is_tried_again(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine, broker = shared
    monkeypatch.setattr(app_module, "_FAN_TRUSTS_A_READING_S", 0.5)
    monkeypatch.setattr(app_module, "_RELEASE_AGAIN_S", 0.2)
    async with _screen(machine, broker, monkeypatch, interval=0.2) as screen:
        assert await screen.look(cpu=62, gpu=55) == 30
        machine.change(fails=2)
        await asyncio.sleep(2.0)  # and no refresh in all that time
        assert machine.failed == ["auto", "auto"] and machine.held is None


async def test_a_pick_goes_back_too_when_no_refresh_follows_it(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine, broker = shared
    monkeypatch.setattr(app_module, "_FAN_TRUSTS_A_READING_S", 0.5)
    async with _screen(machine, broker, monkeypatch, interval=0.2) as screen:
        screen.pick("50")
        assert machine.held == 50
        await asyncio.sleep(1.0)
        assert machine.held is None


async def test_auto_ends_the_pick_even_when_it_fails_at_first(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine, broker = shared
    monkeypatch.setattr(app_module, "_RELEASE_AGAIN_S", 0.6)
    async with _screen(machine, broker, monkeypatch) as screen:
        screen.pick("50")
        assert await screen.look() == 50
        machine.change(fails=1)
        screen.pick("auto")
        assert machine.held == 50
        assert await screen.gives_it_back()
        screen.app._card_decides_until = 0.0
        assert await screen.look() is None, "nobody asks for 50 any more"


async def test_a_helper_that_disappears_is_not_forgotten(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine, broker = shared
    monkeypatch.setattr(app_module, "_RELEASE_AGAIN_S", 0.6)
    async with _screen(machine, broker, monkeypatch) as screen:
        assert await screen.look(cpu=62, gpu=55) == 30
        helper = modals.FAN_HELPER_PATH
        monkeypatch.setattr(modals, "FAN_HELPER_PATH", helper.with_name("gone.py"))
        assert await screen.look(gpu=90) == 30
        shown = await screen.text()
        assert "fan may still be held at 30%" in shown and "install-fan-helper.sh" in shown
        monkeypatch.setattr(modals, "FAN_HELPER_PATH", helper)
        assert await screen.gives_it_back()
        assert "may still be held" not in await screen.text()


async def test_a_release_without_the_sudo_rule_is_tried_until_the_rule_is_back(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine, broker = shared
    monkeypatch.setattr(app_module, "_RELEASE_AGAIN_S", 0.6)
    async with _screen(machine, broker, monkeypatch) as screen:
        assert await screen.look(cpu=62, gpu=55) == 30
        machine.change(no_rule=True)
        assert await screen.look(cpu=40) == 30
        assert await screen.look(gpu=90) == 30
        assert "fan may still be held at 30%" in await screen.text()
        machine.change(no_rule=False)
        assert await screen.gives_it_back()


async def test_a_curve_that_ends_keeps_trying_to_give_the_fan_back(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine, broker = shared
    monkeypatch.setattr(app_module, "_RELEASE_AGAIN_S", 0.6)
    async with _screen(machine, broker, monkeypatch) as screen:
        assert await screen.look(cpu=62, gpu=55) == 30
        # From here on the dashboard talks to a broker on another machine.
        monkeypatch.setattr(app_module, "machine_fingerprint", lambda: "another machine")
        machine.change(fails=1)
        assert await screen.look(gpu=88) == 30
        assert "fan may still be held at 30%" in await screen.text()
        assert await screen.gives_it_back()


# ── Never below the card's own choice ───────────────────────────────────


async def test_at_every_step_the_card_has_at_least_the_air_it_wants(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine, broker = shared
    monkeypatch.setattr(app_module, "_CARD_DECIDES_S", 0.0)
    held = set()
    async with _screen(machine, broker, monkeypatch) as screen:
        warm_up = [(62, heat) for heat in range(45, 90, 3)]
        cpu_climbs = [(cpu, 63) for cpu in (64, 71, 78, 81, 86, 90)]
        busy_card = [(83, heat) for heat in (66, 72, 79, 84, 91, 95)]
        cool_down = [(cpu, cpu - 5) for cpu in range(90, 40, -4)]
        for cpu, gpu in warm_up + cpu_climbs + busy_card + cool_down:
            speed = await screen.look(cpu=cpu, gpu=gpu)
            wants = machine.own_choice()
            assert speed is None or speed >= wants, f"CPU {cpu}, card {gpu}: {machine.written}"
            held.add(speed)
    assert {None, 30, 50, 90, 100} <= held, "the curve must still do its work"


async def test_a_speed_left_by_a_killed_dashboard_is_not_the_cards_choice(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fan shows 30 % at any heat then, which says nothing about what the card wants."""
    machine, broker = shared
    async with _screen(machine, broker, monkeypatch, released=False) as screen:
        machine.change(held=30)
        await screen.look(gpu=74)
        assert await screen.look(cpu=72, gpu=72) is None
        assert machine.written == ["auto"], "first of all nobody holds it any more"
        screen.app._card_decides_until = 0.0
        assert await screen.look() is None, "the card wants 55 % and the curve only 50 %"
        assert await screen.look(gpu=60) == 50


@pytest.mark.parametrize("choice", ["auto", "50"])
async def test_a_speed_left_by_a_killed_dashboard_is_forgotten_after_a_choice_in_the_dialog(
    choice: str, shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guide says to pick Auto in [f] after a kill. The curve must not count the 30 %."""
    machine, broker = shared
    async with _screen(machine, broker, monkeypatch, released=False) as screen:
        machine.change(held=30)
        for heat in (60, 66, 72, 75, 79):
            await screen.look(gpu=heat)
        await screen.look(gpu=72)
        screen.pick(choice)
        for heat in (72, 78):
            await screen.look(cpu=72, gpu=heat)
            screen.app._card_decides_until = 0.0
            held = await screen.look()
            assert held is None, f"held at {held} where the card wants 55 %"


async def test_the_first_pick_says_that_the_card_goes_first(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nobody knows yet what the card chooses, so the pick can't be compared with it."""
    machine, broker = shared
    async with _screen(machine, broker, monkeypatch, released=False) as screen:
        screen.pick("50")
        assert await screen.look() is None
        assert [line for line in screen.said if "half a minute" in line and "50%" in line]
        screen.app._card_decides_until = 0.0
        assert await screen.look() == 50


# CPU and card temperature at each refresh, two seconds apart.
_SHORT_WORK_THEN_LONG = [
    *[(40, 50)] * 30, *((40, heat) for heat in range(50, 80, 5)), *[(40, 50)] * 150,
    (72, 60), (72, 65), *[(72, 70)] * 300,
]
_ONE_DEGREE_TOO_MANY = [*[(40, 69)] * 30, *[(40, 70)] * 2, *[(72, 70)] * 100]
_ONE_HOT_READING = [*[(40, 69)] * 30, (40, 70), *[(40, 69)] * 10, *[(72, 70)] * 100]
_COOLER_BY_FIVE = [*[(40, 74)] * 30, *[(40, 69)] * 30, *[(72, 70)] * 100]
_WORK_THAT_STAYS = [*[(40, 50)] * 30, *[(72, 70)] * 200]


# An hour of short answers with pauses between them.
_BURSTS = [
    *[(40, 55)] * 30, *[(72, heat) for heat in [55] * 13 + [60, 65, 69, 71, 73, 74, 75]] * 90,
]
_BURSTS_A_LITTLE_HOTTER_THAN_KNOWN = [
    *[(40, 73)] * 60, *[(72, heat) for heat in [60] * 13 + [65, 68, 70, 72, 73, 74, 75]] * 90,
]

# An hour of work that never lets the fan settle at its peaks: the card's temperatures of one
# turn, two seconds apart.
_TURNS = {
    "ten seconds up, ten down": [61, 64, 66, 69, 72, 69, 66, 64, 61, 58],
    "12 s of work, 12 s of pause": [60, 64, 68, 73, 73, 73, 68, 64, 60, 55, 55, 55],
    "30 s of work, 20 s of pause": [
        60, 64, 68, *[73] * 12, 68, 64, 60, *[55] * 7,
    ],
    "20 s of work every two minutes": [56, 61, 66, *[72] * 7, 66, 61, 56, *[50] * 47],
    "90 s of work, 60 s of pause": [56, 61, 66, *[72] * 42, 66, 61, 56, *[50] * 27],
}
_WOBBLE = random.Random(1)
_STEADY_BUT_FOR_A_DEGREE_OR_TWO = [round(_WOBBLE.gauss(68, 1)) for _ in range(1800)]


class SlowFan:
    """A card whose fan takes its time, on a pretended clock, with the real curve."""

    def __init__(self, points_per_second: int, monkeypatch: pytest.MonkeyPatch) -> None:
        self.held: int | None = None
        self.written: list[str] = []
        self.fan = 0.0
        self._step = points_per_second * 2.0
        self._cpu = 0
        self.clock = 1000.0
        self.hangs = False
        self.below = 0  # so many refreshes in a row held below what the card wants
        self.may_be_below = 0
        monkeypatch.setattr(app_module, "_FAN_SETTLES_S", 10.0)
        monkeypatch.setattr(app_module, "fan_control_available", lambda: True)
        monkeypatch.setattr(app_module, "set_fan_speed", self._write)
        monkeypatch.setattr(app_module, "time", SimpleNamespace(
            monotonic=lambda: self.clock, time=lambda: self.clock,
        ))
        self.app = BastionDashboard()
        self.app._fan_was_released = True
        self.app._collector.read_cpu_temp = lambda: self._cpu  # type: ignore[method-assign]

    def _write(self, speed: str) -> tuple[bool, str]:
        if self.hangs:
            self.clock += 10.0
            return False, "fan control timed out"
        self.held = None if speed == "auto" else int(speed)
        self.written.append(speed)
        return True, "ok"

    @staticmethod
    def wants(heat: float) -> int:
        return max(speed for start, speed in OWN_FAN_CURVE if heat >= start)

    def refresh(self, cpu: int, heat: int) -> None:
        """Two seconds later. The fan may not be held below what the card wants."""
        self._cpu = cpu
        self.clock += 2.0
        aim = self.wants(heat) if self.held is None else self.held
        way = aim - self.fan
        self.fan += max(-self._step, min(self._step, way))
        self.app._check_auto_fan(
            {"gpu": {"temperature_c": heat, "fan_speed_pct": round(self.fan)}},
        )
        short = self.held is not None and self.held < self.wants(heat)
        self.below = self.below + 1 if short else 0
        assert self.below <= self.may_be_below, (
            f"held at {self.held} at {heat} °C: {self.app._card_chose}"
        )


@pytest.mark.parametrize("story", [
    _SHORT_WORK_THEN_LONG, _ONE_DEGREE_TOO_MANY, _ONE_HOT_READING, _COOLER_BY_FIVE,
    _WORK_THAT_STAYS,
])
@pytest.mark.parametrize("points_per_second", [1, 2, 5, 10, 100])
async def test_a_fan_on_its_way_up_does_not_show_what_the_card_wants(
    points_per_second: int, story: list[tuple[int, int]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = SlowFan(points_per_second, monkeypatch)
    card.fan = card.wants(story[0][1])
    async with card.app.run_test():
        for cpu, heat in story:
            card.refresh(cpu, heat)
        assert card.fan == card.wants(70) == 55, "the card settles there"
        for _ in range(3):
            card.refresh(82, 70)
        assert card.held == 90, "the curve must still do its work"


async def test_after_a_break_the_old_readings_say_nothing_about_the_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Switched on again while the card speeds its fan up, the curve must look afresh."""
    card = SlowFan(2, monkeypatch)
    card.fan = card.wants(75)
    async with card.app.run_test():
        for _ in range(20):
            card.refresh(50, 75)
        card.app._auto_fan_enabled = False
        for _ in range(150):
            card.refresh(50, 35)
        for _ in range(3):
            card.refresh(72, 75)
        card.app._auto_fan_enabled = True
        for _ in range(120):
            card.refresh(72, 75)


async def test_tries_that_hang_leave_the_screen_most_of_the_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each try blocks the dashboard until it ends."""
    card = SlowFan(100, monkeypatch)
    async with card.app.run_test():
        card.app._set_fan("50")
        card.hangs = True
        card.app._set_fan("auto")
        before = card.clock
        for _ in range(60):  # a refresh every second that is left
            card.clock += 1.0
            card.app._drive_fan(None)
        blocked = card.clock - before - 60
        assert blocked == 30, "three tries of ten seconds"
        card.hangs = False
        card.clock += 20.0
        card.app._drive_fan(None)
        assert card.held is None


@pytest.mark.parametrize("story", [_BURSTS, _BURSTS_A_LITTLE_HOTTER_THAN_KNOWN])
@pytest.mark.parametrize("pick", [None, "50", "70"])
@pytest.mark.parametrize("points_per_second", [1, 3])
async def test_the_fan_does_not_change_hands_at_every_burst_of_work(
    points_per_second: int, pick: str | None, story: list[tuple[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = SlowFan(points_per_second, monkeypatch)
    card.fan = card.wants(story[0][1])
    card.may_be_below = 5  # a burst is over before the card's own fan gets to what it wants
    async with card.app.run_test():
        card.app._manual_fan_speed = pick
        for cpu, heat in story:
            card.refresh(cpu, heat)
    assert 0 < len(card.written) <= 14, "two each ten minutes at most, in an hour"


async def _an_hour(
    card: SlowFan, cpu: int, turn: list[int], pick: str | None, then: int | None = None,
) -> float:
    """Work in these turns for an hour; return for how much of it the fan was held.

    *then*: the card keeps this heat for ten minutes more.
    """
    card.app._fan_was_released = False  # as right after the start
    card.fan = card.wants(turn[-1])
    held = 0
    async with card.app.run_test():
        if pick:
            card.app._set_fan(pick)
            card.app._manual_fan_speed = pick
        for refresh in range(1800):
            card.refresh(cpu, turn[refresh % len(turn)])
            held += card.held is not None
        for _ in range(300 if then else 0):
            card.refresh(cpu, then or 0)
    return held / 1800


@pytest.mark.parametrize("turn", _TURNS.values(), ids=_TURNS.keys())
@pytest.mark.parametrize("points_per_second", [1, 3, 10])
async def test_a_pick_is_held_under_work_that_comes_in_turns(
    points_per_second: int, turn: list[int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dialog calls the pick the least. The card's choice at the peaks never shows."""
    card = SlowFan(points_per_second, monkeypatch)
    assert await _an_hour(card, 40, turn, "90") > 0.95
    assert len(card.written) <= 8


@pytest.mark.parametrize("turn", _TURNS.values(), ids=_TURNS.keys())
@pytest.mark.parametrize("points_per_second", [1, 3, 10])
async def test_a_hot_cpu_gets_its_air_under_work_that_comes_in_turns(
    points_per_second: int, turn: list[int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nobody picked a speed, so the curve watches for ten minutes before it takes the fan."""
    card = SlowFan(points_per_second, monkeypatch)
    assert await _an_hour(card, 82, turn, None) > 0.8
    assert len(card.written) <= 8


@pytest.mark.parametrize(("cpu", "pick"), [(40, "90"), (82, None)])
async def test_a_reading_that_wobbles_does_not_cost_the_fan(
    cpu: int, pick: str | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = SlowFan(3, monkeypatch)
    assert await _an_hour(card, cpu, _STEADY_BUT_FOR_A_DEGREE_OR_TWO, pick) > 0.9
    assert len(card.written) <= 14


async def test_a_pick_waits_until_a_card_that_warms_up_has_done_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Else the fan changes hands at every degree on the way."""
    card = SlowFan(3, monkeypatch)
    warms_up = [45 + min(30, refresh // 4) for refresh in range(1800)]
    assert await _an_hour(card, 40, warms_up, "90") > 0.9
    assert len(card.written) <= 6


async def test_a_heat_that_nobody_saw_the_card_at_is_not_guessed_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It was hot while the fan may have shown another speed, and since then it was cool."""
    card = SlowFan(3, monkeypatch)
    card.fan = card.wants(50)
    async with card.app.run_test():
        for heat in [50] * 30:
            card.refresh(40, heat)
        card.app._manual_fan_speed = "30"
        card.app._set_fan("auto")
        for heat in [74] * 3 + [50] * 20:
            card.refresh(40, heat)
        assert card.held == 30
        card.refresh(40, 62)
        assert card.held is None


async def test_a_hotter_card_wants_at_least_what_it_chose_when_it_was_cooler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At 73 °C it chose 55 %. In the short turns at 75 °C its fan never gets that far."""
    card = SlowFan(1, monkeypatch)
    card.fan = card.wants(73)
    async with card.app.run_test():
        card.app._manual_fan_speed = "50"
        for heat in [73] * 60 + ([60] * 20 + [75] * 4) * 20:
            card.refresh(40, heat)


async def test_a_card_that_stays_hot_after_work_in_turns_soon_gets_its_fan_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In turns this fan never got to 50 %. In steady work the card wants 55 %."""
    card = SlowFan(1, monkeypatch)
    card.may_be_below = 45  # a minute and a half
    assert await _an_hour(card, 40, _TURNS["12 s of work, 12 s of pause"], "50", then=72) > 0.9
    assert card.held is None and card.fan == 55
    assert card.app._card_chose[72] == 55, "now it is known"


async def test_a_pick_comes_back_on_the_real_way_while_the_heat_swings(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine, broker = shared
    monkeypatch.setattr(app_module, "_FAN_SETTLES_S", 10.0)  # no swing here takes that long
    monkeypatch.setattr(app_module, "_CARD_DECIDES_S", 1.0)
    async with _screen(machine, broker, monkeypatch, released=False) as screen:
        screen.pick("90")
        assert await screen.look(gpu=58) is None, "first the card shows what it chooses"
        until = asyncio.get_running_loop().time() + 2.0
        while asyncio.get_running_loop().time() < until:
            for heat in (62, 67, 72, 67, 62, 58):
                await screen.look(gpu=heat)
        for heat in (62, 67, 72, 67, 62, 58) * 3:
            assert await screen.look(gpu=heat) == 90, machine.written
        assert "now 90%" in " ".join((await screen.fan_dialog()).split())
        assert await screen.look(gpu=76) is None, "hotter than it was in the last turns"


async def test_a_card_that_already_runs_its_fan_as_fast_keeps_it(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine, broker = shared
    async with _screen(machine, broker, monkeypatch) as screen:
        assert await screen.look(cpu=72, gpu=65) == 50, "the card chooses 35 % there"
        assert await screen.look(cpu=72, gpu=72) is None, "and 55 % there"
        screen.app._card_decides_until = 0.0
        assert await screen.look() is None
        assert "chooses up to 55% itself" in screen.app._auto_fan_waits
        assert machine.written == ["50", "auto"]


async def test_a_pick_below_the_cards_choice_waits_until_the_card_wants_less(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine, broker = shared
    async with _screen(machine, broker, monkeypatch) as screen:
        await screen.look(gpu=72)
        screen.pick("30")
        assert machine.written == []
        assert "up to 55% itself" in screen.said[-1] and "auto-trigger off" in screen.said[-1]
        assert await screen.look(gpu=55) == 30, "now it is more than the card wants"
        assert await screen.look(gpu=72) is None, "and now it is less again"


async def test_a_pick_goes_back_to_the_card_with_the_temperature(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dialog promises that heat can raise a pick. Without a temperature it can't."""
    machine, broker = shared
    async with _screen(machine, broker, monkeypatch) as screen:
        screen.pick("50")
        assert await screen.look() == 50
        machine.change(lost=True)
        assert await screen.look() is None
        assert screen.app._manual_fan_speed == "50", "the pick is kept for later"


async def test_control_with_the_curve_off_a_pick_is_the_owners_word(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine, broker = shared
    async with _screen(machine, broker, monkeypatch) as screen:
        await screen.look(gpu=72)
        screen.pick("30")
        screen.pick("toggle-auto")
        assert machine.held == 30
        assert await screen.look(gpu=80) == 30
    assert machine.held is None, "quitting gives it back"


# ── Another card's temperature ──────────────────────────────────────────


async def test_two_cards_and_the_curve_stays_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The helper sets the fans of all cards, and the broker reads only one."""
    machine = Machine(
        tmp_path / "own", card("NVIDIA T400 4GB", 4096), card("NVIDIA GeForce RTX 3090", 24576),
    )
    with running_broker(machine) as broker:
        async with _screen(machine, broker, monkeypatch) as screen:
            for _ in range(3):
                assert await screen.look(cpu=90) is None
            assert machine.written == []
            assert len([line for line in screen.said if "several cards" in line]) == 1


async def test_a_broker_elsewhere_does_not_drive_this_fan(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine, broker = shared
    monkeypatch.setattr(app_module, "machine_fingerprint", lambda: "another machine")
    async with _screen(machine, broker, monkeypatch) as screen:
        for _ in range(3):
            assert await screen.look(cpu=90) is None
        assert machine.written == []
        assert len([line for line in screen.said if "another machine" in line]) == 1


@pytest.mark.parametrize(("count", "reason"), [
    ("left out", "the broker does not say how many cards there are; restart it to update"),
    (None, "the broker has not counted the cards yet"),
])
async def test_a_broker_that_does_not_count_the_cards_is_named_as_the_reason(
    count: str | None, reason: str,
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dashboard is updated first and the broker still runs the older code."""
    machine, broker = shared
    ask = BastionClient.poll

    async def older(self: BastionClient) -> dict[str, Any]:
        status = await ask(self)
        del status["gpu"]["cards_found"]
        if count is None:
            status["gpu"]["cards_found"] = None
        return status

    async with _screen(machine, broker, monkeypatch) as screen:
        monkeypatch.setattr(BastionClient, "poll", older)
        screen.pick("90")
        assert await screen.look(gpu=65) is None
        told = [line for line in screen.said if "runs its fan itself again" in line]
        assert len(told) == 1 and reason in told[0], told
        assert reason in " ".join((await screen.fan_dialog()).split())


# ── Nobody set up fan control ───────────────────────────────────────────


async def test_a_plain_checkout_never_hears_of_the_fan(
    shared: tuple[Machine, Broker], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every checkout has the wrapper script. The root helper is what an owner installs."""
    machine, broker = shared
    assert modals.FAN_WRAPPER_PATH.exists()
    monkeypatch.setattr(modals, "FAN_HELPER_PATH", tmp_path / "not-installed.py")
    async with _screen(machine, broker, monkeypatch) as screen:
        for _ in range(3):
            screen.app._auto_fan_retry_at = 0.0
            assert await screen.look(cpu=90, gpu=60) is None
        assert machine.written == []
        assert not [line for line in screen.said if "fan" in line.lower()]

        screen.app.action_fan_control()
        await asyncio.sleep(0.2)
        assert isinstance(screen.app.screen, FanControlModal)
        shown = " ".join(
            str(getattr(label, "content", "")) for label in screen.app.screen.query("Label")
        )
        assert "install-fan-helper.sh" in shown


async def test_a_helper_without_its_sudo_rule_is_said_once(
    shared: tuple[Machine, Broker], monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine, broker = shared
    async with _screen(machine, broker, monkeypatch) as screen:
        machine.change(no_rule=True)
        for _ in range(3):
            screen.app._auto_fan_retry_at = 0.0
            await screen.look(cpu=90, gpu=60)
        told = [line for line in screen.said if "fan" in line.lower()]
        assert len(told) == 1 and "install-fan-helper.sh" in told[0], told


@pytest.mark.parametrize("mode", ["direct", "sudo"])
def test_only_the_way_in_use_counts_as_set_up(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BASTION_FAN_CONTROL", mode)
    monkeypatch.setattr(modals, "FAN_HELPER_PATH", tmp_path / "not-installed.py")
    assert modals.fan_control_available() is (mode == "direct")
