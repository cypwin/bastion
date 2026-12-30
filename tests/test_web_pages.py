"""What a web page the user has open can do to the broker: nothing.

A page can send requests to an address on the user's machine. The browser marks
them: a page's POST carries its ``Origin``, and a picture or a link to another site
carries ``Sec-Fetch-Site``. Ollama refuses a foreign ``Origin`` before it does
anything. The broker has to as well, because by the time Ollama says no, the broker
has already unloaded a model to make room.

The front ends Ollama lets in by default must keep working, with the headers a
browser asks for. Programs that are no browser send none of these headers.

Everything here is a request on a real socket (see ``live_net_a``).
"""

from __future__ import annotations

import socket
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from bastion.auth import issue_token
from bastion.models import (
    A2AConfig,
    AuthConfig,
    BrokerConfig,
    RateLimitConfig,
    ServerConfig,
)
from bastion.paths import token_path
from bastion.server import create_admin_app, create_app, create_proxy_app
from tests.live_net_a import StandInOllama, live_config, running_broker, stand_in_ollama

EVIL = "https://evil.example"
ASK = {"model": "big:20b", "prompt": "hi", "messages": [], "stream": False}


@pytest.fixture(autouse=True)
def _data_dir(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BASTION_DATA_DIR", str(tmp_path / "data"))


@pytest.fixture
def ollama() -> Iterator[StandInOllama]:
    """Ollama with the user's model on the card."""
    with stand_in_ollama("other:7b") as one:
        yield one


def _untouched(ollama: StandInOllama) -> None:
    assert ollama.unloaded == [], "a model was unloaded"
    assert ollama.loaded == ["other:7b"], "the card holds something else now"


# ── A foreign page causes nothing ───────────────────────────────────────


@pytest.mark.parametrize("path", [
    "/api/generate", "/api/chat", "/api/embed", "/api/embeddings", "/v1/chat/completions",
    "/v1/completions", "/v1/messages",
])
def test_a_page_that_posts_unloads_nothing(ollama: StandInOllama, path: str) -> None:
    with running_broker(live_config(ollama)) as client:
        answer = client.post(path, json=ASK, headers={
            "Origin": EVIL, "Content-Type": "text/plain", "Sec-Fetch-Site": "cross-site",
        })
    assert answer.status_code == 403
    assert "access-control-allow-origin" not in answer.headers
    assert ollama.asked(path) == []
    _untouched(ollama)


@pytest.mark.parametrize("origin", [
    "null", "https://localhost.evil.example", "http://localhost@evil.example",
    "http://127.0.0.1.evil.example", "chrome-extension://abc", "http://evil.example:11434",
])
def test_origins_ollama_refuses_are_refused(ollama: StandInOllama, origin: str) -> None:
    with running_broker(live_config(ollama)) as client:
        for method, path in (("POST", "/api/generate"), ("GET", "/api/tags"),
                             ("DELETE", "/api/delete"), ("OPTIONS", "/api/chat"), ("GET", "/")):
            answer = client.request(method, path, headers={"Origin": origin})
            assert answer.status_code == 403, (method, path)
            assert "access-control-allow-origin" not in answer.headers
    _untouched(ollama)


@pytest.mark.parametrize("path", ["/api/generate", "/api/chat", "/api/embed"])
@pytest.mark.parametrize("marks", [{}, {"Sec-Fetch-Site": "cross-site"}], ids=["old", "new"])
def test_a_picture_tag_unloads_nothing(
    ollama: StandInOllama, path: str, marks: dict[str, str],
) -> None:
    """A picture is fetched with a GET without an Origin; an old browser marks nothing."""
    with running_broker(live_config(ollama)) as client:
        answer = client.get(path, headers=marks)
    if marks:
        assert answer.status_code == 403
    _untouched(ollama)


@pytest.mark.parametrize("path", ["/api/tags", "/v1/models", "/broker/status", "/a2a/stats"])
@pytest.mark.parametrize("site", ["cross-site", "same-site"])
def test_a_link_from_another_page_gets_no_answer(
    ollama: StandInOllama, path: str, site: str,
) -> None:
    with running_broker(live_config(ollama)) as client:
        for mode in ("navigate", "no-cors"):
            marks = {"Sec-Fetch-Site": site, "Sec-Fetch-Mode": mode}
            assert client.get(path, headers=marks).status_code == 403, mode


@pytest.mark.parametrize("site", ["none", "same-origin"])
def test_control_an_address_the_user_types_opens(ollama: StandInOllama, site: str) -> None:
    with running_broker(live_config(ollama)) as client:
        for path in ("/", "/api/tags", "/broker/status", "/broker/docs"):
            assert client.get(path, headers={"Sec-Fetch-Site": site}).status_code == 200, path


def test_a_page_does_not_use_up_the_users_allowance(ollama: StandInOllama) -> None:
    limit = RateLimitConfig(enabled=True, requests_per_minute=1, burst=2)
    with running_broker(live_config(ollama, rate_limit=limit)) as client:
        for _ in range(5):
            client.post("/api/generate", json=ASK, headers={"Origin": EVIL})
            client.get("/api/generate", headers={"Sec-Fetch-Site": "cross-site"})
        assert client.get("/api/tags").status_code == 200


@pytest.mark.parametrize("body", [
    {}, {"model": ""}, {"model": "  "}, {"model": None}, {"model": 7}, {"model": ["big:20b"]},
])
def test_a_request_without_a_model_never_reaches_the_queue(
    ollama: StandInOllama, body: dict[str, Any],
) -> None:
    with running_broker(live_config(ollama)) as client:
        for path in ("/api/generate", "/api/chat", "/api/embed"):
            answer = client.post(path, json=body)
            assert answer.status_code == 400, path
            assert "model" in answer.json()["error"]
            assert ollama.asked(path) == []
    _untouched(ollama)


# ── The front ends Ollama lets in keep working ──────────────────────────

FRONT_ENDS = [
    "http://localhost", "http://localhost:3000", "https://localhost:8443",
    "http://127.0.0.1:5173", "http://0.0.0.0:8080", "app://obsidian.md", "file://",
    "tauri://localhost", "vscode-webview://1a2b3c", "vscode-file://vscode-app",
]


@pytest.mark.parametrize("origin", FRONT_ENDS)
def test_a_front_end_can_read_its_answers(ollama: StandInOllama, origin: str) -> None:
    """``Sec-Fetch-Site`` is cross-site from localhost to 127.0.0.1: the Origin decides."""
    marks = {"Origin": origin, "Sec-Fetch-Site": "cross-site"}
    ask = {**ASK, "model": "other:7b"}
    with running_broker(live_config(ollama)) as client:
        for answer in (
            client.get("/", headers=marks),
            client.get("/api/tags", headers=marks),
            client.get("/v1/models", headers=marks),
            client.post("/api/generate", json=ask, headers=marks),
            client.post("/api/chat", json={**ask, "stream": True}, headers=marks),
            client.post("/v1/chat/completions", json=ask, headers=marks),
        ):
            assert answer.status_code == 200, answer.request.url
            assert answer.headers["access-control-allow-origin"] == origin
            assert "origin" in answer.headers["vary"].lower()


@pytest.mark.parametrize("path", ["/api/chat", "/v1/chat/completions", "/api/tags"])
def test_a_front_end_gets_its_preflight(ollama: StandInOllama, path: str) -> None:
    """The browser asks first, without the key, and sends nothing on a refusal."""
    auth = AuthConfig(enabled=True, api_keys=["k"], require_auth_loopback=True)
    with running_broker(live_config(ollama, auth=auth)) as client:
        ollama.seen.clear()
        answer = client.options(path, headers={
            "Origin": "http://localhost:3000", "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,authorization,x-stainless-os",
        })
        assert [one for one in ollama.seen if one.method == "OPTIONS"] == []
    assert answer.status_code == 204
    assert answer.headers["access-control-allow-origin"] == "http://localhost:3000"
    assert "POST" in answer.headers["access-control-allow-methods"]
    allowed = answer.headers["access-control-allow-headers"].lower()
    assert {"content-type", "authorization", "x-stainless-os"} <= set(allowed.split(","))


def test_a_desktop_app_with_web_security_off_is_let_in(ollama: StandInOllama) -> None:
    """Such an app sends no Origin, not even on a POST, and still says cross-site.

    An ordinary browser always names the page in cors mode, so no web page looks like this.
    """
    marks = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "cors"}
    ask = {**ASK, "model": "other:7b"}
    with running_broker(live_config(ollama)) as client:
        for method, path in (
            ("GET", "/api/tags"), ("POST", "/api/generate"), ("POST", "/v1/chat/completions"),
            ("DELETE", "/api/delete"), ("GET", "/broker/status"),
        ):
            answer = client.request(method, path, json=ask, headers=marks)
            assert answer.status_code == 200, (method, path)


