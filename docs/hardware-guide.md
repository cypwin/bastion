# Hardware Guide

## Supported GPUs

BASTION works with NVIDIA GPUs that support CUDA and have working `nvidia-smi`.

### Tested

| GPU | VRAM | Status | Notes |
|-----|------|--------|-------|
| RTX 5090 | 32 GB | Fully tested | Primary development hardware |

### Expected to Work

| GPU Family | VRAM Range | Notes |
|------------|-----------|-------|
| RTX 40-series | 8-24 GB | Consumer desktop, widely available |
| RTX 30-series | 8-24 GB | Previous generation, well-supported |
| RTX 20-series | 8-11 GB | Minimum viable for small models |
| A100 | 40-80 GB | Data center, HBM2e memory |
| A6000 | 48 GB | Professional workstation |
| L40/L4 | 24-48 GB | Inference-optimized data center |

### Not Supported

- **Several cards at once** -- BASTION watches one card. On a machine with more, tell it which one: [Several cards](configuration.md#several-cards)
- **AMD GPUs (ROCm)** -- Ollama supports ROCm but BASTION's GPU monitoring uses nvidia-smi
- **Apple Silicon** -- Ollama runs natively, but BASTION can't read the graphics chip: it uses nvidia-smi
- **Intel Arc** -- not tested, no driver integration
- **CPU-only** -- there is no card to budget or to watch

Without `nvidia-smi`, BASTION still starts, but nothing watches the hardware. It
assumes a card of 8 GB and keeps 6 GB of that free, so it refuses every model that needs
more than 2 GB. To change that, set `gpu.total_vram_gb` in `broker.yaml` yourself.

## VRAM Requirements

### How VRAM Budget Works

BASTION keeps a part of your total VRAM free:

```
Usable VRAM = total_vram_gb - max(headroom_gb, hardware_margin_gb) - non_ollama_reserve_gb
```

By default that is the card's size less 6 GB. The headroom covers: OS display, CUDA runtime, KV cache growth during inference, and a safety margin. All four are set under `gpu:` in `broker.yaml`; the [Configuration Guide](configuration.md) explains them.

There is a second check on the card itself. A model loads only when `nvidia-smi` reports its size plus `gpu.hardware_margin_gb` (default 2 GB) as free. On an 8 GB card both settings have to be smaller.

BASTION books a model at the `vram_gb` you declare. Without one it takes the size of the model file times 1.25, so an 8B model counts as about 6 GB. `bastion --validate` names the installed models that do not fit.

### Model Size vs VRAM

Rough estimates for quantized (Q4_K_M) models:

| Parameter Count | Approximate VRAM | Example Models |
|----------------|-----------------|----------------|
| 1-3B | 1-2 GB | qwen3:1.7b, llama3.2:1b, phi-3:mini |
| 7-8B | 4-5 GB | llama3.1:8b, mistral:7b, qwen3:8b |
| 13-14B | 8-10 GB | llama2:13b, qwen3:14b |
| 30-34B | 18-20 GB | codellama:34b |
| 70B | 38-42 GB | llama3.1:70b (needs 48+ GB GPU) |

### Configuration by GPU Size

These figures are starting points. Only the RTX 5090 was tested.

#### 8 GB GPU (RTX 3060 8GB, RTX 4060)

```yaml
gpu:
  total_vram_gb: 0     # auto-detect
  headroom_gb: 2       # smaller headroom for small GPUs
  hardware_margin_gb: 1  # with the default 2, an 8B model never finds enough free memory

scheduler:
  cooldown_seconds: 10.0               # longer pause; the swap brake keeps 8 s anyway
  swap_rate_warn_threshold: 3          # more conservative
  swap_rate_critical_threshold: 4
  max_concurrent_dispatches: 1         # single dispatch only
```

Recommendation: stick to one 7B model. Multi-model workflows will queue heavily.

#### 12 GB GPU (RTX 3060 12GB, RTX 4070)

```yaml
gpu:
  total_vram_gb: 0     # auto-detect
  headroom_gb: 3

scheduler:
  cooldown_seconds: 2.5
  swap_rate_warn_threshold: 3
  swap_rate_critical_threshold: 5
  max_concurrent_dispatches: 2
```

Can run one 7-8B model comfortably, or two small (1-3B) models concurrently.

#### 16 GB GPU (RTX 4060 Ti 16GB, RTX 4080)

```yaml
gpu:
  total_vram_gb: 0     # auto-detect
  headroom_gb: 4
```

Leaves 12 GB for models: one 14B model, or two 7-8B models.

#### 24 GB GPU (RTX 3090, RTX 4090)

```yaml
gpu:
  total_vram_gb: 0     # auto-detect
  headroom_gb: 6       # default

scheduler:
  cooldown_seconds: 2.0
  swap_rate_warn_threshold: 4
  swap_rate_critical_threshold: 6
  max_concurrent_dispatches: 3
```

Sweet spot for multi-model workflows. Can run 2-3 models (7-8B each) concurrently within budget.

#### 32+ GB GPU (RTX 5090, A6000)

```yaml
gpu:
  total_vram_gb: 0     # auto-detect
  headroom_gb: 8

scheduler:
  cooldown_seconds: 2.0
  swap_rate_warn_threshold: 4
  swap_rate_critical_threshold: 6
  max_concurrent_dispatches: 3
```

Room for larger models (13-14B) or multiple 7-8B models simultaneously.

## Running bastion --validate

The pre-flight validator checks your GPU hardware automatically:

```bash
bastion --validate
```

This reports your GPU name, VRAM and driver version, the limits BASTION will apply with your config, and the installed models that do not fit. See [Getting Started](getting-started.md#7-validate-your-setup) for full details.

## Running bastion --stress-test

To see whether your card gets too hot when models are swapped:

```bash
bastion --stress-test
```

BASTION must be running, and Ollama needs two models under 5 GB that write text. A
model for embeddings does not count. If you start BASTION with `--config`, give the
test the same option. It has five phases: idle readings, one load, swaps with a
shorter pause in each step, a steady load, and cooling down. It stops swapping at 90 %
of your own `gpu.max_temperature_c`, or when a request fails.

| What happened | What is written to `gpu-profile.yaml` | What changes |
|---|---|---|
| Every step went well | No new limit | Nothing. Your limits stay as they are |
| A later step was too much: the card got near your limit, or Ollama failed to load a model | The swap rate of the step before | From its next start, BASTION swaps no faster than that over time |
| The slowest step was too much | Nothing | Nothing. Improve the cooling, or lower `scheduler.swap_brake.refill_per_minute` yourself |
| A request failed for another reason, such as no answer in time or a busy Ollama | Nothing | Nothing. That says nothing about your card. Try again when no other program uses BASTION |

The limits of an earlier profile hold during the test, too. If the old swap rate held
the test back at every step, it stays. Any other old limit that the test did not find is
shown with both figures, and goes only if you say yes. It may have slowed the test, so a
run without trouble is no proof against it. If the test finds another config
than the one BASTION runs with, it can't work out these figures, and all old limits
stay.

BASTION reads the profile from its own config folder: `$BASTION_CONFIG_DIR`, else
`~/.config/bastion/` of the user it runs as. If it runs as another user, or in a container,
copy `gpu-profile.yaml` there; its log names the profile when it starts.

The test can't find out that your card could do more. It works through BASTION, so
the swap brake limits it too. It says nothing about power, memory headroom or how
many models can run side by side. To raise a limit, set it in `broker.yaml`.

**Warning:** The test loads and unloads models on purpose. Save all work and close other GPU-intensive applications before running.

## Overheating and Thermal Safety

BASTION monitors GPU temperature via nvidia-smi. When the temperature exceeds `gpu.max_temperature_c` (default: 83C), queued work waits until the GPU cools down, and requests that skip the queue get a 503.

To monitor temperature:

```bash
curl http://localhost:11434/broker/status | python3 -m json.tool | grep temperature
```

To adjust the threshold:

```yaml
gpu:
  max_temperature_c: 80   # lower for extra safety margin
```

Power works the same way, against `gpu.max_power_watts`. Unset, it is the power limit the card reports, or 300 W if it reports none.
