"""What a program sees when it talks to the broker instead of to Ollama.

A running broker, a real client and a stand-in for Ollama, over real sockets
(:mod:`tests.live_v1_a`). Every test sends what a real program sends and checks
two things: the answer the program gets, and what reached Ollama.
"""

from __future__ import annotations

import json
import socket
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from tests.live_v1_a import GB, StandInOllama, running_broker

AGENT_TOKEN = "for-the-tests"


@pytest.fixture(scope="module")
def pair(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[StandInOllama, httpx.Client]]:
    ollama = StandInOllama()
    try:
        with running_broker(
            ollama, tmp_path_factory.mktemp("broker"),
            a2a={"enabled": True, "tokens": [AGENT_TOKEN]},
        ) as client:
            yield ollama, client
    finally:
        ollama.close()


@pytest.fixture
def ollama(pair: tuple[StandInOllama, httpx.Client]) -> StandInOllama:
    stand_in = pair[0]
    stand_in.installed = {"big:20b": 15.0, "other:7b": 8.0, "embed:latest": 8.0}
    stand_in.loaded = [name for name in stand_in.loaded if name in stand_in.installed]
    stand_in.requests.clear()
    stand_in.events.clear()
    stand_in.status, stand_in.kind, stand_in.breaks_off = 200, "text/event-stream", False
    stand_in.pieces = []
    stand_in.client_left.clear()
    while stand_in.next_piece.acquire(blocking=False):
        pass
    return stand_in


@pytest.fixture
def client(pair: tuple[StandInOllama, httpx.Client]) -> httpx.Client:
    return pair[1]


@pytest.mark.parametrize("body", [
    {"model": "embed:latest", "input": "hi"},  # a whole answer, although no stream was refused
    {"model": "embed:latest", "prompt": "hi", "stream": True},  # the stand-in never streams
])
def test_a_queued_answer_keeps_the_content_type_ollama_gave_it(
    ollama: StandInOllama, client: httpx.Client, body: dict[str, Any],
) -> None:
    """A client that looks at the type first showed the raw JSON as its error."""
    path = "/api/embed" if "input" in body else "/api/generate"
    answer = client.post(path, json=body)
    assert answer.status_code == 200
    assert answer.headers["content-type"] == "application/json; charset=utf-8"


# ── /v1 routes that are passed on ───────────────────────────────────────

EVENTS = [
    b'event: message_start\ndata: {"type": "message_start"}\n\n',
    b'event: content_block_delta\ndata: {"delta": {"text": "h\xc3\xa9"}}\n\n',
    b'event: message_stop\ndata: {"type": "message_stop"}\n\n',
]
STREAMED = {"model": "big:20b", "stream": True, "max_tokens": 9, "messages": [], "input": "x"}


@pytest.mark.parametrize("path", ["/v1/messages", "/v1/responses"])
def test_a_stream_arrives_piece_by_piece(
    ollama: StandInOllama, client: httpx.Client, path: str,
) -> None:
    """The next piece leaves Ollama only once the one before it has arrived here."""
    ollama.pieces = EVENTS
    with client.stream("POST", path, json=STREAMED, timeout=5) as answer:
        assert answer.status_code == 200
        assert answer.headers["content-type"] == "text/event-stream"
        arrived = []
        for piece in answer.iter_raw():
            arrived.append(piece)
            ollama.next_piece.release()
    assert arrived == EVENTS
    assert ollama.bodies(path) == [STREAMED]


def test_an_answer_that_is_no_text_arrives_unchanged(
    ollama: StandInOllama, client: httpx.Client,
) -> None:
    sound = bytes(range(256)) * 8
    ollama.pieces, ollama.kind = [sound], "audio/mpeg"
    answer = client.post("/v1/audio/speech", json={"model": "voice", "input": "hi"})
    assert (answer.status_code, answer.headers["content-type"]) == (200, "audio/mpeg")
    assert answer.content == sound


@pytest.mark.parametrize(
    ("status", "kind", "sent"),
    [
        (404, "application/json", b'{"type":"error","error":{"type":"not_found_error"}}'),
        (400, "application/json; charset=utf-8", b'{"error":{"message":"no such field"}}'),
        (404, "text/plain", b"404 page not found"),
    ],
)
def test_an_error_keeps_its_status_and_its_words(
    ollama: StandInOllama, client: httpx.Client, status: int, kind: str, sent: bytes,
) -> None:
    ollama.status, ollama.kind, ollama.pieces = status, kind, [sent]
    answer = client.post("/v1/messages", json=STREAMED)
    assert (answer.status_code, answer.headers["content-type"]) == (status, kind)
    assert answer.content == sent


