# Basic Proxy Quickstart

BASTION is a transparent proxy — you install it, move Ollama to a different port,
and everything else works exactly as before. BASTION sits on the standard Ollama
port (11434) and forwards requests to Ollama on 11435.

While BASTION is not running, nothing answers on port 11434, and your programs can't
reach Ollama. The getting started guide shows
[how to go back](../../docs/getting-started.md#going-back).

## 1. Install BASTION

```bash
python3 -m venv ~/bastion-env && source ~/bastion-env/bin/activate
pip install bastion-broker
```

Run the `source` line again in every new terminal.

## 2. Move Ollama to port 11435

**Option A: systemd override (recommended for Linux)**

```bash
sudo mkdir -p /etc/systemd/system/ollama.service.d
sudo tee /etc/systemd/system/ollama.service.d/zz-bastion-port.conf <<EOF
[Service]
Environment="OLLAMA_HOST=127.0.0.1:11435"
EOF
sudo systemctl daemon-reload
sudo systemctl restart ollama
```

**Option B: environment variable (any platform)**

If Ollama runs as a service, turn that off first, or it keeps port 11434:
`sudo systemctl disable --now ollama`. The service has its own model folder, so this
Ollama starts without the models you pulled before.

```bash
OLLAMA_HOST=127.0.0.1:11435 ollama serve
```

## 3. Start BASTION

```bash
bastion
# or: python -m bastion
```

BASTION listens on port 11434 (Ollama's default) and proxies to 11435.

## 4. Use Ollama normally

Everything goes through BASTION transparently:

```bash
ollama run llama3.1:8b "Hello, world!"
ollama list
ollama pull nomic-embed-text
```

## 5. Check broker status

```bash
curl http://localhost:11434/broker/status | jq .
```

This shows loaded models, VRAM usage, queue depth, and scheduler state.
