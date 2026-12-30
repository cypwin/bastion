"""What becomes of a key, and of a prompt, that a client sends.

Real requests on a real socket. A caller from elsewhere is played by a forwarding
header, the mark of a request that is not local.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from bastion.auth import issue_token
from bastion.management_gate import HEADER
from bastion.models import A2AConfig, AuditConfig, AuthConfig, ServerConfig
from bastion.paths import audit_log_path, token_path
from tests.live_net_a import StandInOllama, live_config, running_broker, stand_in_ollama

ELSEWHERE = {"X-Forwarded-For": "192.168.1.50"}


@pytest.fixture(autouse=True)
def _data_dir(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BASTION_DATA_DIR", str(tmp_path / "data"))


@pytest.fixture
def ollama() -> Iterator[StandInOllama]:
    with stand_in_ollama("other:7b") as one:
        yield one


# ── The broker's own key stays with the broker ──────────────────────────


@pytest.mark.parametrize("where", [ELSEWHERE, {}], ids=["elsewhere", "this machine"])
@pytest.mark.parametrize("enabled", [True, False], ids=["login on", "login off"])
def test_ollama_never_sees_the_brokers_key(
    ollama: StandInOllama, where: dict[str, str], enabled: bool,
) -> None:
    """On this machine the key is not checked, but a client may send it all the same."""
    issue_token()
    auth = AuthConfig(enabled=enabled, api_keys=["static-key"])
    ask = {"model": "other:7b", "prompt": "hi", "stream": False}
    with running_broker(live_config(ollama, auth=auth)) as client:
        for key in ("static-key", token_path().read_text()):
            for scheme in ("Bearer", "bearer"):
                headers = {**where, "Authorization": f"{scheme} {key}"}
                ollama.seen.clear()
                assert client.get("/api/tags", headers=headers).status_code == 200
                assert client.post("/api/generate", json=ask, headers=headers).status_code == 200
                assert client.post("/api/pull", json=ask, headers=headers).status_code == 200
                assert client.post("/api/blobs/sha256:0", content=b"x", headers=headers).is_success
                assert [one for one in ollama.seen if "authorization" in one.headers] == []


def test_control_a_key_for_ollama_is_passed_on(ollama: StandInOllama) -> None:
    """Somebody may run Ollama behind a login of its own."""
    issue_token()
    with running_broker(live_config(ollama, auth=AuthConfig(enabled=True))) as client:
        ollama.seen.clear()
        client.get("/api/version", headers={"Authorization": "Bearer for-ollama"})
    assert ollama.asked("/api/version")[0].headers["authorization"] == "Bearer for-ollama"


# ── A key with an accent in it is a wrong key, not a crash ──────────────


@pytest.mark.parametrize("path", ["/api/tags", "/broker/status", "/a2a/stats"])
def test_a_key_with_an_accent_is_refused_and_counted(ollama: StandInOllama, path: str) -> None:
    issue_token()
    config = live_config(ollama, auth=AuthConfig(enabled=True), a2a=A2AConfig(enabled=True))
    with running_broker(config) as client:
        headers = {**ELSEWHERE, "Authorization": "Bearer café".encode()}
        answers = [client.get(path, headers=headers).status_code for _ in range(6)]
    assert answers == [401] * 5 + [429]


def test_a_key_that_has_an_accent_works(ollama: StandInOllama) -> None:
    auth = AuthConfig(enabled=True, api_keys=["café-key"])
    with running_broker(live_config(ollama, auth=auth)) as client:
        headers = {**ELSEWHERE, "Authorization": "Bearer café-key".encode()}
        assert client.get("/api/tags", headers=headers).status_code == 200


def test_a_header_with_an_accent_reaches_ollama_as_it_was_sent(ollama: StandInOllama) -> None:
    """It used to count as a failure of Ollama's, and five of those stop every program."""
    ask = {"model": "other:7b", "prompt": "hi"}
    headers = [
        ("Authorization", "Bearer café".encode()), ("X-Title", "Müller".encode()),
        ("X-Title", "Mül".encode("latin-1")),
    ]
    with running_broker(live_config(ollama)) as client:
        for method, path, body in (
            ("GET", "/api/tags", {}), ("POST", "/api/generate", {"json": {**ask, "stream": False}}),
            ("POST", "/api/generate", {"json": ask}), ("POST", "/api/pull", {"json": ask}),
            ("POST", "/api/blobs/sha256:0", {"content": b"x"}),
            ("POST", "/v1/completions", {"json": ask}),
        ):
            ollama.seen.clear()
            answer = client.request(method, path, headers=headers, **body)
            assert answer.status_code == 200, (path, answer.text)
            got = [one.headers for one in ollama.seen if "x-title" in one.headers]
            assert len(got) == 1, path
            assert got[0]["authorization"].encode("latin-1") == "Bearer café".encode()
            assert got[0]["x-title"].encode("latin-1") == b"M\xc3\xbcller, M\xfcl"
        assert client.post("/api/generate", json=ask).status_code == 200


