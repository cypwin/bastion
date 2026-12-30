"""A name that a client chose must not break the dashboard, or the terminal it runs in.

Any local program, and any web page, can send a request with whatever model name it
likes. In a table cell Rich reads square brackets as markup, and a closing tag without
an opening one is an error that ends the dashboard. A terminal obeys control codes: they
can clear the screen, move the cursor, or fill the clipboard.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import os
import pty
import select
import struct
import subprocess
import sys
import termios
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from bastion.dashboard.client import error_text, plain
from tests.live_card import (
    Broker,
    Machine,
    card,
    environment,
    running_broker,
    screen_text,
)

NAME = "x[/x]"


@asynccontextmanager
async def _waiting(machine: Machine, broker: Broker, name: str) -> AsyncIterator[None]:
    """A request for *name* waits in the queue, because the card is too hot."""
    async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
        request = asyncio.create_task(client.post(
            f"{broker.url}/api/generate", json={"model": name, "prompt": "hi"},
            headers={"X-Agent-ID": "a[/x]"},
        ))
        for _ in range(100):
            if broker.status()["queue_by_model"]:
                break
            await asyncio.sleep(0.1)
        assert broker.status()["queue_by_model"] == {f"{name}:latest": 1}
        yield
        machine.heat(45)
        await request


@pytest.mark.asyncio
async def test_a_model_name_with_brackets_is_shown_and_breaks_nothing(tmp_path: Path) -> None:
    machine = Machine(tmp_path, card("NVIDIA GeForce RTX 3090", 24576, heat=95))
    with running_broker(machine) as broker:
        async with _waiting(machine, broker, NAME):
            for layout in ("compact", "standard", "full"):
                assert NAME in await screen_text(broker.url, layout), layout
        # Now it is in the history, which the full layout shows.
        assert broker.status()["queue_by_model"] == {}
        assert NAME in await screen_text(broker.url, "full")


def _what_the_terminal_gets(machine: Machine, url: str, layout: str, until: bytes) -> bytes:
    """Run the dashboard in a terminal of its own and return every byte it writes there."""
    ours, theirs = pty.openpty()
    fcntl.ioctl(theirs, termios.TIOCSWINSZ, struct.pack("HHHH", 60, 200, 0, 0))
    process = subprocess.Popen(
        [sys.executable, "-m", "bastion.dashboard", "--url", url, "--layout", layout,
         "--interval", "0.5", "--no-auto-fan"],
        stdin=theirs, stdout=theirs, stderr=theirs, cwd=machine.folder, start_new_session=True,
        env=environment(machine) | {"TERM": "xterm-256color", "LANG": "C.UTF-8"},
    )
    os.close(theirs)
    got = b""
    seen_at: float | None = None
    try:
        deadline = time.monotonic() + 30
        # A second more once the name is there, for the next refreshes.
        while time.monotonic() < min(deadline, (seen_at or deadline) + 1.0):
            if select.select([ours], [], [], 0.1)[0]:
                got += os.read(ours, 65536)
            if seen_at is None and until in got:
                seen_at = time.monotonic()
    finally:
        process.terminate()
        with contextlib.suppress(OSError):  # EIO: it has closed its side
            while select.select([ours], [], [], 5)[0] and os.read(ours, 65536):
                pass
        process.wait(timeout=10)
        os.close(ours)
    assert seen_at is not None, got[-2000:]
    return got


@pytest.mark.asyncio
async def test_no_control_code_from_a_name_reaches_the_terminal(tmp_path: Path) -> None:
    """The first two set the clipboard and reset the terminal, where it supports that.

    The broker refuses such a name. The dashboard cleans what it gets all the same,
    because it may talk to an older broker; the tests below hold that part.
    """
    codes = "\x1b]52;c;ZXZpbA==\x07\x1bcgone\x1b[2Jwiped\nnext\x9b2Jlast"
    machine = Machine(tmp_path, card("NVIDIA GeForce RTX 3090", 24576, heat=45))
    with running_broker(machine) as broker:
        async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
            answer = await client.post(
                f"{broker.url}/api/generate", json={"model": codes, "prompt": "hi"},
            )
        assert answer.status_code == 400
        got = await asyncio.to_thread(
            _what_the_terminal_gets, machine, broker.url, "full", b"WORKING"
        )
    for code in (b"\x1b]52", b"\x1bcgone", b"\x1b[2Jwiped", "\x9b".encode()):
        assert code not in got, code


def test_every_text_of_an_answer_is_cleaned_and_nothing_else_changes() -> None:
    answer = {"a\x1b[2J": [{"b": "one\ntwo\x9b\x7f"}, 3, None, True, 1.5], "ok": "llama3.1:8b ü"}
    assert plain(answer) == {
        "a\ufffd[2J": [{"b": "one\ufffdtwo\ufffd\ufffd"}, 3, None, True, 1.5],
        "ok": "llama3.1:8b ü",
    }


def test_the_reason_of_a_refusal_is_cleaned_too() -> None:
    """A refusal quotes the name that was asked for, and is shown as a notice."""
    request = httpx.Request("POST", "http://test/broker/unload")
    response = httpx.Response(404, json={"detail": "no model \x1bcgone"}, request=request)
    said = error_text(httpx.HTTPStatusError("", request=request, response=response))
    assert said == "no model \ufffdcgone (HTTP 404)"
