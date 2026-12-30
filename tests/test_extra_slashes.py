"""A base address with a slash at the end works, as it does with Ollama.

An app that puts ``/api/chat`` behind ``http://localhost:11434/`` asks for
``//api/chat``. Ollama redirects it to the clean path, so the app works. The broker
does the same, and the request that follows meets every check.
"""

from __future__ import annotations

import hashlib
from typing import Any

import httpx
import pytest

import bastion.server as server
from bastion.models import AuthConfig, BrokerConfig
from tests.real_sockets import Answer, broker, call, stand_in

APPS = [server.create_app, server.create_proxy_app]


def _ok(_request: object) -> Answer:
    return Answer(body=b'{"done":true}')


@pytest.mark.parametrize("factory", APPS)
@pytest.mark.parametrize(("method", "asked", "clean"), [
    ("POST", "//api/chat", "/api/chat"),
    ("GET", "//api/tags", "/api/tags"),
    ("POST", "/api//chat", "/api/chat"),
    ("POST", "/v1/chat/completions/", "/v1/chat/completions"),
    ("POST", "/v1//chat//completions//", "/v1/chat/completions"),
    ("GET", "///api///ps?a=1&b=%2F", "/api/ps?a=1&b=%2F"),
])
async def test_extra_slashes_are_redirected(
    factory: Any, method: str, asked: str, clean: str,
) -> None:
    async with stand_in(_ok) as ollama, broker(ollama.port, factory=factory) as port:
        reply = await call(port, method, asked, b"{}")
        assert ollama.requests == []
    assert (reply.status, reply.headers.get("location")) == (307, clean)


async def test_a_client_that_follows_gets_its_answer() -> None:
    async with stand_in(_ok) as ollama, broker(ollama.port) as port, \
            httpx.AsyncClient(follow_redirects=True, trust_env=False) as client:
        for path in ("//api/chat", "/v1//chat/completions"):
            reply = await client.post(
                f"http://127.0.0.1:{port}{path}",
                json={"model": "m:1b", "messages": [], "stream": False},
            )
            assert reply.status_code == 200, reply.text
        assert [r.target for r in ollama.requests] == ["/api/chat", "/api/chat"]


@pytest.mark.parametrize("asked", [
    "//evil.example/api/chat", "//broker/drain", "//a2a/tasks", "//", "//etc/passwd",
    "//api/%2e%2e/broker/drain", "//api/../broker/drain", "//api/%2564elete",
    "/api/./chat/", "//api/a%5cb", "//api/a%0ab", "//api/",
])
async def test_any_other_fault_in_a_path_is_still_refused(asked: str) -> None:
    async with stand_in(_ok) as ollama, broker(ollama.port) as port:
        reply = await call(port, "POST", asked, b"{}")
        assert ollama.requests == []
    assert reply.status in (400, 404)
    assert "location" not in reply.headers


async def test_the_clean_path_still_meets_the_management_gate() -> None:
    digest = hashlib.sha256(b"right").hexdigest()
    config = BrokerConfig(auth=AuthConfig(management_token_sha256=digest))
    async with stand_in(_ok) as ollama, broker(ollama.port, config) as port:
        reply = await call(port, "DELETE", "//api/delete", b"{}")
        assert reply.status == 307
        assert (await call(port, "DELETE", reply.headers["location"], b"{}")).status == 401
        assert ollama.requests == []


@pytest.mark.parametrize("factory", APPS)
async def test_the_root_page_is_ollamas_plain_text(factory: Any) -> None:
    async with stand_in(_ok) as ollama, broker(ollama.port, factory=factory) as port:
        reply = await call(port, "GET", "/")
        head = await call(port, "HEAD", "/")
    assert (reply.status, reply.body) == (200, b"Ollama is running")
    assert reply.headers["content-type"] == "text/plain; charset=utf-8"
    assert (head.status, head.headers["content-length"]) == (200, "17")
