# AJA Documentation Index

AJA is a local-first personal AI operator and durable execution runtime built for terminal use (`aja` TUI / `aja chat`) and 24/7 self-hosted VPS operation (`aja serve` + Telegram + cron + Obsidian vault memory).

---

## Quick Operator Path (Start Here)

1. **[Install & Quickstart](operator/INSTALL.md)** — Local setup and quickstart scripts
2. **[Operator Manual](operator/OPERATOR.md)** — All 17 CLI commands, TUI keybindings, specialist roles, diagnostics
3. **[Configuration Guide](operator/CONFIGURATION.md)** — `aja.json`, `AJA_DATA_DIR`, env vars, verified models
4. **[Obsidian & Vault Memory](operator/VAULT_MEMORY.md)** — Second-brain setup, indexing, and 5 Vault tools
5. **[VPS Runbook (Docker Compose)](operator/VPS.md)** — Lightweight `docker-compose.vps.yml` deployment for Hetzner/Oracle ARM64
6. **[PWA Setup (`aja.anixes.in`)](operator/PWA_SETUP.md)** — Android-first Web Push, Cloudflare Tunnel & Access setup
7. **[Telegram Client](clients/TELEGRAM.md)** — Remote control, voice notes, document ingestion, GPU controls

---

## Directory Map

### Operator Guides (`operator/`)
- [OPERATOR.md](operator/OPERATOR.md) — Full CLI & TUI reference
- [CONFIGURATION.md](operator/CONFIGURATION.md) — `aja.json`, `~/.aja/config.toml`, env vars
- [VAULT_MEMORY.md](operator/VAULT_MEMORY.md) — Obsidian / LanceDB vault memory & indexing
- [INSTALL.md](operator/INSTALL.md) — Installation options
- [LOCAL_MODELS.md](operator/LOCAL_MODELS.md) — Ollama, llama.cpp, GGUF auto-discovery, GBNF tool grammars
- [CALENDAR.md](operator/CALENDAR.md) — Google Calendar OAuth & bi-temporal graph sync
- [FLEET.md](operator/FLEET.md) — Multi-host HMAC-signed baton handover
- [PERFORMANCE.md](operator/PERFORMANCE.md) — Benchmarks & profiling
- [VPS.md](operator/VPS.md) — Docker Compose VPS runbook (`docker/docker-compose.vps.yml`)
- [PWA_SETUP.md](operator/PWA_SETUP.md) — Android-first PWA, Web Push & Cloudflare Access setup (`aja.anixes.in`)

### Clients & Gateways (`clients/`)
- [CLIENTS_AND_GATEWAYS.md](clients/CLIENTS_AND_GATEWAYS.md) — Runtime/client separation model
- [TELEGRAM.md](clients/TELEGRAM.md) — Telegram mobile operator
- [ZED_ACP.md](clients/ZED_ACP.md) — Zed & JetBrains ACP stdio server

### Deployment (`deployment/`)
- [vps.md](deployment/vps.md) — Bare-metal systemd (`scripts/vps/install.sh`) & `docker-compose.prod.yml`

### Architecture & Specs (`architecture/`)
- [ARCHITECTURE.md](architecture/ARCHITECTURE.md) — System topology & event-sourcing overview
- [STRUCTURE_MAP.md](architecture/STRUCTURE_MAP.md) — Monorepo & module layout
- [RUNTIME.md](architecture/RUNTIME.md) — Scheduler, persistence, event sink
- [RUNTIME_GUARANTEES.md](architecture/RUNTIME_GUARANTEES.md) — Formal durability & replay guarantees
- [EXECUTION_MODEL.md](architecture/EXECUTION_MODEL.md) — `ExecutionManager`, transports, FSM
- [EVENT_SOURCING.md](architecture/EVENT_SOURCING.md) — Append-only journal & reducers
- [GOVERNANCE.md](architecture/GOVERNANCE.md) — Resource limits & execution policy
- [SANDBOX.md](architecture/SANDBOX.md) — Isolated execution roots & Docker mode
- [OBSERVABILITY.md](architecture/OBSERVABILITY.md) — Tracing, structured logs, audit journal
- [IPC_AND_BATONS.md](architecture/IPC_AND_BATONS.md) — Apache Arrow IPC baton protocol
- [WORKER_MODEL.md](architecture/WORKER_MODEL.md) — Worker execution model
- [COGNITIVE_ARCHITECTURE.md](architecture/COGNITIVE_ARCHITECTURE.md) — Memory substrates & cognitive layers
- [MULTIMODAL_MEMORY_SPEC.md](architecture/MULTIMODAL_MEMORY_SPEC.md) — Dual-vector vault memory spec
- [SPEC.md](architecture/SPEC.md) — Architecture core spec & V1 roadmap
- [WHAT_AJA_IS_NOT.md](architecture/WHAT_AJA_IS_NOT.md) — Explicit non-goals & boundaries

### APIs & Governance (`api/`, `governance/`)
- [RUNTIME_APIS.md](api/RUNTIME_APIS.md) — Public, semi-stable, and internal APIs
- [copilot_lifecycle_policy.md](governance/copilot_lifecycle_policy.md) — Copilot adapter lifecycle, transition debt & exit triggers

### Development (`development/`)
- [Root CONTRIBUTING.md](../CONTRIBUTING.md) — Contributor setup, style, tests, PR guide
- [TERMINOLOGY.md](development/TERMINOLOGY.md) — Canonical systems terminology
- [COMPATIBILITY.md](development/COMPATIBILITY.md) — Compatibility notes
- [demo-assets.md](development/demo-assets.md) — Recording terminal demos

### Plans & Historical Designs (`plans/`)
Active and completed engineering plans live under `docs/plans/`. See individual status banners at the top of each plan file.
