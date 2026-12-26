# AJA

**Your always-on personal AI assistant — on your phone, your machines, and a $0 VPS.**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![CI](https://github.com/anixes/AJA/actions/workflows/ci.yml/badge.svg)](https://github.com/anixes/AJA/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11+-3776AB.svg)]
[![Docker](https://img.shields.io/badge/Docker-ARM64%20%7C%20x64-2496ED.svg)]
[![Telegram Bot](https://img.shields.io/badge/Telegram-Bot-26A5E4.svg)]

> Self-hosted personal AI operator — on your terminal, your phone (Telegram), and your VPS.
> It researches the web, keeps local vault memory, sets reminders, inspects Docker/services,
> edits files, and sends scheduled briefings.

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

- 🌅 **Morning briefing on your phone** — overdue tasks, today's calendar, pending reminders, and priority focus in one structured message at 7:00 AM. → [Example 02](examples/02-daily-briefing.md)
- 💬 **Interactive Telegram Assistant** — continuous in-app typing pulse, instant read receipts (`👀` $\to$ `✅`), audio voice note transcription (Gemini / Whisper), document/code ingestion, and 1-tap local GPU GGUF management (`/local`). → [Telegram guide](docs/clients/TELEGRAM.md)
- 🔎 **Web research with citations** — "find the current stable Python version" → AJA searches, reads pages, and answers with sources. → [Example 01](examples/01-web-research.md)
- ⏰ **Reminders you say naturally** — "remind me to call the bank tomorrow at 9am." That's it. → [Example 03](examples/03-natural-reminders.md)
- 📅 **Calendar-aware scheduling** — connect Google Calendar once; briefings respect your actual day. → [Setup guide](docs/operator/CALENDAR.md)
- 💻 **Code & sysadmin work on your repos** — coverage audits, dependency checks, server triage — executed safely under a command-security guard. → [Example 04](examples/04-code-analysis.md)
- ☁️ **Runs 24/7 on a free VPS** — scheduled monitoring pushes reports to Telegram; deploys via Docker to any ARM64/x64 host with zero inbound ports. → [Example 06](examples/06-scheduled-monitoring.md) · [VPS runbook](docs/operator/VPS.md)

Every capability is backed by a walkthrough in [examples/](examples/README.md) and verified continuously via [GitHub Actions CI](https://github.com/anixes/AJA/actions/workflows/ci.yml) on Ubuntu and Windows.

---

## Quick Start (~10 minutes)

1. **Clone**
   ```bash
   git clone https://github.com/anixes/AJA.git && cd AJA
   ```

2. **Run the quickstart script**
   ```bash
   bash scripts/quickstart.sh        # Linux / macOS
   .\scripts\quickstart.ps1          # Windows PowerShell
   ```
   Creates a venv, installs AJA, walks you through creating a Telegram bot (token via [@BotFather](https://t.me/BotFather), your user ID via [@userinfobot](https://t.me/userinfobot)), writes `.env`, and validates everything with `aja doctor`.

3. **Message your bot**
   ```bash
   aja serve
   ```
   Then send: *"What's the latest stable Python version?"*

<details>
<summary>Manual setup</summary>

```bash
pip install -e ".[all]"          # includes aja-copilot, Discord, browser, metrics, ConPTY
# Or minimal + Copilot:
pip install -e ".[copilot]"

aja setup                        # interactive configuration wizard
aja                              # full-screen Textual TUI (default in interactive terminals)
aja chat                         # lightweight streaming REPL (ideal for SSH / pipes)
aja serve                        # 24/7 daemon (Telegram + cron + autonomy loop)
aja doctor                       # health + config validation
```

</details>

### Interactive Terminal UI (`aja`)

`aja` launches a full-screen, OpenCode-inspired Textual workspace (`aja tui` forces it; `aja chat` uses the lightweight REPL):

- **Borderless 1-row chrome:** live `HeaderBar` (session title, workspace, git branch when inside a repo, agent) and responsive `StatusBar` (`[BUILD]`/`[PLAN]`, active agent, full model name, token/context meter, `LEADER` pill, hints).
- **Composer & autocomplete:** mode-tinted border (emerald `BUILD`, amber `PLAN`), inline fuzzy `/` commands and git-aware `@` file mentions (with `#start-end` line ranges), inline `!cmd` shell execution in `Path.cwd()`, prompt history (`↑`/`↓`), and Windows-safe multiline (`Ctrl+J`, `Alt+Enter`, or `Shift+Enter`).
- **Rich timeline & persistence:** Markdown replies, collapsible thinking blocks, expandable tool outputs, `(+N -M)` diff cards, keyboard-navigable approvals (`y`/`n`/`a`), searchable model/session/command modals, and atomic JSON session persistence (`FileSessionStore`).

| Key | Action |
|-----|--------|
| `Tab` | Toggle `[BUILD]` / `[PLAN]` (or accept `/` / `@` completion when popup is open) |
| `Ctrl+P` | Fuzzy command palette |
| `Ctrl+X` then `n` / `l` | New session / list, switch, rename, delete, export sessions |
| `Ctrl+X` then `m` / `a` | Model selector / specialist selector (`generalist`, `coder`, `researcher`, `sysadmin`) |
| `Ctrl+X` then `b` / `d` | Toggle sidebar / expand or collapse all tool, diff, and thinking cards |
| `Ctrl+X` then `c` / `e` / `x` / `h` | Compact session / open draft in `$EDITOR` / export Markdown / help modal |
| `Ctrl+O` / `@` | File mention fuzzy search |
| `Escape` / `Ctrl+C` | Cancel leader or popup, else interrupt turn (double `Ctrl+C` when idle quits) |
| `Ctrl+Q` / `Ctrl+D` | Quit |

> [!TIP]
> **Verified GitHub Copilot models:** `copilot:gpt-4.1` (default, best agentic/tool reliability, `128k`), `copilot:gpt-4o` (`128k`), `copilot:gpt-4o-mini` (fast `/chat/completions`), and `copilot:gpt-5.4-nano` (`400k`, `/responses`). See [docs/operator/CONFIGURATION.md](docs/operator/CONFIGURATION.md).

> [!NOTE]
> On Windows, install with `pip install -e ".[all]"` for native ConPTY support (`pywinpty`). Otherwise AJA falls back to standard pipe-based streams.

Full details: [docs/operator/INSTALL.md](docs/operator/INSTALL.md)

---

## Example Missions

Copy-pasteable walkthroughs, each completable in under 5 minutes.

| # | Mission | What you'll do |
|---|---------|----------------|
| 01 | [Web Research](examples/01-web-research.md) | Get a cited answer about the current Python release |
| 02 | [Daily Briefing](examples/02-daily-briefing.md) | Enable the 7 AM morning digest |
| 03 | [Natural Reminders](examples/03-natural-reminders.md) | Set reminders by chatting |
| 04 | [Code Analysis](examples/04-code-analysis.md) | Audit repo test coverage |
| 05 | [Dual-Model Split](examples/05-dual-model-split.md) | Cloud planner + free local GPU worker |
| 06 | [Scheduled Monitoring](examples/06-scheduled-monitoring.md) | Weekly website check → Telegram report |
| 07 | [Browser Automation](examples/07-browser-automation.md) | Playwright navigate/extract patterns |
| 08 | [Fleet Multi-Host](examples/08-fleet-multi-host.md) | Hand a mission between two hosts |

---

## Feature Matrix

| Capability | CLI / TUI | Telegram | Discord | Scheduled |
|------------|:--------:|:--------:|:-------:|:---------:|
| Conversational assistant & mission launch | ✅ | ✅ | ✅ | ✅ |
| Daily briefings | ✅ | ✅ | ✅ | ✅ |
| Natural reminders | ✅ | ✅ | ✅ | ✅ |
| Google Calendar sync | ✅ | ✅ | ✅ | ✅ |
| Web research w/ citations | ✅ | ✅ | ✅ | ✅ |
| Shell / code missions | ✅ | ✅ | ✅ | ✅ |
| Browser automation (Playwright) | ✅ | ✅ | ✅ | ✅ |
| Dual-model routing (cloud + local) | ✅ | ✅ | ✅ | ✅ |
| Approval prompts for risky actions | ✅ | ✅ | ✅ | — |
| Multi-host fleet handover | ✅ | ✅ | ✅ | ✅ |

> 🔜 Slack adapter is planned — the shared approvals engine makes it straightforward.

---

## Deployment

### Local machine
Follow [Quick Start](#quick-start-10-minutes) — `aja serve` runs everything in one process.

### Docker VPS (recommended for 24/7)
```bash
cp docker/.env.vps.example docker/.env   # fill TELEGRAM_BOT_TOKEN + TELEGRAM_ALLOWED_USER_ID
docker compose -f docker/docker-compose.vps.yml build
docker compose -f docker/docker-compose.vps.yml up -d
```

Hardened image (non-root, cap-drop ALL, log rotation, healthcheck) with a slim ONNX embedding profile — no torch. Outbound-only polling means **zero inbound ports** besides SSH.

Full runbook including host selection (Hetzner CAX11 vs Oracle Free Tier): [docs/operator/VPS.md](docs/operator/VPS.md).

### Fleet (multi-host)
Hand missions between your VPS and a home GPU worker via signed Arrow batons: [docs/operator/FLEET.md](docs/operator/FLEET.md).

### Cost
AJA is designed to run at **$0/month**: cloud LLM calls are pay-per-token (pennies at personal scale), the local GPU worker uses hardware you already own, and the VPS fits within Oracle's or any free tier. Scheduled research and briefings run without human input.

Key environment variables (see [docker/.env.vps.example](docker/.env.vps.example)):
`TELEGRAM_BOT_TOKEN` · `TELEGRAM_ALLOWED_USER_ID` (plural alias `TELEGRAM_ALLOWED_USER_IDS` also accepted; mandatory on internet-facing hosts — fails safe without it) · `COPILOT_GITHUB_TOKEN` · `AJA_BATON_SECRET` · `AJA_EMBEDDING_BACKEND`

---

## Security Model

AJA is designed to execute shell commands, browse the web, and manage files autonomously — so security is a first-class architectural concern, not an afterthought.

### CommandGuard

Every shell command passes through a three-tier classification before execution:

```mermaid
graph LR
    Command[Command] --> Guard{CommandGuard}
    Guard -->|Safe| Allow[ALLOW]
    Guard -->|Risky| Ask[ASK operator]
    Guard -->|Dangerous| Deny[DENY]
```

- **ALLOW**: read-only commands (`git status`, `ls`, `cat`) execute immediately
- **ASK**: risky commands (`rm -rf`, package installs) require explicit operator approval via inline buttons on Telegram/Discord
- **DENY**: catastrophic commands (`rm -rf /`, `mkfs`, fork bombs) are hard-blocked — no override

Permission scopes (`shell.read`, `shell.exec`, `web.read`, etc.) are enforced per-tool by a policy engine. See [docs/operator/VPS.md](docs/operator/VPS.md) for the fail-safe auth posture on internet-facing deployments.

### Durable Execution

AJA treats missions as long-running durable compute processes, not ephemeral chat loops:

1. Every execution step is atomically appended to an event journal
2. Runtime state is deterministically rebuilt from the journal via pure reducers
3. On crash recovery, previously completed side effects are replayed from the journal instead of re-executed
4. Every task has full lineage: output payloads, exit codes, and trace IDs are durably logged

This means AJA can crash, restart, or be deployed to a new host without losing mission state.

---

## Architecture

*For researchers and contributors.* AJA synthesizes frontier agent research (**Bi-Temporal Knowledge Graphs**, **System-2 Test-Time Compute**, **CoALA 2.0**, **AIOS**, **CodeAct**, and **Stateless Model Context Protocol**) into a practical runtime.

AJA enforces strict separation between orchestration, durable persistence, and execution transport:

```mermaid
graph TD
    classDef core fill:#2a2b36,stroke:#7c3aed,stroke-width:2px,color:#fff;
    classDef storage fill:#1f2937,stroke:#10b981,stroke-width:1px,color:#fff;
    classDef client fill:#1f2937,stroke:#f59e0b,stroke-width:1px,color:#fff;

    subgraph Client / Adapter Layer
        CLI[Terminal CLI / TUI]:::client
        Gateway[Telegram & Discord Gateway]:::client
    end

    subgraph Core Orchestration Engine
        Orch[Swarm Planner / HTN Orchestrator]:::core
        Registry[NativeToolRegistry]:::core
        RT[ActivityRuntime]:::core
        Guard[CommandGuard Security Sandbox]:::core
    end

    subgraph Durable State & IPC Layer
        Journal[(Append-Only Event Journal .jsonl)]:::storage
        Projections[(LanceDB Projections)]:::storage
        Baton[Arrow IPC Baton Memory Cache]:::core
    end

    CLI --> Orch
    Gateway --> Orch
    Orch --> Registry
    Registry --> RT
    RT -->|1. Safety Audit| Guard
    RT -->|2. Append Event| Journal
    Journal -->|3. Reducer Rehydration| Projections
    RT <-->|State Handovers| Baton
```

| Layer | Description |
|-------|-------------|
| **Orchestration** | Deterministic task sequencing and control flow state machine |
| **Durable Activities** | Wraps side-effecting code; replays journaled results during recovery |
| **Journal & Replay** | Append-only `.jsonl` event log as single source of truth; `EventRehydrator` reconstructs state |
| **Projections** | LanceDB read-projections deterministically built from journal; fast queries but no authority |
| **Execution Transport** | Process isolation via PTY orchestration; stdout/stderr lineage capture |
| **Rust Acceleration** | Heavy serialization and state transport via Apache Arrow IPC batons, GIL-free |

### Key Design Features

| Feature | Description |
|---------|-------------|
| **Bi-Temporal Graph Memory** | Dual-timeline SQLite FTS5 knowledge graph eliminating vector memory collisions |
| **Hybrid Multimodal Memory** | LanceDB vector storage with optional ONNX/local embedding backends |
| **Vault / Second Brain Tools** | `search_vault`, `read_memory_note`, `record_memory`, `patch_note_section`, `vault_health` |
| **Universal MCP Mesh** | Stateless MCP client supporting dynamic tool discovery and context safety |
| **Multi-Workspace Kernel** | Coroutine-isolated workspace contexts with priority async mission queue |
| **Replay-Authoritative Orchestration** | Append-only journal is the single source of truth; all runtime state is derived |
| **Unified Active Model + Local Models** | Single `active_model` config across providers (Copilot, OpenAI, Google, OpenRouter) plus local model discovery (`/local` for Ollama, llama.cpp, LM Studio) |
| **Zed & JetBrains ACP Protocol** | Native Agent Client Protocol (`aja acp`) JSON-RPC stdio server for in-editor AI agent control and dynamic `@` context grounding |

### Repository Structure

```text
aja/
├── libs/
│   └── aja-core/                 # Core Python orchestration runtime
│       └── aja/
│           ├── core/             # ConversationCore & typed CoreEvent stream
│           ├── cognitive/        # Prompts, specialists, temporal graph
│           ├── interface/        # AJATuiApp (tui_app.py + tui_widgets/), TerminalREPL
│           ├── runtime/          # Rehydrator, journal, durable activities, serve daemon
│           ├── scheduler/        # Deterministic cron execution
│           ├── gateway/          # Platform adapters (Telegram, Discord)
│           └── observability/    # TraceContextManager & telemetry
├── packages/
│   ├── aja-copilot/              # GitHub Copilot provider adapter & auth lifecycle
│   └── aja-native/               # Offline Rust cl100k_base tokenizer (PyO3 + tiktoken-rs)
├── docker/                       # VPS Dockerfile, compose, and .env.vps.example
├── examples/                     # Copy-pasteable capability walkthroughs
├── tests/python/                 # Pytest unit, integration, and regression suites
├── docs/                         # Architecture specs and operator manuals
└── pyproject.toml                # Unified maturin build manifest
```

### Development

```bash
pip install -e ".[dev,copilot]"
python -m pytest tests/python -n 8 --dist loadgroup --timeout=420
ruff check --select F,B,C4,E7,SIM --ignore F401,B008,SIM108 libs/aja-core packages/aja-copilot/src
```

Any change that breaks replay determinism is a failed build.

Operator tooling: `aja` (full-screen TUI), `aja chat` (lightweight REPL), `aja serve` (24/7 daemon), `aja doctor` (health + config), `aja healthcheck --quick` (container liveness).

---

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, test conventions, and the replay-certification philosophy.

---

## Roadmap

- **Slack adapter parity** — shared approvals engine makes this straightforward
- **Anthropic native conformance** — base URL registered; needs key for testing
- **Replay viewer** — browsable UI for past mission journals
- **Performance profiling** — real-mission benchmarks against established baselines
- **WhatsApp bridge** — deferred pending safe-path evaluation (official Meta Cloud API requires public webhook endpoint)

---

## Acknowledgements

AJA draws architectural inspiration from modern durable execution systems like Temporal, robust event-sourced architectures, and the Dapr runtime philosophy.

---

## License

[MIT License](LICENSE)
