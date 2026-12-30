"""A request the broker can't use gets an answer that says why, over a real socket.

Not a bare "Internal Server Error" with a traceback in the log, which sends a
developer looking for a fault in the broker and makes the SDKs try again. And a
request spelled another way than the broker reads it must not get round what it does.
"""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import bastion.server as server
from bastion.a2a import A2AHandler
from bastion.models import A2AConfig, BrokerConfig, ComplexityRoutingConfig
from tests.real_sockets import Answer, broker, call, stand_in

REPO = Path(__file__).resolve().parents[1]
LONG = "m" * 300


def _ok(_request: object) -> Answer:
    return Answer(body=b'{"done":true}')


def _error(body: bytes) -> str:
    error = json.loads(body)["error"]
    return error["message"] if isinstance(error, dict) else error


# ── Fields of the wrong type ────────────────────────────────────────────


@pytest.mark.parametrize("path", [
    "/api/generate", "/api/chat", "/api/embed", "/v1/completions", "/v1/embeddings",
])
@pytest.mark.parametrize(("field", "value"), [
    ("model", 5), ("model", ["a"]), ("model", {"a": 1}), ("model", False),
    ("options", []), ("options", "x"), ("options", 3),
])
async def test_a_wrongly_typed_field_is_named_in_a_400(
    path: str, field: str, value: object,
) -> None:
    body = json.dumps({"model": "m:1b", "prompt": "hi", "input": "hi", field: value}).encode()
    async with stand_in(_ok) as ollama, broker(ollama.port) as port:
        reply = await call(port, "POST", path, body)
        assert ollama.requests == []
    assert reply.status == 400, reply.body
    assert field in _error(reply.body)


@pytest.mark.parametrize("body", [
    b'{"model":"m:1b","options":null}', b'{"model":"m:1b"}',
    '{"model":"hf.co/someone/模型-GGUF:Q4_K_M"}'.encode(),
])
async def test_an_empty_options_field_and_a_long_name_are_fine(body: bytes) -> None:
    async with stand_in(_ok) as ollama, broker(ollama.port) as port:
        assert (await call(port, "POST", "/api/generate", body)).status == 200


# ── The same field in another case ──────────────────────────────────────


@pytest.mark.parametrize(("field", "plain", "value"), [
    ("MODEL", "model", "big:20b"), ("Model", "model", "big:20b"),
    ("Options", "options", {"num_ctx": 8}), ("option\u017f", "options", {"num_ctx": 8}),
    ("KEEP_ALIVE", "keep_alive", 5), ("\u212aeep_alive", "keep_alive", 5),
    ("Stream", "stream", False), ("Prompt", "prompt", "hi"),
])
async def test_a_field_in_another_case_is_the_field_the_broker_acts_on(
    field: str, plain: str, value: object,
) -> None:
    """Ollama takes any case, and the last one wins. So the broker must not overlook one."""
    body = json.dumps({"model": "small:1b", field: value}, ensure_ascii=False)
    async with stand_in(_ok) as ollama, broker(ollama.port) as port:
        reply = await call(port, "POST", "/api/generate", body.encode())
        assert reply.status == 200
        sent = json.loads(ollama.requests[0].body)
    assert field not in sent
    if plain == "options":
        assert sent["options"]["num_ctx"] == 8
    else:
        assert sent[plain] == value


# ── Names that would write into the log ─────────────────────────────────


@pytest.mark.parametrize("path", ["/api/generate", "/v1/completions"])
@pytest.mark.parametrize("name", [
    "small:1b\n03:00:00 [ERROR] bastion.health: FAKE", "small\r:1b", "a\x1b[2Jb", "a\u2028b", LONG,
])
async def test_a_model_name_that_is_no_name_is_refused(path: str, name: str) -> None:
    body = json.dumps({"model": name, "prompt": "hi"}).encode()
    async with stand_in(_ok) as ollama, broker(ollama.port) as port:
        reply = await call(port, "POST", path, body)
        assert ollama.requests == []
    assert reply.status == 400
    assert "model" in _error(reply.body)


def _free_port() -> int:
    with socket.socket() as found:
        found.bind(("127.0.0.1", 0))
        return found.getsockname()[1]