def test_a_front_end_can_read_a_refusal_too(ollama: StandInOllama) -> None:
    """Without the header a 503 looks like a CORS fault in the browser."""
    marks = {"Origin": "http://localhost:3000"}
    config = live_config(
        ollama, auth=AuthConfig(enabled=True, api_keys=["k"], require_auth_loopback=True),
        rate_limit=RateLimitConfig(enabled=True, requests_per_minute=1, burst=2),
    )
    with running_broker(config) as client:
        answers = [client.post("/api/generate", content=b"{", headers={
            **marks, "Authorization": f"Bearer {key}"}) for key in ("k", "wrong", "k")]
    assert [a.status_code for a in answers] == [400, 401, 429]
    for answer in answers:
        assert answer.headers["access-control-allow-origin"] == "http://localhost:3000"


def test_an_origin_from_the_config_is_let_in_all_the_way(ollama: StandInOllama) -> None:
    """Ollama has its own list and would refuse this page; the broker has decided."""
    server = ServerConfig(allowed_origins=["https://chat.example", "chrome-extension://*"])
    ask = {**ASK, "model": "other:7b"}
    with running_broker(live_config(ollama, server=server)) as client:
        for origin in ("https://chat.example", "chrome-extension://abcdef"):
            answer = client.post("/api/generate", json=ask, headers={"Origin": origin})
            assert answer.status_code == 200, answer.text
            assert answer.headers["access-control-allow-origin"] == origin
        for origin in ("https://chat.example.evil", "https://chat.example:8443", EVIL):
            answer = client.post("/api/generate", json=ask, headers={"Origin": origin})
            assert answer.status_code == 403
            assert "server.allowed_origins" in answer.json()["error"]


