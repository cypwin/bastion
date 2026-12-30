# Changelog

All notable changes to `bastion-client` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

This package versions independently of the `bastion-broker` server. It tracks
BASTION's HTTP API rather than the broker's release number — see
[Compatibility](README.md#compatibility).

## [Unreleased]

### Added
- `api_key` and `admin_url`, for a broker that asks for a key or has an admin port of its
  own. Until now the client could not reach either in full.
- `BastionError`, with the broker's own reason, its `reason_code` and `retry_after`. It is
  an `httpx.HTTPStatusError`, so code that catches that keeps working.
- `VRAMInfo.gpu_state`: `ok`, `unknown` or `unmonitored`.

### Changed
- `check_vram()` gives `None` for a figure the broker does not have. It gave 0, so a card
  that can't be read looked like an empty one.
- A second try waits as long as the broker asks. When the broker won't load the model, there
  is no second try, and the error comes at once.

### Removed
- The tier names `council`, `extraction`, `analysis`, `embedding` and `indexing`. Use
  `interactive`, `agent`, `pipeline` or `background`. As before, a name the client does not
  know counts as `agent`.

## [0.2.0] - 2026-08-05

Installed from a checkout. This version was not uploaded to PyPI.

### Added
- `BastionClient` — async client over `httpx.AsyncClient` covering `infer`,
  `chat`, `embed`, `declare_intent`, and `check_vram`, with automatic
  priority-tier injection via the `X-Broker-Priority` header.
- `SyncBastionClient` — synchronous wrapper running a dedicated event loop on
  a background thread, so it is safe to call from code that already has a
  running loop.
- Retry with backoff on transport errors, configurable via `max_retries` and
  `retry_delay`.
- Pydantic response models: `IntentResponse`, `VRAMInfo`, `InferenceResult`.
- `py.typed` marker — the package is fully annotated and now declares it, so
  downstream `mypy`/`pyright` honour the types.
- PyPI classifiers and project URLs.

### Known limitations
- Streaming is not supported; `infer(stream=True)` raises `ValueError`.
  Use the raw `httpx` client for NDJSON passthrough.
- `infer()` and `chat()` return the broker's raw JSON as `dict[str, Any]`
  rather than a parsed model.
- Single-developer, best-effort support; n=1 testing.
