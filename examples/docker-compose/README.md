# BASTION and Ollama with Docker Compose

This folder holds one file, `docker-compose.yml`. It runs Ollama and the published
BASTION image as one stack, and needs no checkout. To build BASTION from the source
instead, use the `docker-compose.yml` at the top of the repository. The rest of the two
files is the same.

It needs an image newer than 0.6.0. Images up to 0.6.0 hold no config and stop at the
start; until a newer one is out, build from the checkout.

## Prerequisites

- Docker with Compose v2
- An NVIDIA GPU with its driver installed
- [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/install-guide.html)
- No Ollama or BASTION outside Docker. To turn off an Ollama service, run
  `sudo systemctl disable --now ollama`. After `stop` alone it comes back with a reboot

## Usage

Make a key first, in the folder with `docker-compose.yml`. The example brings none, and
nothing starts without one:

```bash
(umask 077; echo "BASTION_API_KEYS=$(openssl rand -hex 32)" >> .env)
```

Compose reads `.env` by itself, for every command. Don't commit that file.

```bash
# Start both, and wait until both are "healthy"
docker compose up -d
docker compose ps

# Fetch a model, in the container of Ollama
docker compose exec ollama ollama pull llama3.1:8b

# Ask BASTION, with the key
key=$(sed -n 's/^BASTION_API_KEYS=//p' .env | tail -n 1)
curl -H "Authorization: Bearer $key" http://localhost:11434/broker/status
curl -H "Authorization: Bearer $key" http://localhost:11434/api/generate -d '{
  "model": "llama3.1:8b",
  "prompt": "What is BASTION?",
  "stream": false
}'

# Watch the log, and shut down
docker compose logs -f bastion
docker compose down
```

## Architecture

```
Host port 11434 --> BASTION container --> Ollama container
 (needs the key)     (queue and limits)    (runs the models)
```

BASTION reaches Ollama over the Docker network. Ollama has no port on the host, because
it asks for no key and a request sent there would go around the queue.

Port 11434 is open on every address of the machine, and there is no TLS. To keep it to
this machine, write `"127.0.0.1:11434:11434"` under `ports:`.

## Your own config

Start from the one in the image:

```bash
docker compose cp bastion:/etc/bastion/broker.yaml my-broker.yaml
```

Edit it, uncomment its line under `volumes:` in `docker-compose.yml`, and run
`docker compose up -d` again. After a later edit, run `docker compose restart bastion`:
`up -d` does not notice that the file changed. Leave `server.host` at `"0.0.0.0"`.

BASTION runs as user number 999 in its container and has to be able to read the file.
One written by `bastion --init-config` is private to you. Without keys in it, run
`chmod 644 my-broker.yaml`; with keys, `sudo chown 999 my-broker.yaml`.

The [configuration reference](https://github.com/cypwin/bastion/blob/main/docs/configuration.md)
lists every setting, and the
[deployment guide](https://github.com/cypwin/bastion/blob/main/docs/deployment.md#docker-compose)
covers common faults.
