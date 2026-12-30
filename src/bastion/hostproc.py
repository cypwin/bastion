"""What the kernel says about a process, and which processes are Ollama's.

A name comes from ``/proc/PID/comm``: at most 15 letters, no arguments. psutil's
``name()`` completes a name of that length from the program's title, and a title often
holds arguments, sometimes a key. Names leave this machine over the port, so nothing here
reads a title, a command line or a path.
"""

from __future__ import annotations

import hashlib
import os
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

KERNEL_NAME_BYTES = 15
_LONGEST_NAME = 64
_LISTENING = "0A"  # a socket's state in /proc/net/tcp


def clean_name(raw: bytes | str, longest: int = _LONGEST_NAME) -> str:
    """*raw* as text that is safe to send and to print, 64 letters at most.

    A program can call itself anything. Terminal codes, letters that reverse the text
    and letters cut in half all become U+FFFD.
    """
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    return "".join(
        "\ufffd" if unicodedata.category(letter) in ("Zl", "Zp")
        or unicodedata.category(letter).startswith("C") else letter
        for letter in text[:longest]
    )


def kernel_name(pid: int) -> str | None:
    """The kernel's name for *pid*, or ``None`` when there is none to read."""
    try:
        with open(f"/proc/{pid}/comm", "rb") as comm:
            return clean_name(comm.read().removesuffix(b"\n"))
    except OSError:
        return None


def process_name(proc: Any) -> str:
    """The kernel's name for a ``psutil.Process``.

    Without ``/proc``, as on a Mac, psutil's name is cut where the kernel's ends, which
    takes off again what psutil may have added from the title.
    """
    name = kernel_name(proc.pid)
    if name is None:
        known = getattr(proc, "info", {}).get("name") or proc.name()
        name = clean_name(os.fsencode(known)[:KERNEL_NAME_BYTES])
    return name


def start_ticks(pid: int) -> int | None:
    """When *pid* started, as the kernel counts it: tells a process from a later one
    that was given the same number."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as stat:
            # The name is the second field, in brackets, and may hold brackets itself.
            return int(stat.read().rpartition(b")")[2].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def machine_fingerprint() -> str | None:
    """A code that two programs share only when both see the same processes.

    Made from this boot's id and the PID namespace, so it differs between machines,
    between containers, and after a reboot. ``None`` unless the kernel offers both.
    """
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        namespace = os.readlink("/proc/self/ns/pid")
    except OSError:
        return None
    return hashlib.sha256(f"{boot} {namespace}".encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Seen:
    """What :func:`ollama_roles` needs to know about one process."""

    pid: int
    name: str
    ppid: int | None = None
    uid: int | None = None


def listeners(port: int) -> dict[int, int]:
    """The sockets that listen on *port*, as inode to user id. Any program may read this."""
    found: dict[int, int] = {}
    for table in ("tcp", "tcp6"):
        try:
            lines = Path(f"/proc/net/{table}").read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            # slot, local address, remote address, state, queues, timer, retransmits,
            # uid, timeout, inode
            field = line.split()
            if len(field) > 9 and field[3] == _LISTENING and field[1].endswith(f":{port:04X}"):
                found[int(field[9])] = int(field[7])
    return found


def _holds_socket(pid: int, inodes: Iterable[int]) -> bool | None:
    """Whether *pid* has one of these sockets open; ``None`` for another user's process,
    which can't be asked."""
    wanted = {f"socket:[{inode}]" for inode in inodes}
    try:
        with os.scandir(f"/proc/{pid}/fd") as entries:
            for entry in entries:
                try:
                    if os.readlink(entry.path) in wanted:
                        return True
                except OSError:
                    continue
    except OSError:
        return None
    return False


def ollama_roles(
    seen: Iterable[Seen], port: int | None, answers: bool = True,
) -> dict[int, str]:
    """Which of these processes are the Ollama behind *port*: ``ollama`` and its ``runner`` s.

    This is the one place that decides whose a process is. The server is called exactly
    ``ollama``, belongs to the user who listens on the port, and has that socket open as
    far as we may look. Its children are runners. An empty answer means that nobody can
    say, never that Ollama is not running.

    Ollama in a container may listen where nothing shows on this machine. Then its name
    has to do, but only while Ollama *answers*: when it is down, the one program with that
    name is ``ollama run`` in a terminal, or somebody's own.
    """
    seen = list(seen)
    named = {one.pid: one for one in seen if one.name == "ollama"}
    # For some models Ollama starts itself again, so a runner may be called "ollama" too.
    servers = [one for one in named.values() if one.ppid not in named]
    sockets = listeners(port) if port is not None else {}
    if sockets:
        # Whoever has the socket open is the server, even below a wrapper script of the same
        # name. `ollama run` in a terminal has the name too, and often the user.
        holding = {
            one.pid: _holds_socket(one.pid, sockets)
            for one in named.values() if one.uid in sockets.values()
        }
        servers = [one for one in named.values() if holding.get(one.pid)] or [
            one for one in servers if one.pid in holding and holding[one.pid] is None
        ]
    elif not answers:
        return {}
    if len(servers) != 1:
        return {}
    server = servers[0].pid
    return {server: "ollama", **{one.pid: "runner" for one in seen if one.ppid == server}}