def test_a_client_that_leaves_stops_the_work(
    ollama: StandInOllama, client: httpx.Client,
) -> None:
    ollama.pieces = EVENTS
    with client.stream("POST", "/v1/messages", json=STREAMED) as answer:
        assert next(answer.iter_raw()) == EVENTS[0]
    assert ollama.client_left.wait(timeout=5), "Ollama goes on writing for nobody"


def test_a_stream_that_breaks_off_does_not_look_complete(
    ollama: StandInOllama, client: httpx.Client,
) -> None:
    """The Anthropic and the OpenAI SDK raise an error for an event of this shape."""
    ollama.pieces, ollama.breaks_off = [EVENTS[0], b"event: content_blo"], True
    ollama.next_piece.release()
    answer = client.post("/v1/messages", json=STREAMED)
    assert answer.content.startswith(EVENTS[0])
    name, data = answer.text.strip().rsplit("\n\n", 1)[1].split("\n")
    assert name == "event: error"
    event = json.loads(data.removeprefix("data: "))
    assert event["type"] == "error"
    assert event["error"]["type"] == "api_error"
    assert "broke off" in event["error"]["message"]


def test_nothing_is_added_to_sound_that_breaks_off(
    ollama: StandInOllama, client: httpx.Client,
) -> None:
    ollama.pieces, ollama.kind, ollama.breaks_off = [b"sound"], "audio/mpeg", True
    assert client.post("/v1/audio/speech", json={"model": "voice"}).content == b"sound"


def test_the_model_list_still_arrives(ollama: StandInOllama, client: httpx.Client) -> None:
    answer = client.get("/v1/models")
    assert (answer.status_code, answer.json()) == (200, {})


# ── A model that is not there, and a model to unload ─────────────────────

ROUTES = [
    ("/api/generate", {"prompt": "x"}),
    ("/api/chat", {"messages": [{"role": "user", "content": "x"}]}),
    ("/api/embed", {"input": "x"}),
    ("/v1/chat/completions", {"messages": [{"role": "user", "content": "x"}]}),
    ("/v1/completions", {"prompt": "x"}),
    ("/v1/embeddings", {"input": "x"}),
]


@pytest.fixture
def busy_card(ollama: StandInOllama, client: httpx.Client) -> StandInOllama:
    """big:20b is loaded and booked, and nothing else fits beside it."""
    if ollama.loaded != ["big:20b"]:
        client.post("/api/generate", json={"model": "big:20b", "prompt": "x"})
    deadline = time.monotonic() + 10
    while True:
        booked = client.get("/broker/status").json()["vram_ledger"]["model_allocations"]
        if booked == {"big:20b": 15 * GB} and ollama.loaded == ["big:20b"]:
            break
        assert time.monotonic() < deadline, (booked, ollama.loaded)
        time.sleep(0.05)
    ollama.requests.clear()
    ollama.events.clear()
    return ollama


@pytest.mark.parametrize(("path", "body"), ROUTES, ids=[path for path, _ in ROUTES])
def test_a_mistyped_name_costs_no_other_program_its_model(
    busy_card: StandInOllama, client: httpx.Client, path: str, body: dict[str, Any],
) -> None:
    answer = client.post(path, json={"model": "typo:7b", **body})
    assert answer.status_code == 404
    error = answer.json()["error"]
    words = error["message"] if path.startswith("/v1/") else error
    assert words == "model 'typo:7b' not found"
    assert busy_card.events == []
    assert busy_card.loaded == ["big:20b"]


@pytest.mark.parametrize("name", ["big 20b", "big:", "embed:"])  # embed:latest is there
@pytest.mark.parametrize(("path", "body"), ROUTES, ids=[path for path, _ in ROUTES])
def test_a_name_ollama_can_not_read_costs_no_other_program_its_model(
    busy_card: StandInOllama, client: httpx.Client, path: str, body: dict[str, Any], name: str,
) -> None:
    answer = client.post(path, json={"model": name, **body})
    assert answer.status_code == 400
    error = answer.json()["error"]
    assert (error["message"] if path.startswith("/v1/") else error) == "invalid model name"
    assert busy_card.events == []
    assert {at for _, at, _ in busy_card.requests} == {"/api/show"}


