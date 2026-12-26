# AJA Structure & Module Map

Current module layout across the AJA monorepo.

---

## 1. Core Package (`libs/aja-core/aja/`)

```text
libs/aja-core/aja/
├── core/                      # Unified ConversationCore & typed CoreEvent stream
│   ├── conversation.py        # INTAKE -> CLASSIFY -> GROUND -> PLAN -> EXECUTE -> PERSIST
│   └── events.py              # Delta, ThinkingDelta, ToolStarted, ToolFinished, ApprovalRequested, Error, Final
├── cognitive/                 # Specialist personas & prompt building
│   ├── prompts.py             # System prompt assembly
│   ├── specialists.py         # generalist, coder, researcher, sysadmin roles
│   └── temporal_graph.py      # Temporal graph helpers
├── interface/                 # Terminal user interfaces
│   ├── tui_app.py             # AJATuiApp (default `aja` full-screen Textual TUI)
│   ├── tui_widgets/           # Modular TUI widgets & helpers
│   │   ├── autocomplete.py    # Inline fuzzy `/` and git-aware `@` popup + COMMAND_REGISTRY
│   │   ├── chrome.py          # HeaderBar, StatusBar, ZeroStateHero, SidebarPanel, badges
│   │   ├── composer.py        # InputDock, InputTextArea, multiline + prompt history
│   │   ├── helpers.py         # Git branch, compact paths, context windows, version
│   │   ├── messages.py        # UserMessage, AssistantMessage (Markdown), Tool/Diff/Thinking/Approval cards
│   │   ├── modals.py          # CommandPalette, FileMention, Agent/Model/Session selectors, HelpModal
│   │   ├── model_catalog.py   # Shared CURATED_MODELS, credential readiness, atomic config writer
│   │   └── sessions.py        # Atomic FileSessionStore + prompt history persistence
│   ├── repl.py                # TerminalREPL (`aja chat` lightweight streaming REPL)
│   ├── renderers.py           # Shared Rich event renderers
│   ├── tokens.py              # Abyssal Oceanic colors & single-cell glyph tokens
│   └── intent_parser.py       # Intent parsing helpers
├── orchestration/             # Direct loop, durable activities & tools
│   ├── direct_loop.py         # Single-agent tool loop with token_usage tracking
│   ├── activity_rt.py         # Durable ActivityRuntime & replay interceptor
│   ├── context_window.py      # Context budgeting helpers
│   └── tools/                 # Tool registries & execution
│       ├── native.py          # NativeToolRegistry
│       ├── executor.py        # Sandboxed ToolExecutor
│       ├── scoped.py          # ScopedToolRegistry / ScopedToolExecutor
│       ├── web_tools.py       # Search & URL fetch helpers
│       └── mobile.py          # Optional mobile tool adapters
├── runtime/                   # Journal, replay, serve daemon & execution supervisor
│   ├── serve.py               # 24/7 daemon (`aja serve`)
│   ├── autonomous_loop.py     # Background mission loop
│   ├── mission_journal.py     # Append-only mission event journal
│   ├── replay_engine.py       # Deterministic state replay
│   ├── single_instance.py     # Process locking
│   └── execution/             # Process governance, ConPTY/PTY supervisor
├── security/                  # Command & permission enforcement
│   ├── command_guard.py       # ALLOW / ASK / DENY shell classification
│   ├── permissions.py         # Scoped tool permission checks
│   ├── atomic_write.py        # Safe atomic file writes
│   └── stripper.py            # Token/command normalization
├── cli/                       # CLI entrypoint & subcommands
│   ├── registry.py            # Dispatches all 17 user-facing commands + hidden/deprecated aliases
│   └── commands/              # acp_cmd, briefing_cmd, doctor, eval_cmd, exec_cmd, help_cmd,
│                              # index_vault, local_cmd, mcp_cmd, models, pickup, projections,
│                              # reindex_embeddings, run, serve_cmd, setup, status
├── acp/                       # Agent Client Protocol (ACP) stdio server for Zed/JetBrains
├── api/                       # HTTP/WebSocket bridge API (`aja.api.bridge`)
├── assistant/                 # Daily briefing composer & personal operator helpers
├── calendar/                  # Google Calendar OAuth & bi-temporal graph sync
├── embeddings/                # auto, ONNX (fastembed), llama_cpp, sentence-transformers & mock backends
├── evals/                     # Evaluation harness & golden task gates
├── memory/                    # ObsidianVaultStore, VaultIndexer, VectorMemory, ExperienceStore
├── retrieval/                 # Retrieval & ranking utilities
├── tui/                       # TUI support package
├── gateway/                   # Remote messaging & approval routing
├── scheduler/                 # Cron scheduling
├── skills/                    # SkillStore persistence
├── models/                    # Local model discovery (Ollama, llama.cpp, LM Studio)
├── workspace/                 # ContextVar workspace isolation
├── paths.py                   # Centralized cross-platform path resolution (AJAPaths)
├── config.py                  # Runtime config loader & model defaults
├── config_schema.py           # Pydantic AJAConfig & SwarmSettings schema
└── llm.py                     # Unified provider gateway & resolution
```

---

## 2. Top-Level Monorepo Layout

| Path | Purpose |
|------|---------|
| `libs/aja-core/` | Core Python runtime, TUI/REPL, gateway, scheduler, and security policies. |
| `packages/aja-copilot/` | GitHub Copilot provider adapter, device-code auth, token lifecycle, and tests. |
| `packages/aja-native/` | Lean Rust PyO3 extension providing the offline `cl100k_base` tokenizer (`count_tokens`, `count_tokens_batch`). |
| `docker/` | VPS Dockerfile, `docker-compose.yml`, `docker-compose.vps.yml`, `docker-compose.prod.yml`, `aja.vps.json`, and `.env.vps.example`. |
| `web/` | Thin browser proxy/UI client. |
| `tests/python/` | Unit, integration, regression, and E2E pytest suites. |
| `tools/` | Developer utilities (including `tools/copilot_healthcheck.py`). |
| `scripts/vps/` | VPS helper/control scripts. |
| `examples/` | Copy-pasteable capability walkthroughs. |
| `docs/` | Architecture specs, operator manuals, and deployment guides. |
