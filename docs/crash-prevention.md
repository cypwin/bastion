# Crash Mitigation: the reboots I saw, and what BASTION does about them

> **n=1 caveat — read first.** Everything below comes from a single machine:
> my RTX 5090 (32 GB) workstation. I hit repeatable hard reboots under rapid
> Ollama model cycling, changed how models are loaded and scheduled, and the
> reboots stopped. That is the whole evidence base — one machine, no controlled
> A/B, no second reproduction. **The causal mechanism is hypothesized, not
> established.** Documented Blackwell-class reboot causes are power delivery,
> GSP/driver faults, and Xid 79/119/154 events; I could not isolate which (if
> any) applied here. Treat the swap-rate numbers as what I observed on this one
> box, not as general thresholds. An instrumented before/after benchmark is
> planned to test this properly; until it lands, this is an engineering
> hypothesis that happened to fix my problem.

## The failure mode (as I observed it)

Running rapid model load/unload cycling on my GPU — swapping one model out and
another in repeatedly — produced hard reboots. After roughly 60 rapid swaps in
a short window (about 8–9 per minute sustained) the machine rebooted. It never
happened in single-model workloads; it appeared when several agents or
pipelines shared the one GPU and requested different models in quick
succession.

My working hypothesis is that memory-mapped model loading is involved (see
below), but I want to be clear that this is a hypothesis I could not prove on a
single machine.

## Memory-mapped loading (the hypothesis)

When Ollama loads a model, it can use either of two strategies:

- **mmap (memory-mapped)**: Map the model file directly into virtual address space. The OS pages data in from disk on demand via PCIe DMA transfers. Fast startup, but each load triggers bus-mastered DMA from storage to GPU memory.

- **Direct read**: Read the model file into allocated GPU memory sequentially. Slower startup, but more predictable memory behavior.

Ollama defaults to `mmap = true`. The only way to control this is per-request via the `use_mmap` option in the API request body. There is no environment variable, no config file option, and no command-line flag.

With mmap enabled, each model load triggers PCIe bus-mastered DMA transfers. My
hypothesis is that rapidly cycling models turns these into sustained power
transients on the PCIe bus, and that *something* downstream — plausibly VRM
thermal limits, CUDA memory fragmentation, or PSU transient response, I could
not tell which — hits a protection threshold. I am hypothesizing the chain, not
asserting it.

## Swap-rate observations (this machine only)

On my machine I saw a rough relationship between model swap frequency and
stability. These are single-machine observations, not validated thresholds:

| Swap Rate | Behavior I observed |
|-----------|---------------------|
| < 4 swaps/min | Stable operation |
| 4-6 swaps/min | Occasional GPU driver slowdowns |
| 6-8 swaps/min | nvidia-smi timeouts begin appearing |
| > 8 swaps/min | System rebooted within 4-6 minutes |

The point where it broke was not a hard line — it moved with model sizes, VRAM
pressure, and ambient conditions. BASTION's rate limiter uses conservative
thresholds well below where I saw trouble.

## What BASTION does

BASTION addresses the problem with four complementary layers. Each is an
honest description of what the code does; whether they *prevent* crashes on
hardware other than mine is untested.

### 1. use_mmap:false Injection

A request that does not already specify `use_mmap` gets `use_mmap: false` injected into the `options` dictionary (when the shipped `request_overrides.use_mmap=false` default applies); a client that explicitly sets `use_mmap` is left as-is. This is implemented in the proxy layer and applies to all Ollama API calls (`/api/generate`, `/api/chat`, `/api/embed`).

This removes the demand-paged DMA pattern I hypothesize was the trigger. With mmap disabled, model loading uses sequential reads instead of demand-paged DMA, producing a smoother and more predictable power draw.

Clients do not need to cooperate -- the injection is transparent for any request that does not already set `use_mmap`.

### 2. VRAM Budget Enforcement

BASTION maintains a VRAM budget (derived from `gpu.total_vram_gb` minus `gpu.headroom_gb`) that reserves headroom for OS overhead, display, CUDA runtime, and KV cache growth. The VRAMManager uses an assume/confirm/forget pattern to eliminate TOCTOU races:

- **Reserve**: Deduct estimated VRAM atomically before starting an async model load
- **Confirm**: Mark the reservation as allocated after successful load
- **Release**: Return reserved VRAM to the pool on failure or TTL expiry

This avoids VRAM overcommit, which compounds the swap problem by forcing the system to cycle models more frequently as memory pressure increases.

### 3. Serialized Model Scheduling

The scheduler serializes model swap operations. Only one model transition (load or unload) can happen at a time. Concurrent inference to already-loaded models is allowed, but new model loads are queued and dispatched one at a time.

This avoids the pattern I consider most dangerous: multiple concurrent model loads competing for VRAM and PCIe bandwidth simultaneously.

The affinity queue groups requests by model, reducing total swap count from O(N * M) (N requests across M models) to O(M) by batching same-model requests together.

### 4. Cooldown Periods

A mandatory cooldown period (default 2 seconds) is enforced between model transitions. The cooldown is dynamic and escalates based on recent swap frequency:

```
Normal   (< 4 swaps/min):  2.0s cooldown
Warning  (4-5 swaps/min):  5.0s cooldown
Critical (>= 6 swaps/min): 10.0s cooldown
```

The swap rate limiter uses a rolling window of swap timestamps to calculate the current rate. Level transitions are logged for operational visibility.

For co-resident models (already loaded in VRAM), the cooldown is skipped entirely -- switching between loaded models does not trigger a model load.

## Monitoring: What to Watch

BASTION exposes several signals relevant to stability:

### nvidia-smi Timeout
The GPU lockup detector runs `nvidia-smi` on a configurable interval (default 10 seconds) with a 5-second timeout. A timeout suggests the GPU driver is wedged, which I saw precede reboots. Three consecutive timeouts trigger automatic scheduler drain.

### Swap Rate
The `/broker/status` endpoint reports `total_model_swaps`. A sustained rate above 4 swaps/minute warrants investigation. The Prometheus metric `bastion_model_swap_total` enables alerting on swap rate.

### VRAM Utilization
Monitor `bastion_vram_used_bytes` relative to the configured budget. Sustained operation above 90% of budget increases eviction frequency.

### GPU Temperature
On my machine, higher temperatures seemed to narrow the margin before trouble. The watchdog pauses scheduling when temperature exceeds the configured threshold.

### Circuit Breaker State
A circuit breaker in `open` state means Ollama is unreachable. Requests during this period are fast-failed with 503 rather than piling up in the queue. The breaker transitions through `half-open` (probe with one request) before returning to `closed`.

## Summary

On my single RTX 5090 workstation, rapid model cycling caused hard reboots, and
the mitigations here stopped them. The hypothesis is that the trigger is the
cumulative effect of demand-paged DMA under memory-mapped model loading, not any
single load — but that mechanism is unproven. BASTION's response is
defense-in-depth: disabling mmap at the request level, enforcing a VRAM budget
to reduce eviction pressure, serializing model transitions, and escalating
cooldown based on observed swap rate. Whether this generalizes beyond my machine
is exactly what the planned before/after benchmark is meant to find out.