# ── Ollama's account routes need the management token ───────────────────


@pytest.mark.parametrize(("method", "path"), [
    ("GET", "/api/usage"), ("GET", "/api/balance"), ("POST", "/api/experimental/web_search"),
    ("POST", "/api/experimental/web_fetch"),
])
def test_the_account_routes_need_the_management_token(
    ollama: StandInOllama, method: str, path: str,
) -> None:
    auth = AuthConfig(management_token_sha256=hashlib.sha256(b"token").hexdigest())
    with running_broker(live_config(ollama, auth=auth)) as client:
        assert client.request(method, path).status_code == 401
        assert ollama.asked(path) == []
        assert client.request(method, path, headers={HEADER: "token"}).status_code == 200
        # Only reads what Ollama recommends.
        assert client.get("/api/experimental/model-recommendations").status_code == 200


# ── The list of routes is behind the key like the routes ────────────────


@pytest.mark.parametrize("path", ["/broker/docs", "/broker/redoc", "/broker/openapi.json"])
def test_the_api_pages_need_the_key_too(ollama: StandInOllama, path: str) -> None:
    issue_token()
    config = live_config(
        ollama, auth=AuthConfig(enabled=True), server=ServerConfig(host="0.0.0.0"),
    )
    with running_broker(config) as client:
        assert client.get(path, headers=ELSEWHERE).status_code == 401
        assert client.get(path, headers={"Host": "evil.example"}).status_code == 401
        key = {**ELSEWHERE, "Authorization": f"Bearer {token_path().read_text()}"}
        assert client.get(path, headers=key).status_code == 200
        answer = client.get(path)
        assert answer.status_code == 200
        if path == "/broker/openapi.json":
            assert {"/broker/status", "/a2a/tasks", "/api/{path}"} <= set(answer.json()["paths"])
        else:
            assert "/broker/openapi.json" in answer.text


# ── A prompt goes to the log file and nowhere else ──────────────────────


@pytest.mark.parametrize("tier", [2, 3])
def test_the_status_page_shows_no_prompt_and_no_answer(ollama: StandInOllama, tier: int) -> None:
    config = live_config(ollama, a2a=A2AConfig(enabled=True), audit=AuditConfig(tier=tier))
    task = {"skill_id": "infer", "params": {"model": "other:7b", "prompt": "PRIVATE PROMPT"}}
    with running_broker(config) as client:
        given = client.post("/a2a/tasks", json=task)
        assert given.status_code == 201
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            # Not by the events alone: they may hold one of the test before.
            now = client.get(f"/a2a/tasks/{given.json()['id']}").json()
            events = client.get("/broker/status").json()["recent_audit_events"]
            done = [event for event in events if event["event"] == "a2a_infer_complete"]
            if done and now["status"]["state"] == "completed":
                break
            time.sleep(0.05)
        for private in ("prompt_text", "response_text", "prompt_hash", "response_hash"):
            assert private not in done[0]
        assert done[0]["details"]["model"] == "other:7b"
    written = [json.loads(line) for line in Path(audit_log_path()).read_text().splitlines()]
    kept = next(one for one in written if one["event"] == "a2a_infer_complete")
    assert kept["prompt_hash"] == hashlib.sha256(b"PRIVATE PROMPT").hexdigest()
    assert (kept.get("prompt_text") == "PRIVATE PROMPT") is (tier == 3)
