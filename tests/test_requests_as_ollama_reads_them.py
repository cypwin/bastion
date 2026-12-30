"""A program must get from the broker what Ollama itself would have given it.

A broker in its own process, a stand-in for Ollama that reads a request the way
Ollama does, and real clients, all over real sockets. The tests look at two things:
the answer the program gets, and what reached Ollama.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi import FastAPI

import bastion
from bastion.models import BrokerConfig, ProxyConfig, QueuedRequest
from bastion.proxy import OllamaProxy

CLIENT = Path(__file__).resolve().parents[1] / "clients" / "bastion-client"
MODEL = "small:1b"
WORDS = ["one ", "two ", "three"]
AGENT_TOKEN = "for-the-tests"
LIMIT_SECONDS = 1.5  # proxy.inference_timeout_seconds in these tests


class _Ollama(ThreadingHTTPServer):
    """Answers every model; a prompt ``wait 0.5`` is answered after that many seconds."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.asked: list[tuple[str, dict[str, Any]]] = []
        self.loaded: list[dict[str, Any]] = []


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _Ollama

    def log_message(self, *args: Any) -> None:
        """Say nothing: the test output is for the tests."""

    def do_GET(self) -> None:  # noqa: N802 - the base class names it
        models = self.server.loaded if self.path == "/api/ps" else []
        self._send(200, json.dumps({"models": models}).encode())

    def do_POST(self) -> None:  # noqa: N802 - the base class names it
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/show" or not (body.get("prompt") or body.get("messages")):
            return self._send(200, b"{}")
        self.server.asked.append((self.path, body))
        self.server.loaded = [{"name": MODEL, "size": 1 << 30, "size_vram": 1 << 30}]
        # A field that is null counts as left out, and an answer streams unless
        # the request says false.
        stream = body.get("stream")
        if stream not in (None, True, False):
            return self._send(400, json.dumps({"error": "stream is not a bool"}).encode())
        prompt = body.get("prompt") or ""
        if prompt.startswith("wait "):
            time.sleep(float(prompt.split()[1]))
        if stream is False:
            return self._send(200, self._line("".join(WORDS), done=True))
        lines = [self._line(word, done=False) for word in WORDS] + [self._line("", done=True)]
        return self._send(200, b"".join(lines), kind="application/x-ndjson")

    def _line(self, text: str, *, done: bool) -> bytes:
        words = (
            {"message": {"role": "assistant", "content": text}}
            if self.path == "/api/chat" else {"response": text}
        )
        return json.dumps({"model": MODEL, **words, "done": done}).encode() + b"\n"

    def _send(self, status: int, data: bytes, kind: str = "application/json") -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:  # nobody waited for this answer
            self.close_connection = True


@pytest.fixture(scope="module")
def pair(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[_Ollama, httpx.Client]]:
    """The stand-in, and a client of a broker that sees no card and no user settings."""
    folder = tmp_path_factory.mktemp("broker")
    ollama = _Ollama()
    threading.Thread(target=ollama.serve_forever, daemon=True).start()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    config = folder / "broker.yaml"
    config.write_text(yaml.safe_dump({
        "server": {"host": "127.0.0.1", "port": port},
        "ollama": {"host": "127.0.0.1", "port": ollama.server_address[1]},
        "gpu": {"total_vram_gb": 24.0, "headroom_gb": 2.0},
        "models": {MODEL: {"vram_gb": 1.0}},
        "proxy": {"inference_timeout_seconds": LIMIT_SECONDS},
        "a2a": {"enabled": True, "tokens": [AGENT_TOKEN]},
    }))
    tools = folder / "no-tools"
    tools.mkdir()
    env = {
        "PATH": str(tools), "HOME": str(folder), "XDG_DATA_HOME": str(folder / "data"),
        "XDG_CONFIG_HOME": str(folder / "config"),
        "PYTHONPATH": str(Path(bastion.__file__).resolve().parents[1]),
    }
    log = folder / "broker.log"
    with log.open("wb") as out:
        process = subprocess.Popen(
            [sys.executable, "-m", "bastion", "--config", str(config)],
            env=env, cwd=folder, stdout=out, stderr=subprocess.STDOUT,
        )
    client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30, trust_env=False)
    try:
        deadline = time.monotonic() + 40
        while not _up(client):
            if process.poll() is not None or time.monotonic() > deadline:
                raise AssertionError(f"no broker:{os.linesep}{log.read_text()[-3000:]}")
            time.sleep(0.05)
        # The first request waits some seconds in the queue, because a broker without a
        # card puts its first model swap off. No test should have to be that patient.
        first = client.post("/api/generate", json={"model": MODEL, "prompt": "count"})
        assert first.status_code == 200, first.text
        yield ollama, client
    finally:
        client.close()
        process.terminate()
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        ollama.shutdown()
        ollama.server_close()


