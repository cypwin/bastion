# bastion-client

Python client library for the [BASTION](https://github.com/cypwin/bastion) GPU/LLM broker.

## Installation

> **Note:** This package is not yet published to PyPI. To use it, install from source:
> ```
> cd clients/bastion-client && pip install -e .
> ```
> The Python examples in the top-level `examples/` directory
> (`python-client/`, `priority-tiers/`) `import bastion_client`, so they
> require this local `pip install -e .` step.

## Quick start

```python
from bastion_client import BastionClient
import asyncio

async def main():
    async with BastionClient() as client:
        result = await client.infer(
            "llama3.1:8b",
            "Explain what a GPU broker does in one sentence.",
            tier="interactive",
        )
        print(result["response"])

asyncio.run(main())
```

## Requirements

- Python 3.11+
- BASTION running on `http://127.0.0.1:11434`

## Scope and non-goals

A thin async HTTP client for BASTION's proxy + admin API — inference, priority
tiers, and broker status. It is **not** a general Ollama client and does not
reimplement Ollama's API surface; talk to Ollama directly for that.

## Known Limitations

- Requires a running BASTION instance — there is no embedded broker.
- Async-only (`httpx.AsyncClient`); no synchronous wrapper yet.
- Tracks BASTION's API version; pin the client and broker together across
  breaking changes.
- Single-developer, best-effort support; n=1 testing.
