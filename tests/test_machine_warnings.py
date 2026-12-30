"""The four warnings: when each speaks, when it must stay quiet, and when it can't know."""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import patch

import pytest

import bastion.machine_warnings as warnings
from bastion.machine_warnings import Check, MachineWarnings
from bastion.programs import Process, Program, Reading

GB = 2**30


def program(name: str, cores: float = 0.0, ram: float = 0.0, **more: Any) -> Program:
    return Program(
        key=more.pop("key", f"unit:/{name}:1"), name=name, kind=more.pop("kind", "app"),
        cores=cores, ram=int(ram * GB), path=f"/{name}", **more,
    )


def machine(*rows: Program, cores: float = 2.0, left: float = 48.0) -> Reading:
    rest = Program(key="rest", name="in no program", kind="", cores=0.0, ram=30 * GB)
    return Reading([*rows, rest], cores, 24, 64 * GB, int(left * GB))


def model(size: float, on_card: float | None, name: str = "qwen3.8:27b") -> dict[str, Any]:
    return {
        "name": name, "size_bytes": int(size * GB),
        "size_vram": None if on_card is None else int(on_card * GB),
    }


def status(*models: dict[str, Any], used: float | None = 0.0, **more: Any) -> dict[str, Any]:
    used_mb = None if used is None else used * 1024
    return {
        "loaded_models": list(models), "gpu_state": "ok", "vram_state": "ok",
        "gpu": {"vram_used_mb": used_mb, "vram_total_mb": 32768}, **more,
    }


def said(checks: list[Check], kind: str) -> Check:
    found = [check for check in checks if check.key.split(":")[0] == kind]
    assert len(found) == 1, checks
    return found[0]


# 1. A model runs partly or fully from RAM ----------------------------------


@pytest.mark.parametrize(("size", "on_card", "verdict", "words"), [
    (19.5, 15.4, "warn", "runs partly from RAM: 4.1 GB of 19.5 GB"),
    (19.5, 0, "warn", "runs fully from RAM"),
    (19.5, 19.5, "ok", "Every loaded model is on the card"),
    (19.5, 18.6, "ok", "Every"),  # under 1 GB
    (30, 28.8, "ok", "Every"),  # over 1 GB, under 5 %
    (0.3, 0, "ok", "Every"),
    (19.5, None, "unknown", "Ollama gave no figure"),
    (0, 0, "unknown", "Ollama gave no figure"),
])
def test_a_model_in_ram(size: float, on_card: float | None, verdict: str, words: str) -> None:
    check = said(MachineWarnings().check(machine(), status(model(size, on_card))), "model-in-ram")
    assert check.verdict == verdict
    assert words in check.text


@pytest.mark.parametrize(("answer", "verdict"), [
    ({}, "unknown"), (None, "unknown"), (status(vram_state="unknown"), "unknown"),
    (status(), "ok"), (status(model(9, 0), gpu_state="unmonitored"), "ok"),
])
def test_no_answer_is_not_fine_and_no_card_is_no_problem(answer: Any, verdict: str) -> None:
    assert said(MachineWarnings().check(machine(), answer), "model-in-ram").verdict == verdict


def test_it_names_who_else_wants_the_cpu_only_when_the_cpu_is_busy() -> None:
    rows = program("qwen3.8:27b", 9.6, kind="model"), program("claude", 5.5)
    answer = status(model(19.5, 15.4))
    busy = said(MachineWarnings().check(machine(*rows, cores=20.0), answer), "model-in-ram")
    idle = said(MachineWarnings().check(machine(*rows, cores=15.0), answer), "model-in-ram")
    elsewhere = said(MachineWarnings().check(machine(rows[1], cores=20.0), answer), "model-in-ram")
    assert "claude uses 5.5 cores" in busy.text
    assert "claude" not in idle.text and "claude" not in elsewhere.text
    assert busy.key == idle.key  # so the changing number is no new warning


# 2. RAM is short -----------------------------------------------------------


@pytest.mark.parametrize(("left", "pressure", "verdict"), [
    (48, 0.0, "ok"), (4.1, 0.0, "ok"), (3.9, 0.0, "warn"), (48, 12.0, "warn"), (48, 9.9, "ok"),
    (48, None, "ok"), (3.0, None, "warn"),
])
def test_ram_short(left: float, pressure: float | None, verdict: str) -> None:
    rows = program("a", ram=1), program("b", ram=9), program("c", ram=5), program("d", ram=3)
    checks = MachineWarnings().check(machine(*rows, left=left), pressure=pressure)
    check = said(checks, "ram-short")
    assert check.verdict == verdict
    if verdict == "warn":
        assert "b 9.0 GB, c 5.0 GB, d 3.0 GB" in check.text
        assert "in no program" not in check.text