def test_a_star_lets_every_page_in(ollama: StandInOllama) -> None:
    server = ServerConfig(allowed_origins=["*"])
    with running_broker(live_config(ollama, server=server)) as client:
        answer = client.get("/api/tags", headers={"Origin": EVIL})
        assert answer.status_code == 200
        assert answer.headers["access-control-allow-origin"] == EVIL
        # The broker's own controls are not Ollama's to share.
        assert client.post("/broker/drain", headers={"Origin": EVIL}).status_code == 403


@pytest.mark.parametrize("bad", ["chat.example", "localhost:3000", ""])
def test_an_origin_that_can_never_match_is_a_config_error(bad: str) -> None:
    with pytest.raises(ValueError, match="allowed_origins"):
        ServerConfig(allowed_origins=[bad])


def test_the_controls_are_never_shared_with_a_page(ollama: StandInOllama) -> None:
    marks = {"Origin": "http://localhost:3000", "Access-Control-Request-Method": "POST"}
    with running_broker(live_config(ollama, a2a=A2AConfig(enabled=True))) as client:
        for method, path in (("GET", "/broker/status"), ("OPTIONS", "/broker/drain"),
                             ("GET", "/a2a/stats"), ("OPTIONS", "/a2a/tasks")):
            answer = client.request(method, path, headers=marks)
            assert "access-control-allow-origin" not in answer.headers, path


def test_the_log_names_the_page_and_the_setting(
    ollama: StandInOllama, caplog: pytest.LogCaptureFixture,
) -> None:
    with running_broker(live_config(ollama)) as client:
        for _ in range(3):
            client.get("/api/tags", headers={"Origin": "chrome-extension://abc"})
    said = [r.getMessage() for r in caplog.records if "chrome-extension://abc" in r.getMessage()]
    assert len(said) == 1 and "server.allowed_origins" in said[0]


def test_a_page_without_a_name_gets_advice_that_works(
    ollama: StandInOllama, caplog: pytest.LogCaptureFixture,
) -> None:
    """A file opened in a browser calls itself ``null``, and the config refuses that entry."""
    with running_broker(live_config(ollama)) as client:
        answer = client.get("/api/tags", headers={"Origin": "null"})
    said = [r.getMessage() for r in caplog.records if "'null'" in r.getMessage()]
    assert answer.status_code == 403 and len(said) == 1
    for text in (answer.json()["error"], said[0]):
        assert "allowed_origins" not in text
        assert "http://localhost" in text


# ── A page whose name points at this machine ────────────────────────────


