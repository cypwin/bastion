"""What ``bastion --validate`` says is what the broker then does.

Both run as real processes against the same stand-in card and the same stand-in Ollama.
"""

from __future__ import annotations

import re
import socket
import time
from pathlib import Path

import pytest

from tests.standins import (
    LLAMA_8B,
    NOMIC,
    QWEN_8B,
    QWEN_14B,
    ask,
    broker,
    card,
    free_port,
    lost_card,
    ollama,
    run,
)

MODELS = {"llama3.1:8b": LLAMA_8B, "qwen3:8b": QWEN_8B, "qwen3:14b": QWEN_14B, "tiny:1b": 700**3}
# One request may wait this long for room on the card before the broker gives up on it.
PATIENCE = 3


def _config(
    home: Path, ollama_port: int, port: int, more: str = "", brake: bool = False,
) -> Path:
    path = home / "config" / "broker.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"ollama:\n  port: {ollama_port}\nserver:\n  port: {port}\n"
        f"proxy:\n  queue_timeout_seconds: {PATIENCE}\n"
        f"scheduler:\n  residency_cache_ttl_seconds: 0\n"
        f"  swap_brake:\n    enabled: {str(brake).lower()}\n    min_spacing_seconds: 0\n{more}",
    )
    return path


def _line(report: str, name: str) -> str:
    return next(line for line in report.splitlines() if f"] {name}:" in line)


def _named(line: str, start: str) -> set[str]:
    """The models listed after *start*, up to the end of that sentence."""
    if start not in line:
        return set()
    sentence = line.split(start)[1].split(". ")[0]
    return set(re.findall(r"([\w.-]+:\w+) \([\d.]+ GB\)", sentence))


@pytest.mark.parametrize(
    ("total_mb", "gpu", "budget", "refused", "waiting"),
    [
        (8188, "", 2.0, {"llama3.1:8b", "qwen3:8b", "qwen3:14b"}, set()),
        (8188, "  headroom_gb: 2\n", 6.0, {"qwen3:8b", "qwen3:14b"}, {"llama3.1:8b"}),
        (
            8188, "  headroom_gb: 2\n  hardware_margin_gb: 1\n", 6.0,
            {"qwen3:8b", "qwen3:14b"}, set(),
        ),
        (12282, "", 6.0, {"qwen3:8b", "qwen3:14b"}, set()),
        (12282, "  headroom_gb: 3\n", 9.0, {"qwen3:14b"}, set()),
        (16380, "  headroom_gb: 4\n", 12.0, set(), set()),
    ],
    ids=["8 GB", "8 GB, headroom 2", "8 GB, as advised", "12 GB", "12 GB, as advised", "16 GB"],
)
def test_the_models_it_names_are_the_ones_the_broker_turns_away(
    tmp_path: Path, total_mb: int, gpu: str, budget: float, refused: set[str], waiting: set[str],
) -> None:
    path = card(tmp_path, total_mb=total_mb)
    port = free_port()
    with ollama(MODELS) as state:
        _config(tmp_path, state.port, port, f"gpu:\n{gpu}")
        report = run(tmp_path, "--validate", path=path).stdout
        assert f"{budget:.1f} GB for models" in _line(report, "Limits")
        sizes = _line(report, "Model sizes")
        assert _named(sizes, "will refuse") == refused
        assert _named(sizes, "will wait") == waiting
        assert sizes.startswith("[WARN]" if refused | waiting else "[PASS]")

        with broker(tmp_path, port, path=path):
            assert ask(port, "/broker/status")[1]["max_vram_gb"] == pytest.approx(budget)
            for model in MODELS:
                status, body = ask(port, "/api/generate", {"model": model, "stream": False})
                if model in refused:
                    assert (status, body["reason_code"]) == (503, "vram_budget_exceeded")
                elif model in waiting:
                    assert status == 504
                    assert "gpu.hardware_margin_gb" in body["error"]
                else:
                    assert status == 200, body


def test_a_model_that_always_allowed_crowds_out_is_named(tmp_path: Path) -> None:
    """An embedding model that is never unloaded takes its size from every other model."""
    path = card(tmp_path)
    port = free_port()
    with ollama({**MODELS, "nomic-embed-text:latest": NOMIC}) as state:
        state.keeps_models_loaded = True
        _config(
            tmp_path, state.port, port,
            "gpu:\n  headroom_gb: 2\n  hardware_margin_gb: 1\n"
            "models:\n  nomic-embed-text: {vram_gb: 0.4, always_allowed: true}\n",
        )
        sizes = _line(run(tmp_path, "--validate", path=path).stdout, "Model sizes")
        assert "always_allowed keeps nomic-embed-text:latest (0.4 GB) loaded" in sizes
        assert _named(sizes, "will then wait") == {"llama3.1:8b"}
        with broker(tmp_path, port, path=path):
            for model, expected in (("nomic-embed-text", 200), ("tiny:1b", 200)):
                assert ask(port, "/api/generate", {"model": model})[0] == expected
            status, body = ask(port, "/api/generate", {"model": "llama3.1:8b"})
        assert status == 504
        assert "always_allowed keeps nomic-embed-text:latest loaded" in body["error"]


