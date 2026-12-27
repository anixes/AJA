# AJA

**Your self-hosted personal AI operator — on your terminal, your phone, and a \$0 VPS.**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![CI](https://github.com/anixes/AJA/actions/workflows/ci.yml/badge.svg)](https://github.com/anixes/AJA/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/Python-3.11+-3776AB.svg)
![Docker](https://img.shields.io/badge/Docker-ARM64%20%7C%20x64-2496ED.svg)
![Telegram Bot](https://img.shields.io/badge/Telegram-Bot-26A5E4.svg)

> Local-first personal AI assistant and durable task runtime built for always-on VPS operation (`aja serve` + Telegram + cron + Obsidian vault memory) and interactive terminal use (`aja` TUI / `aja chat`).
> It researches the web, keeps durable Markdown vault memory, sets reminders, inspects services and files under strict permission gates, runs local or cloud models, and sends scheduled briefings.

```text
 ▲ AJA OS │ New session │ ~/projects/my-app │ master │ Generalist

                                    ▲  A J A   O S  v0.1.0

               Generalist │ copilot:gpt-4.1 │ 128k │ ~/projects/my-app │ master
                   Tab mode · / commands · @ files · ! shell · Ctrl+P palette · Ctrl+X leader

╭────────────────────────────────────────────────────────────────────────────────────────────╮
│ ❯ Ask AJA · / commands · @ files · ! shell · Ctrl+J newline                                │
╰────────────────────────────────────────────────────────────────────────────────────────────╯
  [BUILD]  │  Generalist  │ copilot:gpt-4.1 │ 0/128k (0%)    Ctrl+P Palette │ Ctrl+X Leader
```

```bash
git clone https://github.com/anixes/AJA.git && cd AJA && bash scripts/quickstart.sh
```

*Windows?* `.\scripts\quickstart.ps1` — clone-to-chat in about 10 minutes.

---

## What It Does

- 🌅 **Morning & evening briefings on your phone** — overdue tasks, pending reminders, calendar events (when configured), and priority focus via `aja briefing`. → [Example 02](examples/02-daily-briefing.md)
- 💬 **Interactive Telegram operator** — typing pulse, instant read receipts (`👀` → `✅`), voice note transcription (Gemini / Whisper), document/code ingestion, inline command approvals, and 1-tap local GPU controls (`/local start`, `/local stop`). → [Telegram guide](docs/clients/TELEGRAM.md)
- 🧠 **Obsidian / Vault Second Brain** — store, search, read, and patch durable Markdown notes (`search_vault`, `read_memory_note`, `record_memory`, `patch_note_section`, `vault_health`). `search_vault` scans Markdown notes plus optional LanceDB vector memory (`aja index-vault`), while SQLite FTS5 (`temporal_graph.db`) powers the bi-temporal graph (`gateway/recall.py`). → [Vault Memory guide](docs/operator/VAULT_MEMORY.md)
- 🔎 **Web research with citations** — searches, fetches pages over verified TLS, and answers with sources. → [Example 01](examples/01-web-research.md)
- ⏰ **Natural reminders** — "remind me to call the bank tomorrow at 9am." → [Example 03](examples/03-natural-reminders.md)
- 📅 **Google Calendar integration** — programmatic/config OAuth sync feeding briefings and bi-temporal memory (`aja calendar` CLI is not yet registered). → [Calendar guide](docs/operator/CALENDAR.md)
- 💻 **Code, sysadmin & IDE workflows** — permission-gated shell/Python ops, repo audits, and native Zed/JetBrains integration via `aja acp`. → [Example 04](examples/04-code-analysis.md) · [Zed ACP guide](docs/clients/ZED_ACP.md)
- 🦙 **Local-first models & offline mode** — auto-discover and run Ollama, `llama.cpp`, or LM Studio (`aja local`), GBNF tool grammars, `onnx` / `llama_cpp` embeddings, and `AJA_OFFLINE=1`. → [Local Models guide](docs/operator/LOCAL_MODELS.md)
- ☁️ **Runs 24/7 on a small or free VPS** — scheduled monitoring pushes reports to Telegram; deploys via Docker with zero inbound ports or bare-metal systemd. → [Example 06](examples/06-scheduled-monitoring.md) · [Docker VPS runbook](docs/operator/VPS.md) · [Bare-metal / prod VPS](docs/deployment/vps.md)

Every capability is linked from the [Documentation Index](docs/README.md) and backed by walkthroughs in [examples/](examples/README.md), verified continuously via [GitHub Actions CI](https://github.com/anixes/AJA/actions/workflows/ci.yml) on Ubuntu and Windows.

---

## Tech Stack

- **Runtime & CLI:** Python 3.11+ (`pydantic>=2.0`, `aiohttp`, `anyio`, `fastapi`, `uvicorn`, `croniter`, `platformdirs`, `keyring`)
- **Terminal UI:** Textual (`AJATuiApp`) + Rich (`TerminalREPL`) + `prompt_toolkit` (+ optional `pywinpty` ConPTY on Windows)
- **Messaging & Web:** `python-telegram-bot>=20.0`, FastAPI bridge + optional Node/TypeScript dashboard (`web/`) *(optional `discord`/`slack` extras reserved for planned adapters)*
- **Memory & Storage:** Append-only `.jsonl` journals, SQLite FTS5 (`temporal_graph.db`), LanceDB vector projections, PyArrow IPC batons, optional `fastembed` (`onnx`) / `sentence-transformers` / `llama_cpp` embeddings
- **Native Extension:** Rust + PyO3 (`packages/aja-native`) providing the offline `cl100k_base` tokenizer (`tiktoken-rs`), built via `maturin`
- **Model Providers & Protocols:** OpenAI-compatible, Google, OpenRouter, `llama.cpp`, Ollama, LM Studio, optional `packages/aja-copilot` plugin, MCP client (`mcp` with `${ENV_VAR}` env expansion & `max_token_budget` truncation), and ACP stdio server (`aja acp`)
- **Deployment:** Docker (`docker-compose.vps.yml`, `docker-compose.prod.yml`) and systemd (`scripts/vps/`)

---

## Prerequisites

- **Python 3.11+** (3.12 recommended)
- **Optional — Rust toolchain + `maturin`:** only needed when rebuilding `packages/aja-native` from source
- **Optional — Docker & Compose:** for containerized VPS deployment
- **Optional — Node.js:** only needed for the optional `web/` dashboard
- **Optional — Local LLMs / Browser:** Ollama, `llama.cpp`, or LM Studio for local models; Playwright (`pip install -e ".[browser]"`) for browser automation
- **Provider credentials:** at least one LLM provider key (`OPENAI_API_KEY`, `GOOGLE_API_KEY`, `OPENROUTER_API_KEY`, a local server, or `COPILOT_GITHUB_TOKEN` with explicit `AJA_COPILOT_TOS_ACKNOWLEDGED=1`)

---

## Getting Started (~10 minutes)

### Guided quickstart (recommended)

1. **Clone the repository**
   ```bash
   git clone https://github.com/anixes/AJA.git && cd AJA
   ```
2. **Run the quickstart script**
   ```bash
   bash scripts/quickstart.sh        # Linux / macOS
   .\scripts\quickstart.ps1          # Windows PowerShell
   ```
   Creates a virtualenv, installs AJA, walks you through Telegram bot creation (token via [@BotFather](https://t.me/BotFather), your user ID via [@userinfobot](https://t.me/userinfobot)), writes `.env`, and validates setup with `aja doctor`.
3. **Start the daemon**
   ```bash
   aja serve
   ```
   Then message your bot: *"What's the latest stable Python version?"*

### Manual setup

```bash
pip install -e ".[all]"          # full install: copilot, discord, browser, desktop, vps, metrics, pty-win
# Or pick only what you need:
pip install -e ".[copilot]"      # minimal + GitHub Copilot plugin
pip install -e ".[vps]"          # slim VPS profile (fastembed ONNX, no torch)

cp .env.example .env             # configure tokens & optional paths (see Environment Variables)
aja setup                        # interactive configuration wizard
aja doctor                       # validate config, providers, paths, and runtime readiness
```

Optional extras in [pyproject.toml](pyproject.toml): `embed`, `metrics`, `pty-win`, `discord`, `slack`, `browser`, `desktop`, `vps`, `copilot`, `all`, `dev`.

> [!NOTE]
> On Windows, install with `pip install -e ".[all]"` (or `.[pty-win]`) for native ConPTY support via `pywinpty`. Without it, AJA falls back to standard pipe-based streams.

### Interactive Terminal UI (`aja`)

`aja` launches the full-screen Textual workspace (`aja tui` forces it; `aja chat` uses the lightweight streaming REPL ideal for SSH and pipes):

- **Borderless 1-row chrome:** live `HeaderBar` (session title, workspace, git branch, agent) and responsive `StatusBar` (`[BUILD]`/`[PLAN]`, active agent, model, token/context meter, `LEADER` pill).
- **Composer & autocomplete:** mode-tinted border (emerald `BUILD`, amber `PLAN`), fuzzy `/` commands and git-aware `@` file mentions (with `#start-end` line ranges), inline `!cmd` shell execution in `Path.cwd()`, prompt history (`↑`/`↓`), and Windows-safe multiline (`Ctrl+J`, `Alt+Enter`, `Shift+Enter`).
- **Streaming timeline & persistence:** token-by-token replies, collapsible thinking blocks, expandable tool outputs, `(+N -M)` diff cards, keyboard approvals (`y`/`n`/`a`), searchable modals, and atomic JSON session persistence (`FileSessionStore`).

| Key | Action |
|-----|--------|
| `Tab` | Toggle `[BUILD]` / `[PLAN]` (or accept `/` / `@` completion) |
| `Ctrl+P` | Fuzzy command palette |
| `Ctrl+X` then `n` / `l` | New session / list, switch, rename, delete, export sessions |
| `Ctrl+X` then `m` / `a` | Model selector / specialist selector (`generalist`, `coder`, `researcher`, `sysadmin`) |
| `Ctrl+X` then `b` / `d` | Toggle sidebar / expand or collapse tool, diff, and thinking cards |
| `Ctrl+X` then `c` / `e` / `x` / `h` | Compact session / open draft in `$EDITOR` / export Markdown / help modal |
| `Ctrl+O` / `@` | File mention fuzzy search |
| `Escape` / `Ctrl+C` | Cancel leader/popup or interrupt turn (double `Ctrl+C` when idle quits) |
| `Ctrl+Q` / `Ctrl+D` | Quit |

> [!TIP]
> **Verified GitHub Copilot models:** `copilot:gpt-4.1` (default, best tool reliability, `128k`), `copilot:gpt-4o` (`128k`), `copilot:gpt-4o-mini` (fast `/chat/completions`), and `copilot:gpt-5.4-nano` (`400k`, `/responses`). See [CONFIGURATION.md](docs/operator/CONFIGURATION.md).

Full install guide: [docs/operator/INSTALL.md](docs/operator/INSTALL.md)

---

## CLI Reference

Summary of all 17 live commands from `aja --help` (full guide in [docs/operator/OPERATOR.md](docs/operator/OPERATOR.md)):

| Command | Purpose |
|---------|---------|
| `aja` / `aja tui` | Full-screen interactive Textual TUI |
| `aja chat` | Lightweight streaming REPL (aliases: `live`, `direct`, `repl`) |
| `aja run <objective>` | One-shot mission (`--bg`, `--dry-run`, `--swarm`, `--no-plan`, `--model`/`-m`) |
| `aja serve` | 24/7 daemon: Telegram gateway, FastAPI bridge, cron scheduler, autonomy loop |
| `aja status` | Current runtime, mission, and task status |
| `aja doctor [--ci] [--fix]` | Readiness, config, provider, and projection diagnostics |
| `aja setup` | Interactive configuration wizard |
| `aja healthcheck [--quick]` | Lightweight container liveness probe |
| `aja models [args]` | Inspect, switch, and persist active model / fallback chain |
| `aja local ...` | `mode [local\|cloud\|hybrid\|swarm]`, `start [engine] [model]`, `stop`, `list\|ls`, or `<model_name>` |
| `aja briefing ...` | `status`, `enable [--at <cron\|duration>] [--slot morning\|evening]`, `disable [--slot ...]`, `now` |
| `aja index-vault` | Index Obsidian Markdown notes (`--force`/`-f`, `--vault=PATH` — `=` required) |
| `aja reindex-embeddings` | Re-embed `mission_semantic`, `aja_episodes`, and `aja_territory_knowledge` |
| `aja eval [<case>]` | Run evaluation harness (`--mode=list`, `--mission=<id>`, `--baseline=<file>`) |
| `aja mcp` | Manage external MCP servers and tools (`list`, `tools`, `test`, `install`, `remove`, `reload`) |
| `aja acp` | Run Agent Client Protocol (ACP) JSON-RPC stdio server (Zed / JetBrains) |
| `aja exec` *(hidden)* | Inspect/apply isolated execution roots (`apply`, `list`, `cleanup`, `replay`, `show`, `timeline`, `diff`) |

Internal/legacy routes: `aja pickup <code>` (baton resume), `aja rebuild-projections` (deprecated — redirects to `aja doctor`), and `ws`/`workspace`/`workspaces`/`daemon` → `serve`.

---

## Example Missions

Copy-pasteable walkthroughs (most complete in under 5 minutes):

| # | Mission | What you'll do |
|---|---------|----------------|
| 01 | [Web Research](examples/01-web-research.md) | Get a cited answer about the current Python release |
| 02 | [Daily Briefing](examples/02-daily-briefing.md) | Enable the 7 AM morning digest via `aja briefing` |
| 03 | [Natural Reminders](examples/03-natural-reminders.md) | Set reminders by chatting |
| 04 | [Code Analysis](examples/04-code-analysis.md) | Audit repo test coverage |
| 05 | [Dual-Model Split](examples/05-dual-model-split.md) | Configure hybrid routing in `aja.json` (`swarm_settings`) |
| 06 | [Scheduled Monitoring](examples/06-scheduled-monitoring.md) | Weekly website check → Telegram report |
| 07 | [Browser Automation](examples/07-browser-automation.md) | Playwright navigate/extract patterns |
| 08 | [Fleet Multi-Host](examples/08-fleet-multi-host.md) | Transfer missions via `/runtime/batons` & `aja pickup` |

---

## Feature Matrix

| Capability | CLI / TUI | Telegram | Discord | Scheduled |
|------------|:--------:|:--------:|:-------:|:---------:|
| Conversational assistant & mission launch | ✅ | ✅ | 🔜 | ✅ |
| Daily briefings (`aja briefing`) | ✅ | ✅ | 🔜 | ✅ |
| Natural reminders (`/reminders`) | ✅ | ✅ | 🔜 | ✅ |
| Obsidian / Vault memory (`AJA_VAULT_PATH`) | ✅ | ✅ | 🔜 | ✅ |
| Google Calendar sync *(config/programmatic)* | ✅ | ✅ | 🔜 | ✅ |
| Web research w/ citations | ✅ | ✅ | 🔜 | ✅ |
| Shell / code missions (guarded) | ✅ | ✅ | 🔜 | ✅ |
| Browser automation (Playwright) | ✅ | ✅ | 🔜 | ✅ |
| Local models (`aja local` / `/local`) | ✅ | ✅ | — | ✅ |
| Approval prompts for risky actions | ✅ | ✅ | 🔜 | — |
| Multi-host fleet handover (Arrow batons) | ✅ | ✅ | 🔜 | ✅ |

> 🔜 Discord and Slack adapter parity are planned (no runtime adapters yet) — the shared approvals engine makes them straightforward.

---

## Environment Variables

Full reference and `aja.json` schema (`swarm_settings`): [docs/operator/CONFIGURATION.md](docs/operator/CONFIGURATION.md) and [.env.example](.env.example).

| Variable | Purpose | Notes / Default |
|----------|---------|-----------------|
| `AJA_ACTIVE_MODEL` | Active model (`provider:model`) | Precedence: CLI `--model` > `AJA_ACTIVE_MODEL` > `AJA_MODEL` > `aja.json` > `copilot:gpt-4.1` |
| `AJA_MODEL_CHAIN` / `AJA_FALLBACK_MODELS` | Fallback model chain | Comma-separated provider:model list |
| `COPILOT_GITHUB_TOKEN` | GitHub Copilot auth token | Requires explicit `AJA_COPILOT_TOS_ACKNOWLEDGED=1` |
| `OPENAI_API_KEY` / `GOOGLE_API_KEY` / `OPENROUTER_API_KEY` | Cloud LLM provider keys | Set only the providers you use (`GEMINI_API_KEY` also works for voice transcription) |
| `TELEGRAM_BOT_TOKEN` | Telegram bot token | From [@BotFather](https://t.me/BotFather) |
| `TELEGRAM_ALLOWED_USER_ID` | Authorized Telegram operator ID | Plural `TELEGRAM_ALLOWED_USER_IDS` also accepted; fail-safe on VPS |
| `AJA_API_TOKEN` | FastAPI bridge bearer token | Random ephemeral token if unset; non-loopback binds refuse default token |
| `AJA_ALLOWED_ORIGINS` | CORS origin allowlist | For FastAPI bridge / `web/` dashboard |
| `AJA_DATA_DIR` | Runtime state root (`<DATA_DIR>`) | Holds `missions/`, `scheduler/`, `batons/`, `executions/`, `execution_workspaces/`, `workspaces/`, `temporal_graph.db`, `security_audit.log` |
| `AJA_CONFIG_PATH` | Runtime JSON config path | Defaults to `aja.json` when present |
| `AJA_CONFIG_FILE` | User TOML paths config | Defaults to `~/.aja/config.toml` |
| `AJA_VAULT_PATH` | Obsidian vault directory | Checked before legacy `OBSIDIAN_VAULT_PATH` |
| `AJA_EMBEDDING_BACKEND` | Vector embedding backend | `auto` \| `onnx` \| `llama_cpp` \| `sentence_transformers` \| `mock` |
| `AJA_MODELS_DIR` / `AJA_LLAMA_SERVER_PATH` | Local GGUF & `llama-server` paths | Overrides auto-discovery |
| `AJA_OFFLINE` | Offline fail-fast mode | Set to `1` to skip network auth/embedding downloads |
| `AJA_JOB_TIMEOUT_S` | Default cron job timeout | `600` seconds (10 minutes; `2×` with fallback) |
| `AJA_BATON_SECRET` | HMAC-SHA256 fleet baton secret | Required on both hosts for `/baton/receive` |

---

## Architecture

AJA separates orchestration, durable persistence, and execution transport:

```mermaid
graph TD
    classDef core fill:#2a2b36,stroke:#7c3aed,stroke-width:2px,color:#fff;
    classDef storage fill:#1f2937,stroke:#10b981,stroke-width:1px,color:#fff;
    classDef client fill:#1f2937,stroke:#f59e0b,stroke-width:1px,color:#fff;

    subgraph Client / Adapter Layer
        CLI[Terminal TUI / REPL / ACP]:::client
        Gateway[Telegram Gateway]:::client
        Web[FastAPI Bridge & web/ Dashboard]:::client
    end

    subgraph Core Orchestration Engine
        Orch[ConversationCore / HTN Planner]:::core
        Registry[NativeToolRegistry & MCP]:::core
        RT[ActivityRuntime]:::core
        Guard[CommandGuard & PermissionPolicy]:::core
    end

    subgraph Durable State & Memory Layer
        Journal[(Append-Only .jsonl Journals)]:::storage
        Graph[(SQLite FTS5 temporal_graph.db)]:::storage
        Projections[(LanceDB Projections & Vectors)]:::storage
        Vault[(Obsidian Markdown Vault)]:::storage
        Baton[Arrow IPC Batons]:::core
    end

    CLI --> Orch
    Gateway --> Orch
    Web --> Orch
    Orch --> Registry
    Registry --> RT
    RT -->|1. Safety Audit| Guard
    RT -->|2. Append Event| Journal
    Journal -->|3. Reducer Rehydration| Projections
    Registry <--> Vault
    Vault <--> Graph
    RT <-->|Handover| Baton
```

### Runtime & Memory Highlights

| Layer | Implementation |
|-------|----------------|
| **Journals & Replay** | Append-only `<DATA_DIR>/missions/mission_*.jsonl` and `<DATA_DIR>/scheduler/scheduler_journal.jsonl`; `MissionReducer` rebuilds state deterministically |
| **Vault & Graph Memory** | Obsidian Markdown notes + `<DATA_DIR>/temporal_graph.db` (SQLite FTS5) + LanceDB `vault_multimodal_memory` |
| **Execution & Governance** | `ExecutionManager` in `<DATA_DIR>/executions/` & `<DATA_DIR>/execution_workspaces/` (`WorkspaceRegistry` remains in `<DATA_DIR>/workspaces/`); `execution_policy.max_timeout` defaults to `900s`; Docker mode optional (`force_docker=False` default subprocess fallback) |
| **Rust Acceleration** | Offline `cl100k_base` tokenizer (`packages/aja-native`, PyO3 + `tiktoken-rs`); Apache Arrow IPC batons are handled by Python/PyArrow |
| **IDE & Tool Protocols** | Native ACP stdio server (`aja acp`, `@file:`, `@symbol:`, `@diff`, `@diagnostics`) and persistent MCP client (`aja mcp`, stdio/SSE/streamable_http, `${ENV_VAR}` expansion, `max_token_budget` truncation) |

### Security Model

Every shell command passes through `CommandGuard` (`ALLOW` / `ASK` / `DENY`) before execution:

```mermaid
graph LR
    Command[Command] --> Guard{CommandGuard}
    Guard -->|Safe| Allow[ALLOW]
    Guard -->|Risky| Ask[ASK operator]
    Guard -->|Dangerous| Deny[DENY]
```

- **Path boundaries:** `allow_out_of_bounds_paths` defaults to `false` — out-of-bounds file access is hard-denied immediately.
- **Permission scopes:** enforced per tool (`shell.read`, `shell.exec`, `shell.destructive`, `fs.read.global`, `web.read`, `notify.*`, `mobile.*`, etc.).
- **Bridge auth:** non-loopback `aja serve` binds refuse to start with a default token; set `AJA_API_TOKEN`.
- **Audit trail:** security events append to `<DATA_DIR>/security_audit.log`.

### Repository Structure

```text
aja/
├── libs/
│   └── aja-core/                 # Core Python runtime (aja package)
│       └── aja/
│           ├── acp/              # Agent Client Protocol stdio server (Zed / JetBrains)
│           ├── api/              # FastAPI bridge, approvals, baton transfer endpoints
│           ├── calendar/         # Google Calendar auth, events, graph sync
│           ├── cli/              # Command registry & 17 cli/commands/ modules
│           ├── cognitive/        # Prompts, specialists, bi-temporal graph
│           ├── core/             # ConversationCore & typed CoreEvent stream
│           ├── embeddings/       # auto, onnx, llama_cpp, sentence_transformers, mock
│           ├── gateway/          # Telegram adapter, approvals, /local controls
│           ├── interface/        # AJATuiApp (tui_app.py + tui_widgets/), TerminalREPL
│           ├── memory/           # ObsidianVaultStore, vault_indexer, LanceDB vectors
│           ├── models/           # LocalModelManager, GBNF grammars, model catalog
│           ├── observability/    # TraceContextManager, telemetry, audit log
│           ├── orchestration/    # direct_loop, NativeToolRegistry, providers
│           ├── runtime/          # MissionJournal, SchedulerJournal, batons, execution
│           ├── scheduler/        # Deterministic cron scheduler (600s default timeout)
│           └── security/         # CommandGuard, PermissionEngine, pending approvals
├── packages/
│   ├── aja-copilot/              # GitHub Copilot adapter plugin & unit tests
│   └── aja-native/               # Offline Rust cl100k_base tokenizer (PyO3 + tiktoken-rs)
├── web/                          # Optional Node/TypeScript operator dashboard
├── docker/                       # Dockerfile, docker-compose.{vps,prod}.yml, aja.vps.json
├── scripts/                      # Quickstart, VPS systemd scripts, eval & release checks
├── examples/                     # 8 copy-pasteable capability walkthroughs
├── docs/                         # Indexed architecture specs & operator manuals
├── tests/python/                 # Pytest unit, integration, and regression suites
└── pyproject.toml                # Unified maturin build manifest
```

---

## Deployment

### Local machine
Use [Getting Started](#getting-started-10-minutes) — `aja serve` runs the gateway, scheduler, bridge, and autonomy loop in one process.

### Docker VPS (`docker-compose.vps.yml` — recommended for 24/7)
```bash
cp docker/.env.vps.example docker/.env   # fill TELEGRAM_BOT_TOKEN + TELEGRAM_ALLOWED_USER_ID
# Uncomment AJA_COPILOT_TOS_ACKNOWLEDGED=1 only if you opt in to Copilot (default: copilot:gpt-4.1)
docker compose -f docker/docker-compose.vps.yml build
docker compose -f docker/docker-compose.vps.yml up -d
```

Hardened container (non-root, `cap-drop ALL`, log rotation, healthcheck) using the slim `onnx` embedding profile (no torch). Outbound polling means **zero inbound ports** besides SSH. See [docs/operator/VPS.md](docs/operator/VPS.md).

### Bare-metal systemd / production compose
For `scripts/vps/install.sh`, `aja-ctl`, `aja.service`, `logrotate.aja`, and `docker/docker-compose.prod.yml` (which mounts `docker/aja.vps.json`), see [docs/deployment/vps.md](docs/deployment/vps.md) and [scripts/README.md](scripts/README.md).

### Optional web dashboard (`web/`)
See [web/README.md](web/README.md) for connecting the dashboard to `aja serve` using `AJA_API_TOKEN` and `AJA_ALLOWED_ORIGINS`.

### Multi-host fleet
Hand missions between an always-on VPS and a home GPU box via HMAC-SHA256-signed Arrow IPC batons: [docs/operator/FLEET.md](docs/operator/FLEET.md).

---

## Scripts, Development & Testing

See [scripts/README.md](scripts/README.md) for all 15 helper scripts (`quickstart.{sh,ps1}`, `scripts/vps/*`, `start_aja.py`, `eval_harness.py`, `release_check.py`, diagnostics).

```bash
pip install -e ".[dev,copilot]"

# Full test suite (matches CI strategy)
python -m pytest tests/python -n 8 --dist loadgroup --timeout=420

# CI lint gate
ruff check --select F,B,C4,E7,SIM --ignore F401,B008,SIM108 libs/aja-core packages/aja-copilot/src

# Rebuild Rust tokenizer wheel if you modify packages/aja-native
maturin develop --release
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for code style, test conventions, and replay-determinism expectations.

---

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| `aja` not found on Windows after install | Confirm your Python `Scripts` dir is on `PATH` and open a fresh terminal |
| Copilot returns 403 or asks for TOS ack | Verify your `COPILOT_GITHUB_TOKEN` (watch for stale user/system env vars overriding `.env`) and set `AJA_COPILOT_TOS_ACKNOWLEDGED=1` |
| `aja index-vault --vault /path` fails to parse path | Use `=` syntax: `aja index-vault --vault=/path/to/vault` |
| Vector search slow or tries to download models offline | Set `AJA_EMBEDDING_BACKEND=onnx` (with `fastembed` installed) or `AJA_OFFLINE=1` |
| `aja serve` refuses to bind on `0.0.0.0` | Set a non-default `AJA_API_TOKEN` (and `AJA_ALLOWED_ORIGINS` if using the web UI) |
| Config changes in `aja.json` ignored | Nest `active_model`, `operating_mode`, `offline_mode`, `sandbox_mode`, `embedding_backend`, and `embedding_model` inside `"swarm_settings"` |
| General diagnostics | Run `aja doctor` (or `aja doctor --ci` in automation) |

---

## Documentation

Start at **[docs/README.md](docs/README.md)** for the full index across `operator/`, `clients/`, `deployment/`, `architecture/`, `api/`, `governance/`, `development/`, and `plans/`.

Key guides: [Operator Manual](docs/operator/OPERATOR.md) · [Configuration](docs/operator/CONFIGURATION.md) · [Vault Memory](docs/operator/VAULT_MEMORY.md) · [Local Models](docs/operator/LOCAL_MODELS.md) · [Telegram](docs/clients/TELEGRAM.md) · [Zed ACP](docs/clients/ZED_ACP.md) · [Docker VPS](docs/operator/VPS.md) · [Bare-Metal VPS](docs/deployment/vps.md) · [Fleet](docs/operator/FLEET.md) · [Copilot Lifecycle](docs/governance/copilot_lifecycle_policy.md)

---

## Roadmap

- **Discord & Slack adapter parity** — planned (no runtime adapter yet); shared approvals engine makes this straightforward
- **Anthropic native conformance** — base URL registered; needs key for testing
- **Replay viewer** — browsable UI for past mission journals
- **Performance profiling** — real-mission benchmarks against established baselines
- **WhatsApp bridge** — deferred pending safe-path evaluation (official Meta Cloud API requires public webhook endpoint)
- **Standalone edge binary (`aja-lite`)** — tiny Rust binary planned for < 2 GB RAM hardware

---

## Acknowledgements

AJA draws architectural inspiration from durable execution systems like Temporal, event-sourced architectures, and the Dapr runtime philosophy.

---

## License

[MIT License](LICENSE)