def _lan(ollama: StandInOllama, **changes: Any) -> BrokerConfig:
    """The network set-up from the security guide: every address, login on."""
    issue_token()
    return live_config(
        ollama, server=ServerConfig(host="0.0.0.0"), auth=AuthConfig(enabled=True), **changes,
    )


READS = ["/broker/status", "/broker/processes", "/api/tags", "/api/ps", "/v1/models", "/a2a/stats"]


def test_a_rebound_page_reads_and_moves_nothing_on_a_public_bind(ollama: StandInOllama) -> None:
    """The browser takes it for the broker's own page, and it calls from this machine."""
    with running_broker(_lan(ollama, a2a=A2AConfig(enabled=True))) as client:
        host = {"Host": f"evil.example:{client.base_url.port}", "Sec-Fetch-Site": "same-origin"}
        page = {**host, "Origin": f"http://evil.example:{client.base_url.port}"}
        for path in READS:
            assert client.get(path, headers=host).status_code == 401, path
        for method, path in (
            ("POST", "/api/generate"), ("DELETE", "/api/delete"), ("POST", "/v1/completions"),
            ("POST", "/broker/unload"), ("POST", "/broker/preload"), ("POST", "/a2a/tasks"),
        ):
            assert client.request(method, path, json=ASK, headers=page).status_code == 403, path
            assert client.request(method, path, json=ASK, headers=host).status_code == 401, path
    assert ollama.asked("/api/delete") == []
    _untouched(ollama)


def test_any_name_gets_in_with_the_key(ollama: StandInOllama) -> None:
    with running_broker(_lan(ollama)) as client:
        answer = client.get("/api/tags", headers={
            "Host": "nas.lan", "Authorization": f"Bearer {token_path().read_text()}",
        })
    assert answer.status_code == 200


@pytest.mark.parametrize("host", [
    "localhost:11434", "127.0.0.1:11434", "[::1]:11434", "127.0.1.1:11434", "0.0.0.0:11434",
    f"{socket.gethostname()}:11434",
])
def test_programs_on_this_machine_need_no_key_on_a_public_bind(
    ollama: StandInOllama, host: str,
) -> None:
    """They send no Origin, and call the broker by an address or a name of its own."""
    with running_broker(_lan(ollama, a2a=A2AConfig(enabled=True))) as client:
        for path in READS:
            assert client.get(path, headers={"Host": host}).status_code == 200, path
        ask = {**ASK, "model": "other:7b"}
        assert client.post("/api/generate", json=ask, headers={"Host": host}).status_code == 200


def test_the_name_in_public_url_counts_as_this_machine(ollama: StandInOllama) -> None:
    config = _lan(ollama)
    config.server.public_url = "https://bastion.example.net/x"
    with running_broker(config) as client:
        assert client.get("/api/tags", headers={"Host": "bastion.example.net"}).status_code == 200


@pytest.mark.parametrize("factory", [create_app, create_proxy_app, create_admin_app])
def test_every_app_asks_a_rebound_name_for_the_key(ollama: StandInOllama, factory: Any) -> None:
    paths = {
        create_app: ("/api/tags", "/broker/livez", "/a2a/stats"),
        create_proxy_app: ("/api/tags",),
        create_admin_app: ("/broker/livez", "/a2a/stats"),
    }[factory]
    with running_broker(_lan(ollama, a2a=A2AConfig(enabled=True)), factory) as client:
        for path in paths:
            assert client.get(path, headers={"Host": "evil.example"}).status_code == 401, path
            assert client.get(path).status_code == 200, path


# ── Programs that are no browser ────────────────────────────────────────


@pytest.mark.parametrize("agent", ["curl/8.5.0", "ollama/0.33.3 (amd64 linux) Go/go1.25"])
def test_control_a_plain_client_works_as_before(ollama: StandInOllama, agent: str) -> None:
    with running_broker(live_config(ollama)) as client:
        client.headers = httpx.Headers({"User-Agent": agent})
        assert client.head("/").status_code == 200
        for method, path in (("GET", "/api/tags"), ("GET", "/api/ps"), ("POST", "/api/show")):
            answer = client.request(method, path, json={"model": "other:7b"})
            assert answer.status_code == 200, path
            assert "access-control-allow-origin" not in answer.headers
        answer = client.post("/api/generate", json=ASK)
        assert answer.status_code == 200, answer.text
    assert ollama.loaded == ["big:20b"]