def test_a_small_machine_has_a_smaller_limit() -> None:
    small = Reading([], 1.0, 4, 16 * GB, int(1.7 * GB))
    assert said(MachineWarnings().check(small), "ram-short").verdict == "ok"
    small = Reading([], 1.0, 4, 16 * GB, int(1.5 * GB))
    assert said(MachineWarnings().check(small), "ram-short").verdict == "warn"
    unread = Reading([], None, 4, 0, 0)
    assert said(MachineWarnings().check(unread), "ram-short").verdict == "unknown"


# 3. The system ended a program for lack of RAM ------------------------------


def test_a_kill_is_named_and_stays_for_a_while() -> None:
    now = [0.0]
    checks = MachineWarnings(clock=lambda: now[0])
    old = machine(program("a", kills=2), program("b", kills=0))
    assert said(checks.check(old), "killed").verdict == "ok"  # before our time
    new = machine(program("a", kills=2), program("b", kills=1, kind="terminal tab"))
    first = said(checks.check(new), "killed")
    assert (first.verdict, first.key) == ("warn", "killed:/b")
    assert "a program in b (terminal tab)" in first.text
    now[0] = 500.0
    assert said(checks.check(new), "killed").verdict == "warn"
    now[0] = 700.0
    assert said(checks.check(new), "killed").verdict == "ok"


def test_a_new_unit_with_a_kill_counts() -> None:
    checks = MachineWarnings()
    checks.check(machine(program("a", kills=0)))
    fresh = machine(program("a", kills=0), program("c", kills=3))
    assert "3 programs in c" in said(checks.check(fresh), "killed").text


def test_a_single_look_tells_old_kills_as_old() -> None:
    check = said(MachineWarnings(once=True).check(machine(program("a", kills=2))), "killed")
    assert check.verdict == "warn" and "since it started" in check.text


def test_no_counts_is_not_no_kills() -> None:
    assert said(MachineWarnings().check(machine(program("a"))), "killed").verdict == "unknown"


def whole(count: int | None, *rows: Program) -> Reading:
    """A machine whose own count of kills is *count*."""
    return replace(machine(*rows), kills=count)


def unit(name: str, kills: int | None = 0, folder: int = 1) -> Program:
    """A service. Started again, it has another folder, and its count begins at zero."""
    return Program(
        key=f"unit:/system.slice/{name}.service:{folder}", name=name, kind="system service",
        cores=0.0, ram=0, path=f"/system.slice/{name}.service", kills=kills,
    )


OLLAMA_BACK = "a program for lack of RAM: probably ollama.service, which has restarted"


def test_a_kill_whose_service_was_started_again_is_still_told() -> None:
    """systemd stops the service and starts it under a new folder, which counts from zero."""
    checks = MachineWarnings(clock=lambda: 0.0)
    assert said(checks.check(whole(4, unit("ollama"))), "killed").verdict == "ok"
    check = said(checks.check(whole(5, unit("ollama", folder=2))), "killed")
    assert check.verdict == "warn" and OLLAMA_BACK in check.text
    assert said(checks.check(whole(5, unit("ollama", folder=2))), "killed").events == 1


@pytest.mark.parametrize("still_there", [False, True])
def test_the_service_is_named_when_it_comes_back_later(still_there: bool) -> None:
    """Ollama's unit waits three seconds, and to stop it may take a moment, too."""
    now = [0.0]
    checks = MachineWarnings(clock=lambda: now[0])
    checks.check(whole(0, unit("ollama"), unit("x")))
    if still_there:
        checks.check(whole(1, unit("ollama"), unit("x")))
        now[0] = 2.0
    first = said(checks.check(whole(1, unit("x"))), "killed")
    assert first.text == "The system ended a program for lack of RAM."
    now[0] = 6.0
    later = said(checks.check(whole(1, unit("x"), unit("ollama", folder=2))), "killed")
    assert OLLAMA_BACK in later.text and later.events == 1


def test_a_service_that_had_been_stopped_before_the_kill_is_not_named() -> None:
    checks = MachineWarnings(clock=lambda: 0.0)
    checks.check(whole(0, unit("backup"), unit("x")))
    checks.check(whole(0, unit("x")))
    checks.check(whole(1, unit("x")))
    later = said(checks.check(whole(1, unit("x"), unit("backup", folder=2))), "killed")
    assert later.text == "The system ended a program for lack of RAM."


