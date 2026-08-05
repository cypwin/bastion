# Changelog

All notable changes to `bastion-client` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

This package versions independently of the `bastion-broker` server. It tracks
BASTION's HTTP API rather than the broker's release number — see
[Compatibility](README.md#compatibility).

## [Unreleased]

## [0.2.0] - 2026-08-05

First published release. The package existed in-tree before this and was
installed from source; this is its first appearance on PyPI.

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
