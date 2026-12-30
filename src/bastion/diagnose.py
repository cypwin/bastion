"""``bastion diagnose``: what uses this machine right now, printed in a terminal.

    bastion diagnose          the busiest programs and the four warnings
    bastion diagnose 8123     the story of one process

It works with or without a running broker, and reads the machine itself. It does not load
the broker's config, because that asks the card and can wait for it.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from typing import Any

import httpx

from bastion.dashboard import _detect_admin_url, add_key_options, chosen_key
from bastion.dashboard.client import describe_failure
from bastion.hostproc import Seen, ollama_roles
from bastion.machine_warnings import MachineWarnings, memory_pressure
from bastion.process_story import lines, tell
from bastion.programs import (
    HEADINGS,
    REST,
    BrokerView,
    Program,
    ProgramReader,
    Reading,
    broker_view,
    cells,
    file_of_model,
    gb,
    scan_processes,
)

_BETWEEN_READINGS = 1.0  # seconds; a rate needs two readings
_MOST_CORES = 8
_MOST_RAM = 4
_WIDEST_NAME = 34
_MARKS = {"warn": "[!]", "ok": "[ok]", "unknown": "[?]"}


class _Broker:
    """The broker's answers, or why there are none."""

    def __init__(self, url: str, api_key: str | None) -> None:
        self.failure: str | None = None
        self.answers: dict[str, Any] = {}
        self.files: dict[str, str | None] = {}
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        admin = _detect_admin_url(url).rstrip("/")
        with httpx.Client(trust_env=False, timeout=5.0, headers=headers) as client:
            for route in ("status", "processes", "vram"):
                try:
                    answer = client.get(f"{admin}/broker/{route}")
                    answer.raise_for_status()
                    self.answers[route] = answer.json()
                except (httpx.HTTPError, ValueError) as exc:
                    self.failure = describe_failure(exc)[1]
                    if route == "status":
                        return  # nobody there, so don't wait for two more
            models = [model.get("name") for model in self._loaded()]
            if len(models) > 1:  # with one there is nothing to tell apart
                self.files = {name: self._file(client, url, name) for name in models if name}

    def _loaded(self) -> list[dict[str, Any]]:
        return self.answers.get("status", {}).get("loaded_models") or []

    @staticmethod
    def _file(client: httpx.Client, url: str, model: str) -> str | None:
        try:
            answer = client.post(f"{url.rstrip('/')}/api/show", json={"model": model})
            return file_of_model(answer.json())
        except (httpx.HTTPError, ValueError):
            return None

    def view(self) -> BrokerView:
        if self.answers:
            answers = self.answers
            return broker_view(answers.get("status"), answers.get("processes"), self.files)
        return _view_without_broker()


def _view_without_broker() -> BrokerView:
    """Ollama and its runners by the ports it usually has: BASTION's choice, then its own."""
    seen = [Seen(one.pid, one.name, one.ppid, _user(one.pid)) for one in scan_processes()]
    return BrokerView(roles=ollama_roles(seen, 11435) or ollama_roles(seen, 11434))


def _user(pid: int) -> int | None:
    try:
        return os.stat(f"/proc/{pid}").st_uid
    except OSError:
        return None


def _choose(programs: list[Program]) -> list[Program]:
    """The busiest, the largest, every model, and the rest that belongs to no program."""
    named = [one for one in programs if one.name != REST]
    largest = sorted(named, key=lambda one: one.ram or 0, reverse=True)[:_MOST_RAM]
    chosen = named[:_MOST_CORES]
    models = [one for one in named if one.kind == "model"]
    for one in largest + models:
        if all(one is not other for other in chosen):
            chosen.append(one)
    return chosen + [one for one in programs if one.name == REST]


def table(reading: Reading) -> list[str]:
    """The rows as aligned text, with the whole machine under them."""
    chosen = _choose(reading.programs)
    rows = [HEADINGS, *(cells(one) for one in chosen)]
    rows.append((
        "the whole machine", "",
        "-" if reading.cores is None else f"{reading.cores:.1f}",
        gb(reading.ram_total - reading.ram_available), "", "",
    ))
    rows = [(row[0][:_WIDEST_NAME], *row[1:]) for row in rows]
    # The star stands outside the column, so the figures line up.
    wide = [max(len(row[i].rstrip("*")) for row in rows) for i in range(len(HEADINGS))]
    out = []
    for row in rows:
        first, *others = row
        line = first.ljust(wide[0])
        for text, width in zip(others, wide[1:], strict=True):
            star = "*" if text.endswith("*") else " "
            line += "  " + text.rstrip("*").rjust(width) + star
        out.append(line.rstrip())
    if any(one.ollamas_figure for one in chosen):
        out.append("* Ollama's own figure")
    return out


def _report(url: str, api_key: str | None) -> list[str]:
    broker = _Broker(url, api_key)
    view = broker.view()
    reader = ProgramReader()
    reader.read(view)
    time.sleep(_BETWEEN_READINGS)
    reading = reader.read(view)
    checks = MachineWarnings(once=True).check(
        reading, broker.answers.get("status"), broker.answers.get("processes"),
        broker.answers.get("vram"), memory_pressure(),
    )
    out = [f"What uses this machine right now ({reading.threads} threads)", "", *table(reading), ""]
    if broker.failure:
        out += [f"The broker at {url} was not read: {broker.failure}.", ""]
    if view.elsewhere:
        out += ["The broker runs on another machine or in a container. This list is of the "
                "machine you are on.", ""]
    out += [f"{_MARKS[check.verdict]:<5}{check.text}" for check in checks]
    out += ["", "Programs ended by systemd-oomd are not in the kernel's count.",
            "The story of one process: bastion diagnose PID"]
    return out


def main(argv: list[str] | None = None) -> int:
    """Print the report, or the story of one process. Returns the exit code."""
    parser = argparse.ArgumentParser(
        prog="bastion diagnose",
        description="What uses the CPU and RAM of this machine right now, and why",
    )
    parser.add_argument("pid", nargs="?", type=int, help="tell the story of this process")
    parser.add_argument(
        "--url", default="http://localhost:11434",
        help="the broker's address (default: http://localhost:11434)",
    )
    add_key_options(parser)
    args = parser.parse_args(argv)

    if args.pid is not None:
        told = tell(args.pid)
        if told is None:
            print(f"There is no process {args.pid} to be seen from here.", file=sys.stderr)
            return 1
        print("\n".join(lines(told)))
        return 0
    print("\n".join(_report(args.url, chosen_key(parser, args))))
    return 0