@pytest.fixture
def running_broker(tmp_path: Path) -> Iterator[tuple[int, Path]]:
    """``python -m bastion`` itself, without an Ollama: its port and its log."""
    port, log = _free_port(), tmp_path / "broker.log"
    config = tmp_path / "broker.yaml"
    config.write_text(f"ollama:\n  port: {_free_port()}\nserver:\n  port: {port}\n")
    env = os.environ | {
        "PYTHONPATH": str(REPO / "src"),
        "BASTION_DATA_DIR": str(tmp_path), "BASTION_CONFIG_DIR": str(tmp_path),
    }
    with log.open("w") as out:
        process = subprocess.Popen(
            [sys.executable, "-m", "bastion", "--config", str(config)],
            stdout=out, stderr=out, env=env, cwd=tmp_path,
        )
        try:
            for _ in range(150):
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/broker/livez", timeout=1)
                    break
                except OSError:
                    assert process.poll() is None, log.read_text()
                    time.sleep(0.2)
            yield port, log
        finally:
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()


def test_a_client_cannot_write_a_line_into_the_log(running_broker: tuple[int, Path]) -> None:
    port, log = running_broker
    fake = "me\n03:00:00 [ERROR] bastion.health: FAKE\x1b[31m\u2028more"
    body = json.dumps({"client_id": fake, "model_sequence": ["m:1b"]}).encode()
    request = urllib.request.Request(f"http://127.0.0.1:{port}/broker/intent", data=body)
    assert urllib.request.urlopen(request, timeout=10).status == 200
    lines = log.read_text().split("\n")
    [line] = [line for line in lines if "FAKE" in line]
    assert "Intent registered" in line
    assert "me\\n03:00:00" in line
    assert "\x1b" not in line and "\u2028" not in line


def test_a_client_cannot_fill_the_log(running_broker: tuple[int, Path]) -> None:
    port, log = running_broker
    before = log.stat().st_size
    long = "m" * 1_000_000
    for path, body in [
        ("/broker/intent", {"client_id": long, "model_sequence": ["m:1b"]}),
        ("/broker/intent", {"model_sequence": [long]}),
        ("/broker/intent", {"model_sequence": ["m:1b"] * 100_000}),
    ]:
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(),
        )
        assert urllib.request.urlopen(request, timeout=10).status == 200
    added = log.read_text()[before:]
    assert added.count("Intent registered") == 3
    assert "(1000000 characters)" in added
    assert len(added) < 20_000


def test_the_brokers_own_line_breaks_and_tracebacks_stay() -> None:
    import logging

    from bastion.__main__ import _LineFormatter

    formatter = _LineFormatter("%(message)s")

    def written(msg: str, *args: Any, exc_info: Any = None) -> str:
        return formatter.format(logging.LogRecord("x", 40, "f", 1, msg, args, exc_info))

    assert written("== BANNER ==\n%s, %d, %.1f", "why\nnot", 3, 0.5) == (
        "== BANNER ==\nwhy\\nnot, 3, 0.5"
    )
    assert written("%(a)s", {"a": "x\ny"}) == "x\\ny"
    assert written("no values\nhere") == "no values\\nhere"
    try:
        raise ValueError("a\nb")
    except ValueError:
        text = written("%s", "broke\n", exc_info=sys.exc_info())
    assert text.startswith("broke\\n\nTraceback (most recent call last):\n")


# ── Bodies on /broker and /a2a ──────────────────────────────────────────

ROUTES = [
    "/broker/preload", "/broker/unload", "/broker/intent", "/broker/swap-brake",
    "/a2a/tasks", "/a2a/leases/abc/heartbeat",
]