def test_a_service_restarted_long_after_the_kill_is_not_named() -> None:
    now = [0.0]
    checks = MachineWarnings(clock=lambda: now[0])
    checks.check(whole(0, unit("tab"), unit("nginx")))
    checks.check(whole(1, unit("nginx")))
    now[0] = 400.0
    later = said(checks.check(whole(1, unit("nginx", folder=2))), "killed")
    assert later.text == "The system ended a program for lack of RAM."


def test_a_kill_is_told_once_when_the_machines_count_is_missing_for_a_moment() -> None:
    checks = MachineWarnings(clock=lambda: 0.0)
    for ever, own in ((4, 0), (None, 1), (5, 1)):
        found = checks.check(whole(ever, unit("a", kills=own)))
    assert said(found, "killed").key == "killed:/system.slice/a.service"


def test_the_same_reading_seen_twice_counts_once() -> None:
    """While a slow reading runs, the screen is drawn again from the last one."""
    checks = MachineWarnings(clock=lambda: 0.0)
    checks.check(whole(0, unit("a")))
    early = whole(0, unit("a", kills=1))  # the unit's count is ahead of the machine's
    checks.check(early)
    checks.check(early)
    told = [c for c in checks.check(whole(1, unit("a", kills=1))) if c.key.startswith("killed")]
    assert [(c.key, c.events) for c in told] == [("killed:/system.slice/a.service", 1)]


def test_two_kills_that_the_machine_counts_later_are_two() -> None:
    checks = MachineWarnings(clock=lambda: 0.0)
    for ever, own in ((0, 0), (0, 1), (1, 2), (2, 2)):
        found = checks.check(whole(ever, unit("a", kills=own)))
    told = [c for c in found if c.key.startswith("killed")]
    assert [c.events for c in told] == [2]


def test_a_kill_between_two_looks_at_the_kernel_is_told_once() -> None:
    """The unit's count already has it, the machine's count only at the next reading."""
    checks = MachineWarnings(clock=lambda: 0.0)
    checks.check(whole(0, program("a", kills=0)))
    checks.check(whole(0, program("a", kills=1)))
    check = said(checks.check(whole(1, program("a", kills=1))), "killed")
    assert check.key == "killed:/a" and check.events == 1
    # And one more kill is still seen after that.
    checks.check(whole(2, program("a", kills=1)))
    assert len([c for c in checks.check(whole(2, program("a", kills=1)))
                if c.key.startswith("killed")]) == 2


def test_an_unread_count_does_not_swallow_a_later_kill() -> None:
    now = [0.0]
    checks = MachineWarnings(clock=lambda: now[0])
    checks.check(whole(0, program("a", kills=0)))
    checks.check(whole(1, program("a", kills=None)))
    checks.check(whole(1, program("a", kills=1)))
    now[0] = 5.0
    checks.check(whole(1, program("a", kills=1)))
    now[0] = 702.0
    assert said(checks.check(whole(2, program("a", kills=1))), "killed").verdict == "warn"


def test_a_count_that_can_not_be_read_once_brings_no_old_kills_back() -> None:
    checks = MachineWarnings(clock=lambda: 0.0)
    checks.check(whole(3, program("a", kills=3)))
    checks.check(whole(3, program("a", kills=None)))
    assert said(checks.check(whole(3, program("a", kills=3))), "killed").verdict == "ok"


def test_a_kill_is_not_told_twice_when_its_unit_explains_it() -> None:
    checks = MachineWarnings()
    checks.check(whole(0, program("a", kills=0)))
    found = checks.check(whole(1, program("a", kills=1)))
    assert "in a (app)" in said(found, "killed").text


def test_a_single_look_does_not_say_all_is_well_after_a_restart() -> None:
    check = said(MachineWarnings(once=True).check(whole(2, program("a", kills=0))), "killed")
    assert check.verdict == "warn"
    assert "2 programs for lack of RAM since this machine started" in check.text
    fine = said(MachineWarnings(once=True).check(whole(0, program("a", kills=0))), "killed")
    assert fine.verdict == "ok"


def test_kills_in_one_place_add_up() -> None:
    checks = MachineWarnings(clock=lambda: 0.0)
    checks.check(whole(0, program("a", kills=0)))
    for count, words in ((1, "a program in"), (3, "3 programs in")):
        check = said(checks.check(whole(count, program("a", kills=count))), "killed")
        assert words in check.text and check.events == count


