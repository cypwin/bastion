# bastion-client

Python client library for the [BASTION](https://github.com/cypwin/bastion) GPU/LLM broker.

## Installation

The package is not on PyPI yet. If you find a `bastion-client` there, it is not this one.
Install it from a checkout, in a virtual environment:

```bash
git clone https://github.com/cypwin/bastion.git
pip install ./bastion/clients/bastion-client
```

The Python examples in the top-level `examples/` directory (`python-client/`,
`priority-tiers/`) need it too.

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

## Another address, a key, an admin port

```python
BastionClient(
    base_url="http://gpu-box:11434",    # default: http://localhost:11434
    api_key="...",                      # a broker on another machine always asks for one
    admin_url="http://gpu-box:9999",    # only if BASTION runs with --admin-port
)
```

## When a request is refused

A refusal raises `BastionError`. Its text is the broker's own reason, `reason_code` its
short name, and `retry_after` the seconds the broker asks you to wait, if it named any.
`BastionError` is an `httpx.HTTPStatusError`, so code that catches that still works.

`infer()`, `chat()` and `embed()` ask up to three times and wait as long as the broker asks;
[Timeouts and second tries](#timeouts-and-second-tries) says when. They raise at once when
the wait would be longer than `timeout`, and when the broker won't load the model.
`reason_code` is then one of these:

- `vram_budget_exceeded`: the model needs more memory than the broker may ever give it.
- `swap_brake_shed`: the broker keeps this model out for a while, by default two minutes.
  Models that stay loaded leave no room for it, or somebody unloaded it by force. `retry_after` gives the seconds that are left, and whether to wait is up to you.

`check_vram()` gives `None` for a figure the broker does not have. Look at `gpu_state`
first: `ok` means that the card was read, and `unknown` that it can't be. A 0.6 broker does
not send it.

## Requirements

- Python 3.11+
- A running BASTION

## Compatibility

This package versions independently of `bastion-broker` and tracks BASTION's
**HTTP API**, not the broker's release number. It is tested with `bastion-broker` 0.6 and
0.7. To keep the broker within that range:

```bash
pip install "bastion-broker>=0.6,<0.8"
```

## Scope and non-goals

A thin async HTTP client for BASTION's proxy + admin API — inference, priority
tiers, and broker status. It is **not** a general Ollama client and does not
reimplement Ollama's API surface; talk to Ollama directly for that.

## Timeouts and second tries

The client waits up to 660 seconds for an answer. That is longer than BASTION takes
with its default limits: 300 seconds in the queue and 300 for the answer. If you raise
`queue_timeout_seconds` or `inference_timeout_seconds` in the broker, raise `timeout`
here too.

`infer()`, `chat()` and `embed()` try again when they can't reach the broker, and when
it turns a request away (503) or gives it up in the queue (504), three times in all.
They do not try again after a timeout, a 502, or a 504 from a reverse proxy in front of
BASTION: the model may have run already, or may still be running.

## Known Limitations

- Requires a running BASTION instance — there is no embedded broker.
- Streaming is not supported: `infer(stream=True)` raises `ValueError`. Use a
  raw `httpx` client if you need BASTION's NDJSON passthrough.
- `infer()` and `chat()` return the broker's raw JSON as `dict[str, Any]`
  rather than a parsed model.
- Tracks BASTION's API version; keep the broker within the range it is tested with (see
  [Compatibility](#compatibility)).
- Single-developer, best-effort support; n=1 testing.
