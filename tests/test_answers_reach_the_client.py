"""What Ollama answers reaches the client as Ollama sent it, status included.

Over real sockets, because each of these faults hid from a mocked client: a header
byte outside ASCII broke the request before it was sent, a failed download came
back as a success, and an answer without a body was taken for a dead Ollama.
"""

from __future__ import annotations

import asyncio
import json

import pytest

import bastion.server as server
from bastion.models import BrokerConfig, ProxyConfig
from tests.real_sockets import Answer, Request, broker, call, stand_in

MISSING = b'{"error":"pull model manifest: file does not exist"}'
GENERATE = b'{"model":"m:1b","prompt":"hi","stream":false}'


# ── A header with a byte outside ASCII ──────────────────────────────────


@pytest.mark.parametrize(("method", "target", "body"), [
    ("GET", "/api/tags", b""),
    ("POST", "/api/show", b'{"model":"m:1b"}'),
    ("POST", "/api/pull", b'{"model":"m:1b"}'),
    ("POST", "/api/blobs/sha256:" + "a" * 64, b"file"),
    ("POST", "/api/generate", GENERATE),
    ("POST", "/api/generate", b'{"model":"m:1b","prompt":"hi"}'),
])
async def test_an_accented_header_goes_through_as_it_came(
    method: str, target: str, body: bytes,
) -> None:
    async with stand_in(lambda _: Answer(body=b'{"done":true}')) as ollama, \
            broker(ollama.port) as port:
        reply = await call(port, method, target, body, [(b"Cookie", b"name=caf\xe9")])
        assert reply.status == 200, reply.body
        assert ollama.requests[0].values("cookie") == [b"name=caf\xe9"]


async def test_accented_headers_do_not_shut_the_broker_for_everyone() -> None:
    async with stand_in(lambda _: Answer(body=b'{"done":true}')) as ollama, \
            broker(ollama.port) as port:
        for _ in range(6):
            await call(port, "GET", "/api/version", headers=[(b"X-Title", b"caf\xe9")])
        reply = await call(port, "POST", "/api/generate", GENERATE)
        assert reply.status == 200, reply.body


async def test_a_header_sent_twice_arrives_twice() -> None:
    twice = [(b"X-Tag", b"one"), (b"X-Tag", b"two")]
    async with stand_in(lambda _: Answer()) as ollama, broker(ollama.port) as port:
        await call(port, "GET", "/api/version", headers=twice)
        assert ollama.requests[0].values("x-tag") == [b"one", b"two"]


async def test_an_error_that_is_not_about_ollama_does_not_count_against_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with stand_in(lambda _: Answer()) as ollama, broker(ollama.port) as port:
        proxy = server._proxy
        assert proxy is not None and proxy.circuit_breaker is not None

        def broken(_request: object) -> dict[bytes, bytes]:
            return {"x": "caf\u00e9"}  # type: ignore[dict-item]

        with monkeypatch.context() as patch:
            patch.setattr(proxy, "_forward_headers", broken)
            for _ in range(6):
                assert (await call(port, "GET", "/api/version")).status == 502
                assert (await call(port, "POST", "/api/generate", GENERATE)).status == 502
        assert proxy.circuit_breaker.state == "closed"


async def test_an_ollama_that_is_not_there_still_counts() -> None:
    async with stand_in(lambda _: Answer()) as ollama:
        gone = ollama.port
    async with broker(gone) as port:
        for _ in range(5):
            assert (await call(port, "GET", "/api/version")).status == 502
        assert server._proxy is not None and server._proxy.circuit_breaker is not None
        assert server._proxy.circuit_breaker.state == "open"


# ── A failed download or upload is not a success ────────────────────────


@pytest.mark.parametrize("target", ["/api/pull", "/api/push", "/api/create"])
@pytest.mark.parametrize("status", [400, 404, 500])
async def test_a_failed_transfer_keeps_its_status(target: str, status: int) -> None:
    async with stand_in(lambda _: Answer(status, MISSING)) as ollama, \
            broker(ollama.port) as port:
        reply = await call(port, "POST", target, b'{"model":"nope","stream":false}')
    assert (reply.status, reply.body) == (status, MISSING)
    assert reply.headers["content-type"] == "application/json; charset=utf-8"


