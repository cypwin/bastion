"""The tests never reach a broker or an Ollama that runs on this machine."""

from __future__ import annotations

import socket

import httpx
import pytest


@pytest.mark.parametrize("port", [11434, 11435])
@pytest.mark.asyncio
async def test_a_forgotten_call_gets_the_answer_of_a_machine_without_ollama(port: int) -> None:
    try:
        live = socket.create_server(("127.0.0.1", port))
    except OSError:
        live = None  # something real listens there, which is the case this is about
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
            with pytest.raises(httpx.ConnectError):
                await client.get(f"http://127.0.0.1:{port}/api/tags")
        with pytest.raises(httpx.ConnectError):
            httpx.get(f"http://127.0.0.1:{port}/api/tags", trust_env=False, timeout=5)
    finally:
        if live is not None:
            live.close()


def test_other_ports_work() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        socket.create_connection(server.getsockname(), timeout=5).close()