def test_always_allowed_is_not_blamed_for_a_card_that_another_program_fills(
    tmp_path: Path,
) -> None:
    """Without its 0.3 GB the model would not fit either, so naming it sends people astray."""
    path = card(tmp_path, total_mb=24564, used_mb=19_500)
    port = free_port()
    with ollama({**MODELS, "nomic-embed-text:latest": NOMIC}) as state:
        state.keeps_models_loaded = True
        for flag in ("true", "false"):
            _config(
                tmp_path, state.port, port,
                f"models:\n  nomic-embed-text: {{vram_gb: 0.4, always_allowed: {flag}}}\n",
            )
            state.loaded = []
            with broker(tmp_path, port, path=path):
                assert ask(port, "/api/generate", {"model": "nomic-embed-text"})[0] == 200
                status, body = ask(port, "/api/generate", {"model": "llama3.1:8b"})
            assert status == 504
            assert "the card has 4.9 GB free" in body["error"]
            assert "always_allowed" not in body["error"]


def test_what_a_refusal_says_to_lower_is_enough(tmp_path: Path) -> None:
    """``headroom_gb: 2`` on 8 GB: hardware_margin_gb is 2 as well and holds the budget down."""
    path = card(tmp_path)
    port = free_port()
    with ollama(MODELS) as state:
        _config(tmp_path, state.port, port, "gpu:\n  headroom_gb: 2\n")
        with broker(tmp_path, port, path=path):
            status, body = ask(port, "/api/generate", {"model": "qwen3:8b"})
        assert status == 503
        told = body["error"].split("Lower ")[1].split(" in the config")[0]
        settings = {"headroom_gb": 2, **{name: 1 for name in re.findall(r"gpu\.(\w+)", told)}}
        lines = "".join(f"  {name}: {value}\n" for name, value in settings.items())
        _config(tmp_path, state.port, port, f"gpu:\n{lines}")
        with broker(tmp_path, port, path=path):
            status, body = ask(port, "/api/generate", {"model": "qwen3:8b", "stream": False})
    assert status == 200, (told, body)