@pytest.mark.parametrize(
    ("skill", "params"),
    [("infer", {"prompt": "x"}), ("batch_infer", {"prompts": ["x", "y"]})],
)
def test_an_agents_mistyped_name_costs_nobody_a_model_either(
    busy_card: StandInOllama, client: httpx.Client, skill: str, params: dict[str, Any],
) -> None:
    headers = {"Authorization": f"Bearer {AGENT_TOKEN}"}
    task = client.post("/a2a/tasks", headers=headers, json={
        "skill_id": skill, "params": {"model": "typo:7b", **params},
    }).json()
    deadline = time.monotonic() + 10
    while task["status"]["state"] not in ("failed", "completed"):
        assert time.monotonic() < deadline, task
        time.sleep(0.02)
        task = client.get(f"/a2a/tasks/{task['id']}", headers=headers).json()
    assert task["status"]["state"] == "failed"
    assert task["status"]["message"] == "model 'typo:7b' not found"
    assert busy_card.events == []


def test_a_model_pulled_a_moment_ago_is_not_refused(
    busy_card: StandInOllama, client: httpx.Client,
) -> None:
    """The broker's list of models is a few seconds old; Ollama has the last word."""
    client.post("/api/generate", json={"model": "typo:7b", "prompt": "x"})
    busy_card.installed["fresh:1b"] = 1.0
    answer = client.post("/api/generate", json={"model": "fresh:1b", "prompt": "x"})
    assert answer.status_code == 200
    # Booked at its real size, it fits beside the other one.
    assert busy_card.events == ["load fresh:1b"]


@pytest.mark.parametrize("path", ["/api/generate", "/api/chat"])
@pytest.mark.parametrize("named", [{}, {"model": ""}, {"model": None}])
def test_a_request_that_names_no_model_is_refused_at_once(
    busy_card: StandInOllama, client: httpx.Client, path: str, named: dict[str, Any],
) -> None:
    answer = client.post(path, json={**named, "prompt": "x"})
    assert (answer.status_code, answer.json()) == (400, {"error": "model is required"})
    assert busy_card.events == []
    assert busy_card.bodies(path) == []


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/generate", {"Prompt": "x"}),
        ("/api/chat", {"Messages": [{"Role": "user", "Content": "x"}]}),
        ("/api/embed", {"INPUT": "x"}),
    ],
)
def test_field_names_count_in_any_case(
    busy_card: StandInOllama, client: httpx.Client, path: str, body: dict[str, Any],
) -> None:
    """Ollama reads ``Model`` as ``model``, and C# writes its fields that way."""
    answer = client.post(path, json={
        "Model": "big:20b", "Stream": False, "Options": {"num_ctx": 8192}, **body,
    })
    assert answer.status_code == 200, answer.text
    assert answer.headers["content-type"] == "application/json"  # one answer, no stream
    (sent,) = busy_card.bodies(path)
    ((field, asked),) = body.items()
    assert sent == {
        "model": "big:20b", "stream": False, field.lower(): asked,
        "options": {"num_ctx": 8192, "use_mmap": False},
    }
    mistyped = client.post(path, json={"Model": "typo:7b", **body})
    assert (mistyped.status_code, busy_card.events) == (404, [])


def test_a_model_named_twice_is_queued_under_the_name_ollama_takes(
    busy_card: StandInOllama, client: httpx.Client,
) -> None:
    """Ollama takes the last one. The queue made room for the first."""
    body = '{"model": "other:7b", "Model": "big:20b", "prompt": "x", "stream": false}'
    assert client.post("/api/generate", content=body).status_code == 200
    assert busy_card.events == []


UNLOADS = [
    ("/api/generate", {"prompt": "", "keep_alive": 0}),
    ("/api/generate", {"Prompt": "", "Keep_Alive": 0}),
    ("/api/generate", {"keep_alive": "0"}),
    ("/api/generate", {"prompt": None, "keep_alive": "0s", "stream": False}),
    ("/api/chat", {"messages": [], "keep_alive": 0}),
]