def _up(client: httpx.Client) -> bool:
    try:
        return client.get("/broker/livez").status_code == 200
    except httpx.TransportError:
        return False


@pytest.fixture
def ollama(pair: tuple[_Ollama, httpx.Client]) -> _Ollama:
    pair[0].asked.clear()
    return pair[0]


@pytest.fixture
def client(pair: tuple[_Ollama, httpx.Client]) -> httpx.Client:
    return pair[1]


# ── "stream": null ──────────────────────────────────────────────────────

NATIVE = [
    ("/api/generate", {"prompt": "count"}),
    ("/api/chat", {"messages": [{"role": "user", "content": "count"}]}),
]


def _words(line: dict[str, Any]) -> str:
    return line["message"]["content"] if "message" in line else line["response"]


@pytest.mark.parametrize(("path", "body"), NATIVE, ids=["generate", "chat"])
@pytest.mark.parametrize("said", [{}, {"stream": None}, {"stream": True}], ids=str)
def test_an_answer_streams_unless_the_request_says_false(
    ollama: _Ollama, client: httpx.Client, path: str, body: dict[str, Any], said: dict[str, Any],
) -> None:
    """Clients that write out every field send null for one that is not set."""
    answer = client.post(path, json={"model": MODEL, **body, **said})
    assert answer.status_code == 200
    lines = [json.loads(line) for line in answer.text.splitlines()]
    assert "".join(map(_words, lines)) == "".join(WORDS), answer.text
    assert [line["done"] for line in lines] == [False, False, False, True]
    assert client.get("/broker/recent").json()[0]["streaming"] is True


@pytest.mark.parametrize(("path", "body"), NATIVE, ids=["generate", "chat"])
def test_false_still_gets_one_object(
    ollama: _Ollama, client: httpx.Client, path: str, body: dict[str, Any],
) -> None:
    answer = client.post(path, json={"model": MODEL, **body, "stream": False})
    assert (answer.status_code, _words(answer.json())) == (200, "".join(WORDS))
    assert client.get("/broker/recent").json()[0]["streaming"] is False


def test_a_stream_field_ollama_refuses_keeps_its_400(
    ollama: _Ollama, client: httpx.Client,
) -> None:
    answer = client.post(
        "/api/generate", json={"model": MODEL, "prompt": "count", "stream": "no"},
    )
    assert (answer.status_code, answer.json()) == (400, {"error": "stream is not a bool"})


def test_an_agents_null_counts_as_left_out(ollama: _Ollama, client: httpx.Client) -> None:
    headers = {"Authorization": f"Bearer {AGENT_TOKEN}"}
    task = client.post("/a2a/tasks", headers=headers, json={
        "skill_id": "infer", "params": {"model": MODEL, "prompt": "count", "stream": None},
    }).json()
    deadline = time.monotonic() + 10
    while task["status"]["state"] not in ("completed", "failed"):
        assert time.monotonic() < deadline, task
        time.sleep(0.02)
        task = client.get(f"/a2a/tasks/{task['id']}", headers=headers).json()
    assert task["status"]["state"] == "completed", task
    assert task["artifacts"][0]["parts"][0]["text"] == "".join(WORDS)