def test_a_refusal_names_the_sizes_and_the_setting_every_time(tmp_path: Path) -> None:
    """The second request is turned away at the door. It used to get other, vaguer words.

    The swap brake keeps that door, so it is on here.
    """
    path = card(tmp_path)
    port = free_port()
    with ollama(MODELS) as state:
        _config(tmp_path, state.port, port, brake=True)
        with broker(tmp_path, port, path=path):
            for _ in range(2):
                status, body = ask(port, "/api/generate", {"model": "llama3.1:8b"})
                assert status == 503
                for word in ("llama3.1:8b", "5.7 GB", "2.0 GB", "gpu.headroom_gb 6", "vram_gb"):
                    assert word in body["error"]
            status, body = ask(
                port, "/v1/chat/completions",
                {"model": "llama3.1:8b", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert status == 503
            assert "gpu.headroom_gb" in body["error"]["message"]


def test_an_agents_task_is_refused_in_the_same_words(tmp_path: Path) -> None:
    path = card(tmp_path)
    port = free_port()
    with ollama(MODELS) as state:
        _config(tmp_path, state.port, port, "a2a:\n  enabled: true\n")
        with broker(tmp_path, port, path=path):
            asked = {"skill_id": "infer", "params": {"model": "llama3.1:8b", "prompt": "hi"}}
            task = ask(port, "/a2a/tasks", asked)[1]
            deadline = time.monotonic() + 20
            while task["status"]["state"] not in ("completed", "failed"):
                assert time.monotonic() < deadline, task
                time.sleep(0.1)
                task = ask(port, f"/a2a/tasks/{task['id']}")[1]
    assert task["status"]["state"] == "failed"
    for word in ("llama3.1:8b", "5.7 GB", "2.0 GB", "gpu.headroom_gb 6", "vram_gb"):
        assert word in task["status"]["message"]


@pytest.mark.parametrize(
    ("total_mb", "advice"),
    [
        (8188, "gpu.headroom_gb: 2 and gpu.hardware_margin_gb: 1"), (12282, "gpu.headroom_gb: 3"),
        (16380, "gpu.headroom_gb: 4"), (24564, None),
    ],
)
def test_a_small_card_gets_the_settings_to_change(
    tmp_path: Path, total_mb: int, advice: str | None,
) -> None:
    with ollama({"llama3.1:8b": LLAMA_8B, "qwen3:14b": QWEN_14B}) as state:
        _config(tmp_path, state.port, free_port())
        report = run(tmp_path, "--validate", path=card(tmp_path, total_mb=total_mb)).stdout
    both = _line(report, "Limits") + _line(report, "Model sizes")
    if advice is None:
        assert "[WARN]" not in both
    else:
        assert f"set {advice}" in both


@pytest.mark.parametrize(
    ("case", "heat_and_power"),
    [
        ("no size", "work waits above 83 C or 115 W"),
        ("nothing at all", "no limit on heat or power, because the card reports neither"),
        ("lost", "no card could be read"),
        ("no nvidia-smi", "no card could be read"),
    ],
)
def test_a_size_that_is_only_assumed_is_said_to_be(
    tmp_path: Path, case: str, heat_and_power: str,
) -> None:
    """The card may well have 128 GB, so its margins are no place to look for memory."""
    path = {
        "no size": lambda: card(tmp_path, "NVIDIA GB10", silent_about=["memory"]),
        "nothing at all": lambda: card(
            tmp_path, "NVIDIA GB10", silent_about=["memory", "temperature", "power"],
        ),
        "lost": lambda: lost_card(tmp_path),
        "no nvidia-smi": lambda: None,
    }[case]()
    port = free_port()
    with ollama({"llama3.1:8b": LLAMA_8B}) as state:
        _config(tmp_path, state.port, port)
        report = run(tmp_path, "--validate", path=path).stdout
        for name in ("Limits", "Model sizes"):
            line = _line(report, name)
            assert line.startswith("[WARN]") and "set gpu.total_vram_gb" in line
            assert "set gpu.headroom_gb" not in line and "smaller model" not in line
        assert "8.0 GB assumed for the card" in _line(report, "Limits")
        assert f"; {heat_and_power}; " in _line(report, "Limits")
        if case == "no size":
            with broker(tmp_path, port, path=path):
                status, body = ask(port, "/api/generate", {"model": "llama3.1:8b"})
            assert status == 503
            assert "Set gpu.total_vram_gb" in body["error"]
            assert "Lower" not in body["error"]

        _config(tmp_path, state.port, port, "gpu:\n  total_vram_gb: 128\n")
        told = run(tmp_path, "--validate", path=path).stdout
        assert "122.0 GB for models (128.0 GB card" in _line(told, "Limits")
        assert _line(told, "Model sizes").startswith("[PASS]")


# ── the port ────────────────────────────────────────────────────────────


def _leave_a_closed_connection_on(port: int) -> None:
    """Serve one connection and close it from the server's side, as a stopped broker does."""
    with socket.socket() as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", port))
        server.listen()
        with socket.create_connection(("127.0.0.1", port)) as client:
            accepted, _ = server.accept()
            accepted.close()
            assert client.recv(1) == b""


def test_a_port_with_only_closed_connections_left_is_free(tmp_path: Path) -> None:
    port = free_port()
    _leave_a_closed_connection_on(port)
    with socket.socket() as plain, pytest.raises(OSError):
        plain.bind(("127.0.0.1", port))  # without this the test would show nothing
    _config(tmp_path, free_port(), port)
    report = run(tmp_path, "--validate").stdout
    assert f"[PASS] Port: {port}: available" in report
    with broker(tmp_path, port):
        assert ask(port, "/broker/livez")[0] == 200


def test_a_port_that_is_really_taken_says_how_to_find_by_whom(tmp_path: Path) -> None:
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        port = other.getsockname()[1]
        _config(tmp_path, free_port(), port)
        ended = run(tmp_path, "--validate")
    assert ended.returncode == 1
    line = _line(ended.stdout, "Port")
    assert line.startswith("[FAIL]") and "another program" in line
    assert f"ss -tlnp | grep :{port}" in line


def test_the_admin_port_is_checked_when_there_is_one(tmp_path: Path) -> None:
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        taken = str(other.getsockname()[1])
        _config(tmp_path, free_port(), free_port())
        with_admin = run(tmp_path, "--validate", "--admin-port", taken).stdout
    assert _line(with_admin, "Admin port").startswith("[FAIL]")
    assert "Admin port" not in run(tmp_path, "--validate").stdout


def test_an_address_of_another_machine_is_not_available(tmp_path: Path) -> None:
    """It used to try the port on every address, whatever the config named."""
    _config(tmp_path, free_port(), free_port(), "auth:\n  enabled: true\n  api_keys: [k]\n")
    report = run(tmp_path, "--validate", "--host", "192.0.2.1").stdout
    line = _line(report, "Port")
    assert line.startswith("[FAIL]") and "server.host" in line