@pytest.mark.parametrize(("path", "body"), UNLOADS)
def test_unloading_a_model_that_is_not_loaded_unloads_no_other(
    busy_card: StandInOllama, client: httpx.Client, path: str, body: dict[str, Any],
) -> None:
    """``ollama rm`` and ``ollama stop`` send this for a model that has long gone."""
    answer = client.post(path, json={"model": "other:7b", **body})
    assert answer.status_code == 200
    assert answer.json()["done_reason"] == "unload"
    assert busy_card.events == []
    assert busy_card.loaded == ["big:20b"]


@pytest.mark.parametrize(("path", "body"), UNLOADS)
def test_unloading_the_loaded_model_still_works(
    busy_card: StandInOllama, client: httpx.Client, path: str, body: dict[str, Any],
) -> None:
    answer = client.post(path, json={"model": "big:20b", **body})
    assert answer.status_code == 200
    assert busy_card.events == ["unload big:20b"]


def test_work_can_not_hide_in_an_unload(busy_card: StandInOllama, client: httpx.Client) -> None:
    """An unload goes around the queue. Ollama reads ``PROMPT`` as ``prompt``."""
    client.post("/api/generate", json={
        "model": "big:20b", "prompt": "", "keep_alive": 0, "PROMPT": "write a book",
    })
    (sent,) = busy_card.bodies("/api/generate")
    assert sent["prompt"] == "write a book"
    assert sent["options"] == {"use_mmap": False, "num_ctx": 4096}  # it was queued


def test_an_unload_carries_nothing_else(busy_card: StandInOllama, client: httpx.Client) -> None:
    client.post("/api/generate", json={
        "model": "other:7b", "prompt": "", "keep_alive": 0, "images": ["x"], "system": "y",
    })
    assert busy_card.bodies("/api/generate") == [
        {"model": "other:7b", "prompt": "", "keep_alive": 0},
    ]


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/generate", {"prompt": "x", "keep_alive": 0}),  # answer, then unload
        ("/api/generate", {"prompt": ""}),  # load
        ("/api/generate", {"prompt": "", "keep_alive": "5m"}),
        ("/api/generate", {"prompt": "", "keep_alive": False}),
        ("/api/generate", {"prompt": "", "keep_alive": None}),
        ("/api/chat", {"messages": [{"role": "user", "content": ""}], "keep_alive": 0}),
        ("/api/embed", {"input": "", "keep_alive": 0}),
    ],
)
def test_control_any_other_request_goes_into_the_queue(path: str, body: dict[str, Any]) -> None:
    from bastion.proxy import _bare_unload

    assert _bare_unload(path, {"model": "other:7b", **body}) is None


# ── Options a program sends without a value ─────────────────────────────

# What LangChain's Ollama embeddings send when nobody has set anything.
UNSET = {
    "mirostat": None, "mirostat_eta": None, "mirostat_tau": None, "num_ctx": None,
    "num_gpu": None, "num_thread": None, "repeat_last_n": None, "repeat_penalty": None,
    "temperature": None, "stop": None, "tfs_z": None, "top_k": None, "top_p": None,
    "use_mmap": None,
}


@pytest.mark.parametrize(
    ("path", "native", "body"),
    [
        ("/api/embed", "/api/embed", {"input": ["x"]}),
        ("/api/chat", "/api/chat", {"messages": [{"role": "user", "content": "x"}]}),
        ("/v1/chat/completions", "/api/chat", {"messages": [{"role": "user", "content": "x"}]}),
        ("/v1/embeddings", "/api/embed", {"input": "x"}),
    ],
)
def test_a_null_option_counts_as_not_set(
    ollama: StandInOllama, client: httpx.Client, path: str, native: str, body: dict[str, Any],
) -> None:
    answer = client.post(path, json={"model": "big:20b", "options": UNSET, **body})
    assert answer.status_code == 200
    (sent,) = ollama.bodies(native)
    assert (sent["options"]["num_ctx"], sent["options"]["use_mmap"]) == (4096, False)


# ── What a translated chat keeps ────────────────────────────────────────


def _chat(client: httpx.Client, ollama: StandInOllama, **body: Any) -> dict[str, Any]:
    """Send a chat the OpenAI way; return what reached Ollama."""
    answer = client.post("/v1/chat/completions", json={"model": "big:20b", **body})
    assert answer.status_code == 200, answer.text
    sent: dict[str, Any] = ollama.bodies("/api/chat")[-1]
    return sent