@pytest.fixture(params=[server.create_app, server.create_admin_app])
async def admin(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Either app that serves these routes, with something behind each of them."""
    config = BrokerConfig(a2a=A2AConfig(enabled=True))
    config.proxy.max_request_body_bytes = 2000
    handler = A2AHandler(config, AsyncMock(), MagicMock(), MagicMock())
    monkeypatch.setattr(server, "_a2a_handler", handler)
    monkeypatch.setattr(server, "_scheduler", MagicMock())
    monkeypatch.setattr(server, "_active_intents", {})
    monkeypatch.setattr(server, "_resolved_intents", {})
    return lambda port: broker(port, config, request.param)


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(("body", "status"), [
    (b"{'model': 'm'}", 400), (b"", 400), (b"[1]", 400), (b'"text"', 400), (b"5", 400),
    (b"null", 400), (b"\xff\xfe", 400), (b"[" * 1500, 400),
    (b'{"model":"\\ud800"}', 400), (b'{"model":"\xed\xa0\x80"}', 400), (b'{"\\udfff":1}', 400),
    (b'{"model":"' + b"m" * 3000 + b'"}', 413),
], ids=[
    "quotes", "empty", "list", "text", "number", "null", "not utf-8", "deep",
    "half a pair", "half a pair in bytes", "half a pair in a name", "large",
])
async def test_an_unusable_body_is_the_clients_mistake(
    admin: Any, route: str, body: bytes, status: int,
) -> None:
    async with stand_in(_ok) as ollama, admin(ollama.port) as port:
        reply = await call(port, "POST", route, body)
    assert reply.status == status, reply.body
    assert _error(reply.body)


@pytest.mark.parametrize("field", [
    b'"client_id":"\\ud800"', b'"created_at":NaN', b'"created_at":1e999',
])
async def test_an_intent_no_answer_can_hold_does_not_break_the_list_for_everyone(
    admin: Any, field: bytes,
) -> None:
    async with stand_in(_ok) as ollama, admin(ollama.port) as port:
        reply = await call(
            port, "POST", "/broker/intent", b'{"model_sequence":["m:1b"],%s}' % field,
        )
        listed = await call(port, "GET", "/broker/intents")
    assert listed.status == 200
    assert reply.status == 400, reply.body


async def test_text_outside_ascii_is_still_text(admin: Any) -> None:
    body = json.dumps({"client_id": "\U0001f600 é 模型", "model_sequence": ["m:1b"]})
    async with stand_in(_ok) as ollama, admin(ollama.port) as port:
        assert (await call(port, "POST", "/broker/intent", body.encode())).status == 200
        listed = await call(port, "GET", "/broker/intents")
    [intent] = json.loads(listed.body)["intents"].values()
    assert intent["client_id"] == "\U0001f600 é 模型"


async def test_a_body_over_the_limit_is_not_read_even_without_a_length(admin: Any) -> None:
    import asyncio

    async with stand_in(_ok) as ollama, admin(ollama.port) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(
                b"POST /a2a/tasks HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
            )
            for _ in range(5):  # and there it stops, without an end
                writer.write(b"3e8\r\n" + b"x" * 1000 + b"\r\n")
            answer = await asyncio.wait_for(reader.readline(), 10)
        finally:
            writer.close()  # the broker waits for open connections before it stops
    assert b" 413 " in answer


@pytest.mark.parametrize(("route", "body", "names"), [
    ("/broker/preload", {"model": 5}, "model"),
    ("/broker/unload", {"model": ["m"]}, "model"),
    ("/broker/preload", {"model": ""}, "model"),
    ("/broker/intent", {"model_sequence": 5}, "model_sequence"),
    ("/broker/intent", {"model_sequence": [{"a": 1}]}, "model_sequence.0"),
    ("/broker/swap-brake", {"ttl_s": "soon"}, "ttl_s"),
    ("/broker/swap-brake", {"ttl_s": float("inf")}, "ttl_s"),
    ("/broker/swap-brake", {"release": True, "ttl_s": float("nan")}, "ttl_s"),
    ("/a2a/tasks", {"skill_id": ["infer"]}, "skill_id"),
    ("/a2a/tasks", {"skill_id": 5}, "skill_id"),
    ("/a2a/tasks", {"skill_id": "infer", "contextId": 5}, "contextId"),
    ("/a2a/tasks", {"skill_id": "infer", "input_params": [1]}, "input_params"),
    ("/a2a/tasks", {"parts": "text"}, "parts"),
    ("/a2a/tasks", {"parts": ["text"]}, "parts"),
    ("/a2a/tasks", {"parts": [{"kind": "data", "data": "x"}]}, "data"),
    ("/a2a/tasks", {"parts": [{"kind": "data", "data": {"skill_id": 5}}]}, "skill_id"),
])
async def test_a_field_of_the_wrong_type_is_named(
    admin: Any, route: str, body: dict[str, Any], names: str,
) -> None:
    async with stand_in(_ok) as ollama, admin(ollama.port) as port:
        reply = await call(port, "POST", route, json.dumps(body).encode())
    assert reply.status == 400, reply.body
    assert names in _error(reply.body)


@pytest.mark.parametrize(("route", "body", "names"), [
    ("/broker/preload", {"model": LONG}, "model"),
    ("/broker/unload", {"model": "a\nb"}, "model"),
    ("/a2a/tasks", {"skill_id": LONG}, "skill_id"),
    ("/a2a/tasks", {"skill_id": "infer", "contextId": LONG}, "contextId"),
    ("/a2a/tasks", {"skill_id": "infer", "input_params": {"model": LONG}}, "model"),
    ("/a2a/tasks", {"skill_id": "infer", "params": {"model": LONG}}, "model"),
    ("/a2a/tasks", {"parts": [
        {"kind": "data", "data": {"skill_id": "infer", "params": {"model": LONG}}},
    ]}, "model"),
])
async def test_a_name_that_is_no_name_is_refused_on_every_route(
    admin: Any, route: str, body: dict[str, Any], names: str,
) -> None:
    """A task's names go into the audit file, whatever the log does with them."""
    async with stand_in(_ok) as ollama, admin(ollama.port) as port:
        reply = await call(port, "POST", route, json.dumps(body).encode())
    assert reply.status == 400, reply.body
    assert f"{names} must be a name of at most 256" in _error(reply.body)


@pytest.mark.parametrize("message", [
    {"skill_id": "nope", "input_params": None, "params": None, "contextId": None},
    {"skill_id": None, "parts": None},
    {"parts": [{"kind": "text"}, {"kind": "data", "data": None}]},
    {"parts": [{"kind": "data", "data": {"skillId": "nope", "params": None}}]},
])
async def test_a_null_field_counts_as_left_out(admin: Any, message: dict[str, Any]) -> None:
    async with stand_in(_ok) as ollama, admin(ollama.port) as port:
        reply = await call(port, "POST", "/a2a/tasks", json.dumps(message).encode())
    assert reply.status == 201, reply.body


# ── A request marked complex ────────────────────────────────────────────


@pytest.mark.parametrize("path", ["/api/generate", "/v1/completions"])
async def test_a_request_marked_complex_is_told_which_setting_refuses_it(path: str) -> None:
    body, marked = b'{"model":"m:1b","prompt":"hi"}', [(b"X-Task-Complexity", b"complex")]
    async with stand_in(_ok) as ollama:
        async with broker(ollama.port) as port:
            reply = await call(port, "POST", path, body, marked)
        off = BrokerConfig(complexity_routing=ComplexityRoutingConfig(enabled=False))
        async with broker(ollama.port, off) as port:
            assert (await call(port, "POST", path, body, marked)).status == 200
    assert reply.status == 422
    assert "complexity_routing.enabled" in _error(reply.body)
    assert "Claude" not in _error(reply.body)


# ── No private codes where a user reads ─────────────────────────────────

# A section of a design document, a finding or work item, a date in brackets.
_CODES = re.compile(
    r"\bspec \d|, \d\.\d+\)|\(\d\.\d+\)|\bcall-\d|\b(?:SRV|NH-|WT-|[MSKRT])\d+\b"
    r"|\bConstraint #|\b20\d\d-\d\d\b"
)


def test_the_pattern_knows_the_codes() -> None:
    for code in ("(spec 5.6)", "(dual, 4.10)", "ADR-006 call-7", "(SRV2)", "2026-09"):
        assert _CODES.search(code), code


@pytest.mark.parametrize("factory", [server.create_app, server.create_admin_app])
@pytest.mark.filterwarnings("ignore:Duplicate Operation ID")
def test_the_api_page_carries_no_private_codes(factory: Any) -> None:
    text = json.dumps(factory(BrokerConfig()).openapi(), indent=1)
    assert [line for line in text.splitlines() if _CODES.search(line)] == []


def test_the_example_config_carries_no_private_codes() -> None:
    text = (REPO / "config" / "broker.example.yaml").read_text()
    # A published vulnerability is public, and so are its numbers.
    lines = [re.sub(r"CVE-[\d-]+", "", line) for line in text.splitlines()]
    assert [line for line in lines if _CODES.search(line)] == []