# ── Pictures between words, on /v1/chat/completions ─────────────────────


def _picture(data: str) -> dict[str, Any]:
    return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}}


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def test_a_picture_keeps_its_place_among_the_words(
    ollama: _Ollama, client: httpx.Client,
) -> None:
    parts = [_text("Before:"), _picture("QUFB"), _text("After:"), _picture("QkJC")]
    answer = client.post("/v1/chat/completions", json={
        "model": MODEL, "messages": [{"role": "user", "content": parts}],
    })
    assert answer.status_code == 200
    ((path, sent),) = ollama.asked
    assert path == "/api/chat"
    assert sent["messages"] == [
        {"role": "user", "content": "Before:"},
        {"role": "user", "content": "", "images": ["QUFB"]},
        {"role": "user", "content": "After:"},
        {"role": "user", "content": "", "images": ["QkJC"]},
    ]


# ── A long answer is not asked for twice ────────────────────────────────


@pytest.fixture
def client_package(monkeypatch: pytest.MonkeyPatch) -> Any:
    """bastion-client from this checkout, without installing it."""
    monkeypatch.syspath_prepend(str(CLIENT))
    import bastion_client

    assert Path(bastion_client.__file__).is_relative_to(CLIENT)
    return bastion_client


def test_a_client_that_stops_waiting_does_not_ask_again(
    ollama: _Ollama, client: httpx.Client, client_package: Any,
) -> None:
    """The first request still runs, so a second one would only keep the card busier."""
    with (
        client_package.SyncBastionClient(
            base_url=str(client.base_url), timeout=0.3, retry_delay=0.01,
        ) as impatient,
        pytest.raises(httpx.ReadTimeout),
    ):
        impatient.infer(MODEL, "wait 0.8")
    time.sleep(1.0)
    assert [body["prompt"] for _, body in ollama.asked] == ["wait 0.8"]


def test_an_answer_over_the_brokers_limit_is_not_asked_for_again(
    ollama: _Ollama, client: httpx.Client, client_package: Any,
) -> None:
    """It ran for the whole limit, and the next one would take just as long."""
    prompt = f"wait {LIMIT_SECONDS + 0.5}"
    with (
        client_package.SyncBastionClient(
            base_url=str(client.base_url), retry_delay=0.01,
        ) as patient,
        pytest.raises(httpx.HTTPStatusError),
    ):
        patient.infer(MODEL, prompt)
    assert [body["prompt"] for _, body in ollama.asked] == [prompt]


@pytest.mark.asyncio
@pytest.mark.parametrize("swept", [False, True], ids=["waited too long", "swept"])
async def test_the_client_knows_the_brokers_word_for_never_ran(
    client_package: Any, swept: bool,
) -> None:
    """It goes by the words of the error, so the broker has to keep them."""
    async def enqueue(queued: QueuedRequest) -> tuple[asyncio.Event, Any, Any]:
        turn = asyncio.Event()
        if swept:
            turn.swept = True  # type: ignore[attr-defined]
            turn.set()
        return turn, lambda: None, lambda: None

    config = BrokerConfig(proxy=ProxyConfig(queue_timeout_seconds=0.05))
    proxy = OllamaProxy(config, enqueue_fn=enqueue)
    app = FastAPI()
    app.add_api_route(
        "/api/generate", proxy.handle_request, methods=["POST"], response_model=None,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://broker",
    ) as http:
        given_up = await http.post("/api/generate", json={"model": MODEL, "prompt": "hi"})
    assert given_up.status_code == 504
    assert not client_package.client._model_may_have_run(given_up), given_up.text


def test_the_client_waits_longer_than_the_broker_may_take(client_package: Any) -> None:
    broker = ProxyConfig()
    longest = (
        broker.queue_timeout_seconds
        + broker.connect_timeout_seconds
        + broker.inference_timeout_seconds
    )
    with client_package.SyncBastionClient() as client:
        assert client._async_client._client.timeout.read > longest
