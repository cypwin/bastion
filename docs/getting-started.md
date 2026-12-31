# Getting Started

Step-by-step guide to install and run BASTION. If you prefer containers, go to
[Run It in Docker Instead](#run-it-in-docker-instead).

## Try It First, Without Changing Anything

BASTION can run beside the Ollama you already have. Ollama stays on port 11434, your
programs keep using it, and BASTION listens on a spare port, 11500. You need Python 3.11
or newer and an Ollama with a model in it.

By default BASTION keeps 6 GB of the card free. On a card with less than 12 GB, too little
is left for a model like `llama3.1:8b`, and BASTION refuses it. If yours is that small,
do this first. On an 8 GB card it leaves 6 GB for models:

```bash
mkdir -p "$HOME/bastion-try/config"
echo 'gpu: {headroom_gb: 2, hardware_margin_gb: 1}' > "$HOME/bastion-try/config/broker.yaml"
```

Now install BASTION and start it. On Ubuntu and Debian, the first line needs the package
`python3-venv`. The last three lines are one command. For this run, it puts BASTION's own
files into the same folder:

```bash
python3 -m venv "$HOME/bastion-try"
"$HOME/bastion-try/bin/pip" install bastion-broker

BASTION_CONFIG_DIR="$HOME/bastion-try/config" \
BASTION_DATA_DIR="$HOME/bastion-try/data" \
"$HOME/bastion-try/bin/bastion" --port 11500 --ollama-port 11434
```

Leave it running. In another terminal, send something through it, with a model you have:

```bash
OLLAMA_HOST=127.0.0.1:11500 ollama run llama3.1:8b "Hello"
curl http://127.0.0.1:11500/broker/status
```

Two things to know about this try:

- Only what you send to port 11500 goes through BASTION. Programs on port 11434 still
  reach Ollama directly, so BASTION neither queues nor limits them.
- It is the same Ollama and the same card. Until you send a request, BASTION only reads
  from Ollama. After that it loads the model you ask for, and to make room it may unload
  one that another program has loaded.

To stop, press Ctrl+C. To remove BASTION again, delete the folder:
`rm -r "$HOME/bastion-try"`. If you like it, go on with the real setup below.

## 1. System Requirements

- **Linux** (Ubuntu 24.04+, Debian 12+, Fedora 38+, Arch, or equivalent)
- **Python 3.11** or newer. Ubuntu 22.04 brings 3.10, so there you need a newer one first
- **NVIDIA GPU** with proprietary drivers installed
- **nvidia-smi** responding (test: `nvidia-smi`)
- **2 GB free disk space** (for models)

## 2. Install Ollama

Download and install Ollama from [ollama.com/download](https://ollama.com/download):

```bash
curl -fsSL https://ollama.com/install.sh | sh
```

Verify the installation:

```bash
ollama --version
```

Expected output:

```
ollama version 0.x.x
```

If this fails, see [Troubleshooting: Ollama Connection Issues](troubleshooting.md#ollama-connection-issues).

## 3. Move Ollama to Port 11435

BASTION needs to claim port 11434 (the standard Ollama port) so existing clients connect through it transparently. Ollama must move to port 11435.

**From here on, your programs depend on BASTION.** Whenever it is not running, nothing
answers on port 11434, and they can't reach Ollama. [Going Back](#going-back) undoes the
move.

### Option A: systemd override (recommended)

This adds a file of its own. What you set with `systemctl edit ollama` stays as it is.

```bash
sudo mkdir -p /etc/systemd/system/ollama.service.d/
sudo tee /etc/systemd/system/ollama.service.d/zz-bastion-port.conf > /dev/null << 'EOF'
[Service]
Environment="OLLAMA_HOST=127.0.0.1:11435"
EOF
sudo systemctl daemon-reload
sudo systemctl restart ollama
```

### Option B: Manual

The installer from step 2 sets Ollama up as a service. Turn it off first, or it keeps port
11434 and you end up with two Ollamas:

```bash
sudo systemctl disable --now ollama
OLLAMA_HOST=127.0.0.1:11435 ollama serve
```

Leave it running and go on in another terminal. The service keeps its models in a folder
of its own, so this Ollama does not list the ones you pulled before. Pull them again in the
next step.

### Verify

```bash
curl http://localhost:11435
```

Expected output:

```
Ollama is running
```

If this fails, see [Troubleshooting: Ollama Connection Issues](troubleshooting.md#ollama-connection-issues).

## 4. Pull a Model

The `ollama` command looks for Ollama on port 11434, and nothing listens there until you
start BASTION in step 8. Until then, tell it where Ollama is:

```bash
OLLAMA_HOST=127.0.0.1:11435 ollama pull llama3.1:8b
```

Verify it is installed:

```bash
OLLAMA_HOST=127.0.0.1:11435 ollama list
```

Expected output:

```
NAME            ID           SIZE    MODIFIED
llama3.1:8b     ...          4.7 GB  ...
```

Browse available models at [ollama.com/library](https://ollama.com/library).

## 5. Install BASTION

Current Ubuntu and Debian refuse `pip install` outside a virtual environment, so make one.
That needs the package `python3-venv` there:

```bash
git clone https://github.com/cypwin/bastion.git
cd bastion
python3 -m venv "$HOME/bastion-env"
source "$HOME/bastion-env/bin/activate"
pip install .
```

In every new terminal, run the `source` line again before you use `bastion`.

Verify the installation:

```bash
python -m bastion --help
```

## 6. Generate Configuration

Generate a starter config file:

```bash
bastion --init-config
```

This creates `~/.config/bastion/broker.yaml` with the defaults. The size of your
card is not in it: BASTION reads that from `nvidia-smi` at each start.

By default 6 GB of the card stay free. On a card below 24 GB that leaves little for
models, so change it under `gpu:` in the file:

| Card | Setting | Left for models |
|------|---------|-----------------|
| 8 GB | `headroom_gb: 2` and `hardware_margin_gb: 1` | 6 GB |
| 12 GB | `headroom_gb: 3` | 9 GB |
| 16 GB | `headroom_gb: 4` | 12 GB |

An 8B model is booked at about 6 GB.

Issue an auth token (recommended; required before any non-loopback bind):

```bash
bastion init
```

This writes `~/.config/bastion/token` (mode 0600). Loopback setups work
without it — the default bind is `127.0.0.1` and loopback requests are
auth-exempt. See the [Security Guide](security.md) for the full auth
model (ADR-006).

Next, discover your installed Ollama models:

```bash
bastion --detect-models
```

This prints a YAML `models:` section to paste at the end of your `broker.yaml`. The
file can hold only one such section. If yours has the line `models: {}`, delete it.

The sizes are estimates: the size of the model file times 1.25. BASTION books the
same figure for a model that is not listed, so this step is optional. It pays off
when you replace an estimate with a measured value. Go by what `nvidia-smi` shows for the
model while it is loaded; the figure in `ollama ps` can be far too low.

### Set the context size

BASTION runs a request that names no context size at 4,096 tokens, whatever the model file or `OLLAMA_CONTEXT_LENGTH` says. This holds for `/api` and for `/v1/chat/completions`, `/v1/completions` and `/v1/embeddings`. Ollama cuts a longer prompt without an error: a chat forgets how it began, a long text loses a part. Raise the size for a model that you give long texts:

```yaml
models:
  "llama3.1:8b":
    vram_gb: 9.0            # a larger context takes more memory
    default_num_ctx: 32768
```

For models that are not listed under `models:`, set `request_overrides.default_num_ctx`. A program can also send its own `num_ctx` in `options`.

Many coding agents use `/v1/messages` or `/v1/responses`. These two routes and the old `/api/embeddings` skip the queue, and BASTION sends no size there. The model file decides (`PARAMETER num_ctx 32768`), then `OLLAMA_CONTEXT_LENGTH` in Ollama's environment. The same goes for an agent task (`/a2a`) that names no `num_ctx` in its `options`.

## 7. Validate Your Setup

Run the pre-flight validator to check that everything is configured correctly:

```bash
bastion --validate
```

Expected output:

```
BASTION Pre-flight Check
========================

[PASS] Python version: 3.11.x
[PASS] NVIDIA GPU: NVIDIA GeForce RTX 4090, 24576 MB VRAM, driver 565.x
[PASS] Limits: 18.0 GB for models (24.0 GB card less gpu.headroom_gb 6); work waits above 83 C or 450 W; about 2.5 model swaps a minute in the long run; BASTION's defaults were chosen on one RTX 5090 and not measured on this card
[PASS] Ollama: reachable on 127.0.0.1:11435
[PASS] Installed models: 3 model(s): llama3.1:8b, mistral:7b, qwen3:1.7b
[PASS] Model registry: all 3 installed model(s) declared in models[]
[PASS] Built-in context: no installed model runs a built-in context above 8192 tokens unbounded
[PASS] Context size: 4096 tokens for a request that names no num_ctx, ...
[PASS] Model sizes: all 3 installed model(s) fit the 18.0 GB for models
[PASS] OpenAI routes: ...
[WARN] Model management: open to every local process: ...
[PASS] Port: 11434: available
[PASS] Start: may listen on 127.0.0.1:11434
[PASS] Config: ~/.config/bastion/broker.yaml valid
[PASS] Permissions: GPU device nodes accessible
```

`Limits` shows what the broker will apply with this config. `Model sizes` names the
models that it would refuse, or that would wait for room until they time out, and says
which setting to change.

If any check fails, see [Troubleshooting](troubleshooting.md) for specific fixes.

## 8. Start BASTION

```bash
# With default config
bastion

# With a specific config file
bastion --config path/to/broker.yaml

# Two-port mode (proxy on :11434, admin on :9999)
bastion --admin-port 9999
```

You should see:

```
INFO bastion: Starting BASTION on 127.0.0.1:11434 -> Ollama at 127.0.0.1:11435
```

### As a systemd service

```bash
sudo cp systemd/bastion.service.example /etc/systemd/system/bastion.service
# Edit it first: replace every <PLACEHOLDER> (systemd/README.md lists them)
sudo systemctl daemon-reload
sudo systemctl enable --now bastion
```

## 9. Verify It Works

```bash
# Goes through BASTION to Ollama, which answers with its version
curl http://localhost:11434/api/version

# Check broker status
curl http://localhost:11434/broker/status | python3 -m json.tool

# Use Ollama normally -- everything is transparent
ollama run llama3.1:8b "Hello, world!"
```

## Run It in Docker Instead

Two containers take the place of steps 2 to 8: one runs Ollama, the other BASTION.
You need the NVIDIA driver, Docker with Compose v2, and the
[NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/install-guide.html).

**Get the files.** Turn off any Ollama or BASTION outside Docker. They would use the
same card, and one of them usually holds port 11434. After `stop` alone, a service comes
back with the next reboot, beside the containers.

```bash
git clone https://github.com/cypwin/bastion.git
cd bastion
sudo systemctl disable --now ollama       # only if you have this service
sudo systemctl disable --now bastion      # only if you have this one
```

`sudo systemctl enable --now` with the same name brings a service back.

**Make a key.**

```bash
(umask 077; echo "BASTION_API_KEYS=$(openssl rand -hex 32)" >> .env)
```

In a container BASTION has to listen on every address, or nothing outside the
container could reach it. It does not start like that without a key, and the example
brings none. If you forget it, `docker compose up` stops and tells you to set
`BASTION_API_KEYS`. Compose reads `.env` by itself, and git ignores that file.

**Start both, and fetch a model.** The first start builds the image.

```bash
docker compose up -d
docker compose ps                                              # wait for "healthy", twice
docker compose exec ollama ollama pull llama3.1:8b
docker compose exec bastion python -m bastion --validate       # are the card and Ollama seen?
```

**Ask, with the key.**

```bash
key=$(sed -n 's/^BASTION_API_KEYS=//p' .env | tail -n 1)
curl http://localhost:11434/api/generate -H "Authorization: Bearer $key" \
  -d '{"model": "llama3.1:8b", "prompt": "Hello", "stream": false}'
```

Every program outside the container has to send the key like this, also on the same
machine. Clients made for OpenAI's API send it when you enter it as their API key, with
`http://localhost:11434/v1` as the address. The `ollama` command can't send it. Use it
inside its own container, as above, and only to manage models: what it runs there goes
around BASTION's queue.

The [Deployment Guide](deployment.md#docker-compose) covers your own config file and
common faults. To run the published image without a checkout, see the
[Compose example](../examples/docker-compose/README.md).

## What's Next?

- [Configuration Guide](configuration.md) -- tune for your hardware
- [Hardware Guide](hardware-guide.md) -- check GPU compatibility and VRAM requirements
- [Operations Guide](operations.md) -- monitoring, restart, day-2 management
- [Troubleshooting](troubleshooting.md) -- common issues and fixes
- [Security Guide](security.md) -- authentication, TLS, network isolation

## Going Back

Stop BASTION first, because it holds the port that Ollama returns to. Press Ctrl+C in its
terminal, or turn its service off with `sudo systemctl disable --now bastion` (a user
service: `systemctl --user disable --now bastion`). Then give Ollama its port back:

```bash
sudo rm /etc/systemd/system/ollama.service.d/zz-bastion-port.conf
sudo systemctl daemon-reload
sudo systemctl restart ollama
curl http://localhost:11434          # Ollama is running
```

- **If you took Option B in step 3:** there is no such file. Stop your `ollama serve`, and
  turn the service on again with `sudo systemctl enable --now ollama`.
- **If you followed an older version of this guide:** the port is set in `override.conf` in
  the same folder. Take its `OLLAMA_HOST` line out, and keep the rest if it is yours.

Your programs reach Ollama directly again. You can remove BASTION as well. The first line
deletes the program, the second its config, token and logs:

```bash
rm -r "$HOME/bastion-env"
rm -r "$HOME/.config/bastion" "$HOME/.local/share/bastion"
```

A service also leaves its unit file, `bastion.service`, where you copied it. A system
service may have its data in `/var/lib/bastion`. Your models belong to Ollama and stay.
