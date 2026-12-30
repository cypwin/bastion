# Contributing to BASTION

## Prerequisites

- **Python 3.11+** (3.12 recommended)
- **Ollama** and an **NVIDIA GPU** only to try the program itself. The tests need neither
- **Git** for version control

## Development Setup

```bash
# Clone the repository
git clone https://github.com/cypwin/bastion.git
cd bastion

# Make an environment of its own
python3 -m venv .venv
source .venv/bin/activate

# Install in editable mode, with all the optional parts and the versions CI uses
pip install -e ".[dev,dashboard,metrics,persistence]" -c constraints.txt

# Verify installation
python -m bastion --help
```

The tests cover the optional parts too. With `.[dev]` alone, pytest stops before the first
test.

## Code Conventions

### Type Hints

New functions need type annotations. Some older ones, most of them in `server.py`, still lack
them.

```python
def process_request(model: str, timeout: float = 30.0) -> dict[str, Any]:
    ...
```

### Future Annotations

Every new `.py` file starts its imports with this one:

```python
from __future__ import annotations
```

This enables PEP 604 union syntax (`str | None`) and deferred evaluation of type hints.

### Import Order

Imports are organized in three groups, separated by blank lines:

1. Standard library
2. Third-party packages
3. Local imports (`bastion.*`)

```python
from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
from fastapi import FastAPI

from bastion.models import BrokerConfig, QueuedRequest
from bastion.queue import AffinityQueue
```

### Line Length

100 characters maximum (enforced by ruff).

### Naming

- Classes: `PascalCase`
- Functions and variables: `snake_case`
- Constants: `UPPER_SNAKE_CASE`
- Private attributes: `_leading_underscore`

## Running Tests

```bash
# Run the full test suite
python -m pytest tests/ -v

# Run a specific test file
python -m pytest tests/test_proxy.py -v

# Run with coverage
python -m pytest tests/ -v --cov=bastion --cov-report=term-missing
```

The tests bring stand-ins for Ollama and the graphics card. The end-to-end tests are skipped
unless you set `BASTION_E2E=1`. Don't set it on a machine in use: they go to the broker on
port 11434 and unload every loaded model.

## Linting and Type Checks

CI runs both, and a pull request has to pass them. Please don't run `ruff format`: the code
is not formatted with it, so it would rewrite most files and bury your change.

```bash
# Lint
ruff check src/ tests/

# Auto-fix
ruff check --fix src/ tests/

# Types
mypy src/bastion --ignore-missing-imports --no-strict-optional
```

```bash
# Shorthand that means nothing to a reader: ticket numbers, bare commit ids
python scripts/doc-publish-lint.py
```

## What happens to your pull request

This repository is a curated copy. The work happens in a private checkout, and each
publish arrives here as one commit. An accepted pull request is applied there first and
comes back with the next publish. GitHub then shows it as closed, not merged, and the
changelog names you.

## Commit Message Format

Use conventional commit format with a scope:

```
type(scope): description
```

**Types:**
- `feat` -- New feature
- `fix` -- Bug fix
- `refactor` -- Code restructuring without behavior change
- `test` -- Adding or updating tests
- `docs` -- Documentation changes
- `chore` -- Build, CI, or tooling changes

**Examples:**
```
feat(scheduler): add residency-aware cooldown skip
fix(proxy): handle empty request body in streaming mode
test(queue): add priority aging edge cases
docs(api): update lease management examples
```

## Project Structure

| Folder | What it holds |
|---|---|
| `src/bastion/` | The program. The first line of each module says what it does |
| `config/` | The example config that `bastion --init-config` copies |
| `tests/` | The test suite |
| `docs/` | The guides. Start with the [architecture guide](docs/architecture.md); the [decision records](docs/adrs/README.md) say why |

## Adding a New Module

1. Create the file in `src/bastion/` with `from __future__ import annotations` as the first import.

2. Add type hints to all functions.

3. If the module has optional dependencies, use try/except imports with no-op fallbacks (see `metrics.py` for the pattern).

4. Add tests in `tests/test_<module>.py`.

5. If the module adds new configuration options, add the corresponding Pydantic model fields in `models.py` and a row for each in `docs/configuration.md`: its default, what it does, and when somebody would change it. A test compares the page with the models. `config/broker.example.yaml` holds only the ten settings that open that page.

6. Update `docs/architecture.md` if the module introduces a new architectural concept.

## Design Principles

- **In-memory state by default**: Queues, tasks and leases live in memory. SQLite persistence is optional and off by default (`persistence.enabled`). This keeps BASTION simple and fast.
- **Graceful degradation**: The broker runs without any optional package. What needs one (metrics, tracing, the database, the dashboard) is off or says what to install.
- **Transparent proxy**: Existing Ollama clients should work without changes. Where BASTION behaves differently, [Limits](README.md#limits) in the README says so.