# 4. Another program holds the card ------------------------------------------

LEDGER = {
    "total_bytes": 32 * GB, "safety_margin_bytes": 3 * GB, "allocated_bytes": 16 * GB,
    "reserved_bytes": 0, "available_bytes": 10 * GB,  # so 3 GB is the reserve
}


def on_card(at: float, *rows: tuple[str, float, str | None]) -> dict[str, Any]:
    return {"gpu_collected_at": at, "gpu_processes": [
        {"pid": 7 + i, "name": name, "vram_mb": int(held * 1024), "role": role}
        for i, (name, held, role) in enumerate(rows)
    ]}


def look(
    checks: MachineWarnings, at: float, used: float, *rows: Any, ledger: Any = LEDGER,
) -> Check:
    answer = status(model(16, 16), used=used)
    return said(checks.check(machine(), answer, on_card(at, *rows), ledger), "card")


def test_two_high_readings_in_a_row_name_the_program() -> None:
    checks = MachineWarnings()
    rows = ("llama-server", 16.5, "runner"), ("trainer", 6.0, None)
    assert look(checks, 1, 24.0, *rows).verdict == "ok"
    assert look(checks, 1, 24.0, *rows).verdict == "ok"  # the same reading, seen again
    check = look(checks, 2, 24.0, *rows)
    assert (check.verdict, check.key) == ("warn", "card:trainer")
    assert "trainer (PID 8) holds 6.0 GB" in check.text
    assert "reserve for them is 3.0 GB" in check.text
    assert look(checks, 3, 19.5, *rows[:1]).verdict == "ok"
    assert look(checks, 4, 24.0, *rows).verdict == "ok"  # and it takes two again


def test_a_model_that_is_loading_is_ollamas() -> None:
    """The card fills before Ollama lists the model, but its runner is known by then."""
    checks = MachineWarnings()
    rows = ("llama-server", 16.5, "runner"), ("llama-server", 8.0, "runner")
    for at in (1, 2, 3):
        assert look(checks, at, 25.0, *rows).verdict == "ok"


def test_the_reserve_covers_the_desktop() -> None:
    checks = MachineWarnings()
    for at in (1, 2, 3):
        assert look(checks, at, 19.9, ("llama-server", 16.0, "runner")).verdict == "ok"
    for at in (4, 5):
        check = look(checks, at, 20.5, ("llama-server", 16.0, "runner"))
    assert check.verdict == "warn" and "Programs outside Ollama hold 4.5 GB" in check.text


def test_the_warning_ends_with_the_program_and_not_with_the_list() -> None:
    checks = MachineWarnings()
    rows = ("llama-server", 16.5, "runner"), ("trainer", 6.0, None)
    look(checks, 1, 24.0, *rows)
    assert look(checks, 2, 24.0, *rows).verdict == "warn"
    assert look(checks, 2, 16.6, *rows).verdict == "ok"  # the same list, but the card is free
    assert look(checks, 2, 24.0, *rows).verdict == "ok"  # and it starts to count again


def test_an_unreadable_card_starts_the_count_again() -> None:
    checks = MachineWarnings()
    look(checks, 1, 24.0, ("trainer", 6.0, None))
    checks.check(machine(), status(used=None), on_card(2), LEDGER)
    assert look(checks, 3, 24.0, ("trainer", 6.0, None)).verdict == "ok"
    assert look(checks, 4, 24.0, ("trainer", 6.0, None)).verdict == "warn"


def test_a_runner_that_ended_is_not_blamed() -> None:
    """The list still has its row, but no role any more."""
    rows = ("llama-server", 18.0, None), ("trainer", 4.5, None)
    check = look(MachineWarnings(once=True), 1, 21.0, *rows)
    assert check.verdict == "warn" and "trainer (PID 8) holds 4.5 GB" in check.text


def test_a_program_that_ended_since_the_list_was_made_is_not_named() -> None:
    listed = on_card(1, ("gone", 6.0, None))
    listed["gpu_processes"][0].update(pid=10**8, start_ticks=5)
    checks = MachineWarnings(once=True).check(
        machine(), status(model(16, 16), used=24.0), listed, LEDGER,
    )
    assert "gone" not in said(checks, "card").text


def test_a_small_stranger_is_not_the_culprit() -> None:
    check = look(MachineWarnings(once=True), 1, 24.0, ("clock", 0.2, None))
    assert check.verdict == "warn" and "clock" not in check.text