def test_an_agent_keeps_its_plan_and_its_tool_names(
    ollama: StandInOllama, client: httpx.Client,
) -> None:
    """Compared with what Ollama's own OpenAI layer makes of the same messages."""
    sent = _chat(client, ollama, messages=[
        {"role": "user", "content": "How warm is it?"},
        {"role": "assistant", "content": None, "reasoning": "I should look", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "get_weather", "arguments": "{}"}},
        ]},
        {"role": "tool", "name": "get_weather", "content": "18"},
        {"role": "tool", "tool_call_id": "c1", "content": "18"},
    ])
    assert sent["messages"][1:] == [
        {"role": "assistant", "content": "", "thinking": "I should look", "tool_calls": [
            {"id": "c1", "function": {"name": "get_weather", "arguments": {}}},
        ]},
        {"role": "tool", "content": "18", "tool_name": "get_weather"},
        {"role": "tool", "content": "18", "tool_name": "get_weather", "tool_call_id": "c1"},
    ]


@pytest.mark.parametrize(
    ("effort", "think"),
    [("none", False), ("minimal", "low"), ("low", "low"), ("high", "high"), ("xhigh", "max")],
)
@pytest.mark.parametrize("where", ["reasoning_effort", "reasoning", "chat_template_kwargs"])
def test_every_effort_openai_knows_is_understood(
    ollama: StandInOllama, client: httpx.Client, where: str, effort: str, think: Any,
) -> None:
    value = {
        "reasoning_effort": effort,
        "reasoning": {"effort": effort},
        "chat_template_kwargs": {"reasoning_effort": effort},
    }[where]
    assert _chat(client, ollama, messages=[], **{where: value})["think"] == think


def test_sound_reaches_the_model(ollama: StandInOllama, client: httpx.Client) -> None:
    sent = _chat(client, ollama, messages=[{"role": "user", "content": [
        {"type": "text", "text": "What is said here?"},
        {"type": "input_audio", "input_audio": {"data": "UklGRg==", "format": "wav"}},
    ]}])
    assert sent["messages"] == [
        {"role": "user", "content": "What is said here?"},
        {"role": "user", "content": "", "images": ["UklGRg=="]},
    ]


# ── Pictures ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("path", "native"), [("/api/chat", "/api/chat"), ("/v1/chat/completions", "/api/chat")],
)
def test_a_large_photo_gets_through(
    ollama: StandInOllama, client: httpx.Client, path: str, native: str,
) -> None:
    photo = "A" * (11 * 1024 * 1024)
    message: dict[str, Any] = {"role": "user", "content": "what is this?", "images": [photo]}
    if path.startswith("/v1/"):
        message = {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{photo}"}},
        ]}
    answer = client.post(path, json={"model": "big:20b", "messages": [message]})
    assert answer.status_code == 200
    assert ollama.bodies(native)[0]["messages"][0]["images"] == [photo]


@pytest.mark.parametrize("path", ["/api/chat", "/v1/chat/completions", "/v1/messages"])
def test_a_body_over_the_limit_names_the_setting(client: httpx.Client, path: str) -> None:
    """Only the length is sent: a body this large is refused before it is read."""
    host, port = client.base_url.host, client.base_url.port
    with socket.create_connection((host, port or 0), timeout=10) as s:
        s.sendall(
            f"POST {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
            f"Content-Length: {200 * 1024 * 1024}\r\nConnection: close\r\n\r\n".encode()
        )
        raw = b""
        while piece := s.recv(65536):
            raw += piece
    head, _, body = raw.partition(b"\r\n\r\n")
    assert b" 413 " in head.splitlines()[0]
    error = json.loads(body)["error"]
    if path.startswith("/v1/"):
        assert error["type"] == "invalid_request_error"
        error = error["message"]
    assert "proxy.max_request_body_bytes" in error


# ── Last, because the two swaps it leads to take a while ────────────────


def test_control_another_model_that_is_there_takes_the_place(
    busy_card: StandInOllama, client: httpx.Client,
) -> None:
    answer = client.post("/api/generate", json={"model": "other:7b", "prompt": "x"})
    assert answer.status_code == 200
    assert busy_card.events == ["unload big:20b", "load other:7b"]
