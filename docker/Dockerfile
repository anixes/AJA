# syntax=docker/dockerfile:1.6
# ── Stage 1: Builder ─────────────────────────────────────────────────────────
FROM python:3.11-slim AS builder

WORKDIR /build

COPY pyproject.toml ./
COPY packages/ ./packages/
COPY libs/ ./libs/

# Build pure-Python universal wheels
RUN pip wheel --no-deps --wheel-dir /build/dist . ./packages/aja-copilot

# ── Stage 2: Runtime ─────────────────────────────────────────────────────────
FROM python:3.11-slim AS runtime

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user
RUN useradd --create-home --shell /bin/bash aja
WORKDIR /app
RUN chown aja:aja /app

COPY --from=builder /build/dist /app/dist
COPY --chown=aja:aja providers.json /app/providers.json

RUN set -ex && \
    WHEEL=$(ls /app/dist/aja-[0-9]*.whl | head -1) && \
    test -n "${WHEEL}" && \
    pip install --no-cache-dir --find-links /app/dist "${WHEEL}[vps,copilot]"

ENV AJA_DATA_DIR=/data/aja
RUN mkdir -p /data/aja && chown aja:aja /data/aja

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD aja healthcheck --quick || exit 1

USER aja
CMD ["aja", "serve"]
