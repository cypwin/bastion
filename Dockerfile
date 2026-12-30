# ── Build stage ────────────────────────────────────────────────────
FROM python:3.12-slim AS builder

WORKDIR /build
COPY pyproject.toml README.md ./
COPY src/ src/
# The wheel carries the example, for `bastion --init-config`.
COPY config/broker.example.yaml config/

# Install BASTION with persistence extra (aiosqlite)
RUN pip install --no-cache-dir --prefix=/install ".[persistence]"

# ── Runtime stage ──────────────────────────────────────────────────
FROM python:3.12-slim

# Create non-root user. Its number is fixed, so that the docs can name it: whoever
# mounts a private config has to give the file to that number.
RUN groupadd -r -g 999 bastion && useradd -r -u 999 -g bastion -m bastion

# Copy installed packages from builder
COPY --from=builder /install /usr/local

# The config the start command below names. Mount your own over it to change more than
# the environment can. It holds no key: set BASTION_API_KEYS, or the broker stops.
COPY config/broker.docker.yaml /etc/bastion/broker.yaml

# The broker's user must be able to read the config, whatever modes the checkout has.
# Create data directory with correct ownership (volume mount point)
RUN chmod 644 /etc/bastion/broker.yaml && \
    mkdir -p /home/bastion/.local/share/bastion && \
    chown -R bastion:bastion /home/bastion/.local

# Switch to non-root user
USER bastion
WORKDIR /home/bastion

# Default ports: 11434 (proxy), 9999 (admin two-port mode)
EXPOSE 11434 9999

# Health check using stdlib (no curl in slim image)
HEALTHCHECK --interval=10s --timeout=3s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:11434/broker/livez')" || exit 1

ENTRYPOINT ["python", "-m", "bastion"]
# --host is for a mounted config that says 127.0.0.1, as the example does: the container
# would look healthy from inside, and nothing outside it would get in.
CMD ["--config", "/etc/bastion/broker.yaml", "--host", "0.0.0.0"]