async def test_failed_downloads_neither_shut_the_broker_nor_clear_its_failures() -> None:
    async with stand_in(lambda _: Answer(500, MISSING)) as ollama, \
            broker(ollama.port) as port:
        proxy = server._proxy
        assert proxy is not None and proxy.circuit_breaker is not None
        await proxy.circuit_breaker.record_failure()
        for _ in range(6):
            await call(port, "POST", "/api/pull", b'{"model":"nope","stream":false}')
        assert proxy.circuit_breaker.state == "closed"
        assert proxy.circuit_breaker._consecutive_failures == 1


async def test_a_download_without_an_ollama_is_a_502() -> None:
    async with stand_in(lambda _: Answer()) as ollama:
        gone = ollama.port
    async with broker(gone) as port:
        reply = await call(port, "POST", "/api/pull", b'{"model":"m"}')
    assert reply.status == 502
    assert "unavailable" in json.loads(reply.body)["error"]


@pytest.mark.parametrize("target", ["/api/pull", "/api/push", "/api/create"])
async def test_long_work_may_take_longer_than_an_answer(target: str) -> None:
    config = BrokerConfig(proxy=ProxyConfig(inference_timeout_seconds=0.2))
    async with stand_in(lambda _: Answer(body=b'{"status":"success"}', after=0.8)) as ollama, \
            broker(ollama.port, config) as port:
        reply = await call(port, "POST", target, b'{"model":"m","stream":false}')
    assert (reply.status, reply.body) == (200, b'{"status":"success"}')


@pytest.mark.parametrize("target", ["/api/pull", "/api/create"])
async def test_a_client_that_leaves_ends_its_long_work(target: str) -> None:
    async with stand_in(lambda _: Answer(after=30)) as ollama, broker(ollama.port) as port:
        body = b'{"model":"m","stream":false}'
        _, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"POST %s HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: %d\r\n\r\n%s"
            % (target.encode(), len(body), body)
        )
        while not ollama.requests:
            await asyncio.sleep(0.01)
        writer.close()
        await asyncio.wait_for(ollama.hung_up.wait(), 5)
        proxy = server._proxy
        assert proxy is not None and proxy.circuit_breaker is not None
        assert proxy.circuit_breaker._consecutive_failures == 0


async def test_download_progress_still_arrives_line_by_line() -> None:
    lines: list[bytes | float] = [b'{"status":"pulling"}\n', 0.05, b'{"status":"success"}\n']
    async with stand_in(lambda _: Answer(200, lines, "application/x-ndjson")) as ollama, \
            broker(ollama.port) as port:
        reply = await call(port, "POST", "/api/pull", b'{"model":"m"}')
    assert reply.status == 200
    assert reply.body == b'{"status":"pulling"}\n{"status":"success"}\n'
    assert reply.headers["content-type"] == "application/x-ndjson"


# ── An answer without a body, or one that is not JSON ───────────────────


@pytest.mark.parametrize(("target", "status"), [
    ("/api/version", 200), ("/api/tags", 200),
    ("/api/blobs/sha256:" + "a" * 64, 404), ("/api/blobs/sha256:" + "b" * 64, 200),
])
async def test_a_head_request_gets_ollamas_status(target: str, status: int) -> None:
    def answer(request: Request) -> Answer:
        return Answer(status, b"x" * 20, JSON_KIND if status == 200 else "")

    async with stand_in(answer) as ollama, broker(ollama.port) as port:
        for _ in range(2):  # the second one must not come from a cached model list
            reply = await call(port, "HEAD", target)
            assert reply.status == status
            assert reply.headers["content-length"] == "20"
        assert [r.method for r in ollama.requests] == ["HEAD", "HEAD"]
        assert server._proxy is not None and server._proxy.circuit_breaker is not None
        assert server._proxy.circuit_breaker._consecutive_failures == 0


JSON_KIND = "application/json; charset=utf-8"


@pytest.mark.parametrize(("status", "body", "kind"), [
    (200, b"", ""),
    (200, b"", JSON_KIND),
    (404, b"404 page not found", "text/plain"),
    (200, b'{ "a" : 1.0, "b": "\\u00e9" }\n', JSON_KIND),
    (500, b"not json", JSON_KIND),
])
async def test_a_passed_on_answer_is_byte_for_byte_ollamas(
    status: int, body: bytes, kind: str,
) -> None:
    async with stand_in(lambda _: Answer(status, body, kind)) as ollama, \
            broker(ollama.port) as port:
        reply = await call(port, "POST", "/api/copy", b'{"source":"a","destination":"b"}')
    assert (reply.status, reply.body) == (status, body)
    assert reply.headers.get("content-type", "") == kind
