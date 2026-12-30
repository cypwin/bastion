"""The release text comes from the changelog, and only when the versions agree.

A tag that names another version than the package, or a changelog without a section for
it, must stop the release before anything is uploaded: a version on PyPI is for ever.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "release_notes.py"
WORKFLOWS = ROOT / ".github" / "workflows"

CHANGELOG = """# Changelog

## [Unreleased]

### Added

- **Not yet out.**

## [1.2.0] - 2026-05-04

A sentence that is
wrapped over two lines, at a half-
word as well.

### Fixed

- **A fault.** It went on
  over a second line.
- Another one, see [the guide](docs/guide.md) and [the web](https://example.com/x).
  - A smaller point
    of the same.

> A quote that is
> wrapped, too.

| a | b |
|---|---|
| 1 | 2 |

```bash
first   line
second line
```

## [1.1.0] - 2026-04-03

- The one before.

## [1.0.0] - 2026-01-01

## [0.9.0]

- Never dated.
"""


@pytest.fixture
def project(tmp_path: Path) -> Path:
    for folder, module, name in (
        (tmp_path, "src/bastion", "bastion-broker"),
        (tmp_path / "clients/bastion-client", "bastion_client", "bastion-client"),
    ):
        (folder / module).mkdir(parents=True)
        (folder / module / "__init__.py").write_text('__version__ = "1.2.0"\n')
        (folder / "pyproject.toml").write_text(f'[project]\nname = "{name}"\nversion = "1.2.0"\n')
        (folder / "CHANGELOG.md").write_text(CHANGELOG)
    return tmp_path


def notes(project: Path, tag: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), tag, "--root", str(project)],
        capture_output=True, text=True, timeout=60, check=False,
    )


@pytest.mark.parametrize("tag", ["v1.2.0", "client-v1.2.0"])
def test_the_section_of_the_tag_is_the_release_text(project: Path, tag: str) -> None:
    done = notes(project, tag)
    assert done.returncode == 0, done.stderr
    assert "**A fault.**" in done.stdout
    assert "Not yet out" not in done.stdout
    assert "The one before" not in done.stdout
    assert "1.2.0" not in done.stdout.splitlines()[0]


def test_wrapped_lines_are_joined_because_github_breaks_at_each_one(project: Path) -> None:
    lines = notes(project, "v1.2.0").stdout.splitlines()
    assert "A sentence that is wrapped over two lines, at a half-word as well." in lines
    assert "- **A fault.** It went on over a second line." in lines
    assert "  - A smaller point of the same." in lines
    assert "> A quote that is wrapped, too." in lines
    table = [line for line in lines if line.startswith("|")]
    assert table == ["| a | b |", "|---|---|", "| 1 | 2 |"]
    assert "first   line" in lines
    assert "second line" in lines


def test_a_link_into_the_repository_works_from_the_release_page(project: Path) -> None:
    said = notes(project, "v1.2.0").stdout
    assert "](https://github.com/cypwin/bastion/blob/v1.2.0/docs/guide.md)" in said
    assert "](https://example.com/x)" in said


@pytest.mark.parametrize(("tag", "why"), [
    ("v1.3.0", "1.2.0"),            # the package says something else
    ("1.2.0", "tag"),               # no prefix, so which package is it?
    ("v1.2.0-rc", "tag"),
])
def test_a_tag_that_does_not_fit_stops_the_release(project: Path, tag: str, why: str) -> None:
    done = notes(project, tag)
    assert done.returncode == 1
    assert done.stdout == ""
    assert why in done.stderr


@pytest.mark.parametrize("version", ["1.0.0", "0.9.0", "3.0.0"])
def test_no_text_no_date_or_no_section_stops_the_release(project: Path, version: str) -> None:
    for name in ("pyproject.toml", "src/bastion/__init__.py"):
        path = project / name
        path.write_text(path.read_text().replace("1.2.0", version))
    done = notes(project, f"v{version}")
    assert done.returncode == 1
    assert done.stdout == ""
    assert version in done.stderr


def test_a_module_left_at_the_old_version_stops_the_release(project: Path) -> None:
    (project / "src/bastion/__init__.py").write_text('__version__ = "1.1.0"\n')
    done = notes(project, "v1.2.0")
    assert done.returncode == 1
    assert "1.1.0" in done.stderr


# ── The workflows: nothing is published before the check has passed ──────


def jobs(name: str) -> dict[str, dict[str, Any]]:
    path = WORKFLOWS / name
    if not path.is_file():
        pytest.skip("no workflows here, as in a source package")
    return dict(yaml.safe_load(path.read_text())["jobs"])


def commands(job: dict[str, Any]) -> str:
    return "\n".join(str(step.get("run", "")) for step in job["steps"])


def waits_for(all_jobs: dict[str, dict[str, Any]], name: str) -> set[str]:
    needs = all_jobs[name].get("needs", [])
    found = {needs} if isinstance(needs, str) else set(needs)
    return found.union(*(waits_for(all_jobs, other) for other in found))


@pytest.mark.parametrize("workflow", ["release.yml", "release-client.yml"])
def test_every_job_that_puts_something_out_waits_for_the_check(workflow: str) -> None:
    all_jobs = jobs(workflow)
    for name, job in all_jobs.items():
        if name == "check":
            assert job.get("permissions") == {"contents": "read"}
            continue
        assert "check" in waits_for(all_jobs, name), name
        assert not any(word in str(job.get("if", ""))
                       for word in ("always()", "failure()", "cancelled()")), name


@pytest.mark.parametrize("workflow", ["release.yml", "release-client.yml"])
def test_a_failed_step_of_the_check_is_not_waved_through(workflow: str) -> None:
    check = jobs(workflow)["check"]
    assert "continue-on-error" not in str(check)
    assert "|| true" not in commands(check)


def test_the_check_runs_the_tests_the_lint_and_the_first_run_of_the_wheel() -> None:
    said = commands(jobs("release.yml")["check"])
    for needed in ("pytest tests/", "ruff check", "mypy src/bastion", "doc-publish-lint.py",
                   "release_notes.py", "hatchling", "python -m build",
                   "check_wheel_first_run.py", "docker build", "check_docker_image.py"):
        assert needed in said, needed


def test_pypi_comes_after_everything_that_can_still_be_repeated() -> None:
    """An image can be pushed again under the same version. A file on PyPI can't."""
    all_jobs = jobs("release.yml")
    assert waits_for(all_jobs, "pypi") == {"check", "docker"}
    assert waits_for(all_jobs, "github-release") == {"check", "docker", "pypi"}


@pytest.mark.parametrize("workflow", ["ci.yml", "release.yml", "release-client.yml"])
def test_every_script_a_workflow_runs_is_here(workflow: str) -> None:
    named = {name for job in jobs(workflow).values()
             for name in re.findall(r"scripts/[\w./-]+", commands(job))}
    assert named
    assert {name for name in named if not (ROOT / name).is_file()} == set()


def test_only_a_stable_broker_release_becomes_the_latest_one() -> None:
    """The repository page shows one release as the latest. A test version or the client
    package must not take that place."""
    broker, client = (jobs(name)["github-release"]["steps"][-1]["with"]
                      for name in ("release.yml", "release-client.yml"))
    for mark in ("'a'", "'b'", "'rc'"):
        assert f"contains(github.ref_name, {mark})" in broker["prerelease"]
    assert client["make_latest"] is False


@pytest.mark.parametrize("workflow", ["release.yml", "release-client.yml"])
def test_what_was_checked_is_what_goes_out(workflow: str) -> None:
    """The publish job takes the checked files; building again could give others."""
    publish = jobs(workflow)["pypi"]
    assert "build" not in commands(publish)
    assert any("download-artifact" in str(step.get("uses")) for step in publish["steps"])


@pytest.mark.parametrize("workflow", ["release.yml", "release-client.yml"])
def test_the_release_page_shows_the_changelog(workflow: str) -> None:
    release = jobs(workflow)["github-release"]["steps"][-1]["with"]
    assert "body_path" in release
    assert "generate_release_notes" not in release


def test_ci_runs_the_publish_lint() -> None:
    assert "doc-publish-lint.py" in commands(jobs("ci.yml")["test"])


def test_ci_also_runs_the_tests_on_what_a_new_install_gets() -> None:
    """The pins hold still while every new user gets the newest packages."""
    newest = jobs("ci.yml")["newest-packages"]
    assert "pytest tests/" in commands(newest)
    assert "constraints" not in commands(newest)
    # A push must not wait for somebody else's release, but the weekly run has to fail.
    assert newest["continue-on-error"] == "${{ github.event_name != 'schedule' }}"
    when = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())[True]  # YAML reads `on` as true
    assert when["schedule"]


def test_ci_can_only_read() -> None:
    whole = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())
    assert whole["permissions"] == {"contents": "read"}
