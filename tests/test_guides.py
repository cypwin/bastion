"""The guides, checked against the program and against the order of their own steps.

A reader copies these commands one by one. A command that can't work at the moment
the guide shows it, or that damages what the reader already has, is a fault like any
other, and no other test would see it.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.live_broker import REPO, ask, free_port, made_up_card, running, stand_in_ollama

GUIDE = REPO / "docs" / "getting-started.md"
PAGES = sorted({
    REPO / "README.md",
    *(page for page in (REPO / "docs").glob("*.md") if page.name != "releasing.md"),
    *(REPO / "examples").rglob("*.md"), *(REPO / "examples").rglob("*.py"),
    *(REPO / "clients").rglob("*.md"),
    *(REPO / "systemd").iterdir(),
})


def _section(page: Path, heading: str) -> str:
    """The text under *heading*, down to the next heading of the same level."""
    text = page.read_text()
    assert text.count(f"\n{heading}") == 1, f"{page.name} has no single heading {heading!r}"
    level = heading.split(" ", 1)[0]
    return re.split(rf"^{level} ", text.split(f"\n{heading}", 1)[1], maxsplit=1, flags=re.M)[0]


def _commands(markdown: str) -> list[str]:
    """Each bash block of *markdown*, whole."""
    return re.findall(r"^```bash\n(.*?)^```", markdown, flags=re.M | re.S)


def _where(pattern: str, pages: list[Path]) -> list[str]:
    return [
        f"{page.relative_to(REPO)}:{number}: {line.strip()}"
        for page in pages
        for number, line in enumerate(page.read_text().splitlines(), 1)
        if re.search(pattern, line)
    ]


# ── The first try: BASTION beside an Ollama that stays where it is ───────


def _first_try(home: Path, program: str) -> tuple[str, str]:
    """The commands for a small card, and those that start BASTION.

    The two install lines are left out. *program* stands where they would put BASTION.
    """
    section = GUIDE.read_text().split("\n## ", 2)[1]
    assert section.startswith("Try It First")
    small_card, start = _commands(section)[:2]
    installing = [line for line in start.splitlines() if "venv" in line or "pip" in line]
    assert len(installing) == 2, "the try installs into a folder of its own"

    command = home / "bastion-try" / "bin" / "bastion"
    command.parent.mkdir(parents=True)
    command.write_text(f"#!/bin/sh\n{program}\n")
    command.chmod(0o755)
    return small_card, "\n".join(line for line in start.splitlines() if line not in installing)


def test_the_first_try_works_as_written_and_leaves_nothing_behind(tmp_path: Path) -> None:
    """The commands from the guide, run by a shell, with only the two ports exchanged."""
    home = tmp_path / "home"
    _, block = _first_try(home, f'exec "{sys.executable}" -m bastion "$@"')
    port = free_port()
    with stand_in_ollama({"llama3.1:8b": 4.6}) as ollama:
        ollama.loaded.add("llama3.1:8b")  # a program on Ollama's own port uses it already
        assert "--port 11500 --ollama-port 11434" in block
        script = tmp_path / "try.sh"
        script.write_text(
            block.replace("11500", str(port)).replace("11434", str(ollama.port)))

        with running(["bash", str(script)], port=port, home=home,
                     card=made_up_card(tmp_path / "card")) as live:
            assert {method for method, _, _ in ollama.seen} == {"GET"}, (
                "until somebody asks for something, BASTION only reads"
            )
            code, body = ask(f"{live.url}/api/generate",
                             {"model": "llama3.1:8b", "prompt": "Hello", "stream": False})
            assert (code, "a stand-in answer" in body) == (200, True), body
        assert [path for method, path, _ in ollama.seen if method == "POST"] == ["/api/generate"]

    with pytest.raises(OSError):
        ask(f"http://127.0.0.1:{port}/")
    assert [entry.name for entry in home.iterdir()] == ["bastion-try"]


def test_the_first_try_does_not_steer_the_real_setup_after_it(tmp_path: Path) -> None:
    """The reader goes on in the same terminal, and the real config must not land in the try.

    The guide has the reader delete that folder, with everything in it.
    """
    home = tmp_path / "home"
    _, block = _first_try(home, 'env > "$HOME/seen-by-the-try"')
    terminal = subprocess.run(
        ["bash"], input=f"{block}\nenv\n", capture_output=True, text=True, check=True,
        env={"HOME": str(home), "PATH": os.environ["PATH"]},
    )
    seen = (home / "seen-by-the-try").read_text().splitlines()
    assert f"BASTION_CONFIG_DIR={home}/bastion-try/config" in seen
    assert f"BASTION_DATA_DIR={home}/bastion-try/data" in seen
    assert "BASTION_" not in terminal.stdout


def test_the_first_try_runs_the_guides_own_model_on_a_small_card(tmp_path: Path) -> None:
    """By default BASTION keeps 6 GB free, which leaves an 8 GB card without room for it."""
    home = tmp_path / "home"
    small_card, block = _first_try(home, f'exec "{sys.executable}" -m bastion "$@"')
    port = free_port()
    with stand_in_ollama({"llama3.1:8b": 4.6}) as ollama:
        script = tmp_path / "try.sh"
        script.write_text("\n".join([
            small_card,
            # Without this the broker waits eight seconds before the first load.
            "echo 'scheduler: {swap_brake: {min_spacing_seconds: 0.1}}'"
            ' >> "$HOME/bastion-try/config/broker.yaml"',
            block.replace("11500", str(port)).replace("11434", str(ollama.port)),
        ]))
        with running(["bash", str(script)], port=port, home=home,
                     card=made_up_card(tmp_path / "card", total_mb=8188)) as live:
            code, body = ask(f"{live.url}/api/generate",
                             {"model": "llama3.1:8b", "prompt": "Hello", "stream": False})
    assert (code, "a stand-in answer" in body) == (200, True), body


def test_the_first_try_starts_in_a_shell_that_takes_a_comment_for_words(tmp_path: Path) -> None:
    """zsh does that when nobody has set it up: only a script may have comments.

    An apostrophe in a comment then opens a quote, which swallows the lines after it. Bash
    can be told to read its input the same way.
    """
    home, calls = tmp_path / "home", tmp_path / "calls"
    for name in ("python3", "bastion-try/bin/pip", "bastion-try/bin/bastion"):
        command = home / name
        command.parent.mkdir(parents=True, exist_ok=True)
        command.write_text(f'#!/bin/sh\necho "${{0##*/}} $*" >> "{calls}"\n')
        command.chmod(0o755)
    bash = shutil.which("bash")
    assert bash

    block = _commands(GUIDE.read_text().split("\n## ", 2)[1])[1]
    subprocess.run(
        [bash, "--norc", "--noprofile", "-i"], input=f"shopt -u interactive_comments\n{block}",
        capture_output=True, text=True, cwd=home, env={"HOME": str(home), "PATH": str(home)},
        start_new_session=True,  # an interactive shell would take the terminal of the test run
    )
    assert calls.read_text().splitlines() == [
        f"python3 -m venv {home}/bastion-try",
        "pip install bastion-broker",
        "bastion --port 11500 --ollama-port 11434",
    ]


def test_no_comment_among_the_commands_opens_a_quote() -> None:
    """The same shell waits for the end of the quote, and takes the next commands for part of it."""
    opened = [
        f"{page.relative_to(REPO)}: {comment.strip()}"
        for page in PAGES
        for _, block in re.findall(r"^( *)```bash\n(.*?)^\1```", page.read_text(), re.M | re.S)
        for comment in re.findall(r"(?:^|\s)# .*", block)
        if comment.count("'") % 2 or comment.count('"') % 2
    ]
    assert opened == []


# ── Moving Ollama, and going back ─────────────────────────────────────────


def test_the_ollama_command_is_told_where_ollama_is_until_bastion_runs() -> None:
    """Between the move and the start of BASTION, nothing listens on the usual port."""
    text = GUIDE.read_text()
    gap = text.split("\n## 3. ", 1)[1].split("\n## 8. ", 1)[0]
    lost = [
        line for block in _commands(gap) for line in block.splitlines()
        if re.match(r"\s*ollama ", line)
    ]
    assert not lost, "these look for Ollama on port 11434, which is empty at this step"


def test_no_page_replaces_the_users_own_ollama_settings() -> None:
    """``systemctl edit ollama`` writes override.conf, so that file belongs to the user."""
    named = {
        name for page in PAGES
        for name in re.findall(r"ollama\.service\.d/([\w.-]+)", page.read_text())
    }
    assert named == {"zz-bastion-port.conf"}


def test_the_example_that_moves_the_port_changes_nothing_else() -> None:
    lines = (REPO / "systemd" / "ollama-port-override.conf.example").read_text().splitlines()
    active = [line for line in lines if line and not line.startswith("#")]
    assert active == ["[Service]", 'Environment="OLLAMA_HOST=127.0.0.1:11435"']


def test_going_back_removes_the_file_that_the_move_wrote() -> None:
    written = re.findall(r"ollama\.service\.d/[\w.-]+", _section(GUIDE, "## 3. "))
    removed = re.findall(r"sudo rm \S*(ollama\.service\.d/[\w.-]+)",
                         _section(GUIDE, "## Going Back"))
    assert removed == sorted(set(written)) != []


def test_no_comment_stands_behind_a_command_that_takes_any_number_of_folders() -> None:
    """Where the shell takes a comment for words, these delete or create one folder per word."""
    pattern = r"(\brm|\bmkdir|-m venv|^\s*bastion)\s.*\s#"
    for bad in ('python3 -m venv "$HOME/x"   # needs python3-venv', "bastion --validate  # checks"):
        assert re.search(pattern, bad), bad
    assert _where(pattern, PAGES) == []


# ── Installing ────────────────────────────────────────────────────────────


def test_bastion_client_is_installed_from_a_checkout() -> None:
    """The name is not taken on PyPI, so installing it from there runs a stranger's code.

    Goes away with the first upload of the package.
    """
    assert _where(r"pip install (.*\s)?[\"']?bastion-client", PAGES) == []


@pytest.mark.parametrize("page", ["README.md", "docs/getting-started.md", "docs/deployment.md",
                                  "examples/basic-proxy/README.md"])
def test_an_install_starts_with_an_environment_of_its_own(page: str) -> None:
    """Ubuntu and Debian refuse ``pip install`` into the system's own Python."""
    commands = "".join(_commands((REPO / page).read_text()))
    assert "pip install" in commands
    assert "python3 -m venv" in commands.split("pip install", 1)[0]


def test_a_command_for_a_second_terminal_does_not_need_the_environment() -> None:
    """Ubuntu and Debian have ``python3`` only; ``python`` comes with an active environment.

    BASTION holds its own terminal, so a reader asks for its status in another one.
    """
    assert _where(r"\|\s*python\s", PAGES) == []


def test_an_optional_part_is_quoted_so_that_every_shell_takes_it() -> None:
    """zsh reads ``name[part]`` as a file pattern and stops with "no matches found"."""
    places = [*PAGES, REPO / "config" / "broker.example.yaml",
              *sorted((REPO / "src" / "bastion").glob("*.py"))]
    assert _where(r"pip install (-e )?[\w.-]+\[", places) == []


def test_the_example_config_names_only_options_that_exist() -> None:
    known = subprocess.run(
        [sys.executable, "-m", "bastion", "--help"], capture_output=True, text=True, check=True,
        env={"PYTHONPATH": str(REPO / "src")},
    ).stdout
    text = (REPO / "config" / "broker.example.yaml").read_text()
    named = set(re.findall(r"(?<![\w-])--[a-z][a-z-]+", text))
    assert "--init-config" in named
    assert {option for option in named if option not in known} == set()
