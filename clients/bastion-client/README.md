# bastion-client

Python client library for the [BASTION](https://github.com/cypwin/bastion) GPU/LLM broker.

## Installation

```bash
pip install bastion-client
```

Or from a checkout — the Python examples in the top-level `examples/`
directory (`python-client/`, `priority-tiers/`) `import bastion_client`, so
running those from source requires this step:

```bash
cd clients/bastion-client && pip install -e .
```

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

Synchronous callers can use `SyncBastionClient`, which runs its own event loop
on a background thread — so it is safe to call even from code that already has
a loop running:

```python
from bastion_client import SyncBastionClient

with SyncBastionClient() as client:
    result = client.infer("llama3.1:8b", "Hello", tier="agent")
    print(result["response"])
```

## Requirements

- Python 3.11+
- BASTION running on `http://127.0.0.1:11434`

## Compatibility

This package versions independently of `bastion-broker` and tracks BASTION's
**HTTP API**, not the broker's release number. It is developed against
`bastion-broker >= 0.5.0`. Across breaking API changes, pin both together:

```
bastion-broker==0.5.*
bastion-client==0.2.*
```

## Scope and non-goals

A thin async HTTP client for BASTION's proxy + admin API — inference, priority
tiers, and broker status. It is **not** a general Ollama client and does not
reimplement Ollama's API surface; talk to Ollama directly for that.

## Known Limitations

- Requires a running BASTION instance — there is no embedded broker.
- Streaming is not supported: `infer(stream=True)` raises `ValueError`. Use a
  raw `httpx` client if you need BASTION's NDJSON passthrough.
- `infer()` and `chat()` return the broker's raw JSON as `dict[str, Any]`
  rather than a parsed model.
- Tracks BASTION's API version; pin the client and broker together across
  breaking changes (see [Compatibility](#compatibility)).
- Single-developer, best-effort support; n=1 testing.