def test_the_name_of_a_stranger_is_cleaned() -> None:
    check = look(MachineWarnings(once=True), 1, 24.0, ("x\x1b[31m", 6.0, None))
    assert "\x1b" not in check.text and "\x1b" not in check.key


def test_no_card_and_no_reserve() -> None:
    bare = MachineWarnings().check(machine(), status(gpu_state="unmonitored"), {}, {})
    assert said(bare, "card").verdict == "ok"
    none_kept = {**LEDGER, "available_bytes": 13 * GB}
    check = look(MachineWarnings(once=True), 1, 18.0, ("trainer", 2.0, None), ledger=none_kept)
    assert check.verdict == "warn" and "reserve for them is 0.0 GB" in check.text


def test_checks_of_another_machine_say_so_and_give_no_pid() -> None:
    listed = {**on_card(1, ("trainer", 6.0, None)), "machine": "another"}
    answer = status(model(19.5, 15.4), used=24.0)
    checks = MachineWarnings(once=True).check(machine(), answer, listed, LEDGER)
    for kind in ("model-in-ram", "card"):
        assert said(checks, kind).text.startswith("On the broker's machine: ")
    assert "PID" not in said(checks, "card").text
    assert "broker" not in said(checks, "ram-short").text


def test_a_rival_uses_at_least_a_whole_core() -> None:
    rows = program("qwen3.8:27b", 19.0, kind="model"), program("claude", 0.9)
    check = said(
        MachineWarnings().check(machine(*rows, cores=20.0), status(model(19.5, 15.4))),
        "model-in-ram",
    )
    assert "claude" not in check.text


def test_the_pressure_is_the_share_of_the_last_minute() -> None:
    text = (
        "some avg10=1.00 avg60=12.50 avg300=3.00 total=1\n"
        "full avg10=4.00 avg60=5.00 avg300=6.00 total=1\n"
    )
    with patch.object(warnings.Path, "read_text", return_value=text):
        assert warnings.memory_pressure() == 12.5
    with patch.object(warnings.Path, "read_text", side_effect=OSError):
        assert warnings.memory_pressure() is None


def test_a_full_ledger_keeps_the_last_known_reserve() -> None:
    full = {**LEDGER, "allocated_bytes": 30 * GB, "available_bytes": 0}
    unknown = look(MachineWarnings(), 1, 24.0, ("trainer", 6.0, None), ledger=full)
    assert unknown.verdict == "unknown"
    checks = MachineWarnings()
    look(checks, 1, 24.0, ("trainer", 6.0, None))
    assert look(checks, 2, 24.0, ("trainer", 6.0, None), ledger=full).verdict == "warn"


def test_a_single_look_does_not_wait_for_a_second() -> None:
    check = look(MachineWarnings(once=True), 1, 24.0, ("trainer", 6.0, None))
    assert check.verdict == "warn"


@pytest.mark.parametrize(("used", "processes"), [
    (None, on_card(1)), (24.0, {}), (24.0, {"gpu_collected_at": None}),
])
def test_no_reading_of_the_card_is_not_fine(used: float | None, processes: Any) -> None:
    checks = MachineWarnings().check(machine(), status(used=used), processes, LEDGER)
    assert said(checks, "card").verdict == "unknown"


def test_the_checks_survive_odd_answers() -> None:
    odd = {"loaded_models": [{}, {"name": None, "size_bytes": "x", "size_vram": True}], "gpu": None}
    checks = MachineWarnings().check(machine(), odd, {"gpu_processes": [{}]}, {"total_bytes": "x"})
    assert {check.verdict for check in checks} <= {"ok", "unknown"}


def test_a_name_can_not_bring_terminal_codes_along() -> None:
    answer = status(model(19.5, 0, name="x\x1b[31m"))
    assert "\x1b" not in said(MachineWarnings().check(machine(), answer), "model-in-ram").text


def test_a_row_is_shown_with_its_kind_of_figure() -> None:
    from bastion.programs import cells

    one = Process(4711, "llama-server", 1, 0.0, 0.0, 0, "")
    row = program("qwen3.8:27b", 9.6, 4.1, card=int(15.4 * GB), cpu_seconds=4320.0,
                  processes=[one], ollamas_figure=True)
    assert cells(row) == ("qwen3.8:27b", "PID 4711", "9.6", "4.1 GB*", "15.4 GB", "1 h 12 min")
    first = Program(key="x", name="claude", kind="app", processes=[one, one], ram=0)
    assert cells(first) == ("claude", "2", "-", "0.0 GB", "-", "-")
