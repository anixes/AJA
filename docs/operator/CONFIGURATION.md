# AJA Configuration Guide

AJA is configured through `aja.json`, environment variables (or `.env`), and the `AJA_DATA_DIR` directory.

## The Data Directory

All AJA state, LanceDB projections, TUI sessions, prompt history, and runtime configs live in `DATA_DIR`:

- If `AJA_DATA_DIR` is set, that path is used.
- Else if `<PROJECT_ROOT>/.aja` exists, that local directory is used.
- Otherwise the OS user data directory via `platformdirs.user_data_dir("AJA", "Anixes")` is used:
  - **Windows:** `C:\Users\<User>\AppData\Local\Anixes\AJA`
  - **macOS:** `~/Library/Application Support/AJA`
  - **Linux:** `~/.local/share/AJA`

Override explicitly (recommended for containers/VPS):

```bash
export AJA_DATA_DIR=/var/lib/aja
```

## `aja.json`

Validated against `AJAConfig` (`libs/aja-core/aja/config_schema.py`). If both `<PROJECT_ROOT>/aja.json` and `<DATA_DIR>/aja.json` exist and disagree on `active_model`, AJA logs a config-drift warning and prefers the writable workspace config (unless `AJA_CONFIG_PATH` is set).

> **Two config env vars:**
> - `AJA_CONFIG_PATH` points to the runtime JSON config (`aja.json`).
> - `AJA_CONFIG_FILE` points to the user paths TOML config (`~/.aja/config.toml`, with `[paths]` entries such as `vault_path`, `models_dir`, `llama_server_path`, `obscura_path`).

Key `swarm_settings` fields (nested inside `"swarm_settings"` — **not** top-level):
- `active_model`: canonical model ID (e.g. `"copilot:gpt-4.1"`)
- `operating_mode`: `"local" | "cloud" | "hybrid" | "swarm"` (`"offline"`/`"online"` aliases accepted)
- `offline_mode`: boolean
- `sandbox_mode`: `"local" | "docker"`
- `allow_out_of_bounds_paths`: boolean (default `false`)
- `embedding_backend`: `"auto" | "onnx" | "llama_cpp" | "sentence_transformers" | "mock"`
- `embedding_model`: e.g. `"all-MiniLM-L6-v2"`, `"bge-small-en-v1.5"`, `"bge-m3"`
- `fallback_chain`: ordered list of fallback model IDs

### Example `aja.json`

```json
{
    "project_name": "AJA",
    "territories": [
        {
            "path": "libs/aja-core",
            "health_cmd": "python -m aja status",
            "auto_heal": false
        }
    ],
    "swarm_settings": {
        "offline_mode": false,
        "max_agents": 5,
        "check_interval": 30,
        "active_model": "copilot:gpt-4.1",
        "operating_mode": "hybrid",
        "allow_out_of_bounds_paths": false
    },
    "mcp_servers": []
}
```

### MCP Server Configuration (`mcp_servers`)

Each entry in `mcp_servers` configures an external MCP server (client mode) validated by `MCPServerConfig` in `aja/config_schema.py`:

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `server_id` | `string` | *(required)* | Unique server identifier; tools are registered as `mcp.<server_id>.<tool>` |
| `transport` | `"stdio" \| "sse" \| "streamable_http"` | `"stdio"` | Transport protocol (`stdio` subprocess, remote `streamable_http`, or legacy `sse`) |
| `enabled` | `bool` | `true` | Only enabled servers are booted on startup |
| `command` | `string \| null` | `null` | Executable for `stdio` (required when `enabled=true`) |
| `args` | `list[string]` | `[]` | Arguments passed to the `stdio` command |
| `env` | `dict[string, string]` | `{}` | Per-server environment variables; supports `${ENV_VAR}` expansion (merged onto the MCP SDK's minimal safe OS baseline env — ambient AJA secrets are not leaked; unset vars are skipped with a warning) |
| `url` | `string \| null` | `null` | Endpoint URL for `streamable_http` / `sse` (required when `enabled=true`; skipped when `AJA_OFFLINE=1`; secrets in query/userinfo are redacted in status output) |
| `headers` | `dict[string, string]` | `{}` | Optional HTTP headers for `streamable_http` / `sse`; supports `${ENV_VAR}` expansion |
| `max_token_budget` | `int` | `4096` | Approximate output token cap (`~4 chars/token`) before truncating tool output |
| `timeout_s` | `float` | `30.0` | Per-server connect and tool-call timeout in seconds |
| `permission_scope` | `string \| null` | `mcp.<server_id>` | Base scope prefix checked by `PermissionEngine` (default policy: `"mcp.*": "ask"`) |

Use `AJA_MCP_BOOT_WAIT_S` (default `2.0`s for `aja run` when enabled servers exist; TUI and chat boot lazily in the background) to bound startup waiting.

## Verified GitHub Copilot Models

The shared model catalog (`aja/interface/tui_widgets/model_catalog.py`, reused by `aja setup`, `aja chat /models`, and `Ctrl+X m`) lists these verified live Copilot models first:

| Model ID | Endpoint | Context | Notes |
|----------|----------|---------|-------|
| `copilot:gpt-4.1` | `/chat/completions` | `128k` | Default; best overall for multi-step tool/agentic work |
| `copilot:gpt-4o` | `/chat/completions` | `128k` | Strong general runner-up |
| `copilot:gpt-4o-mini` | `/chat/completions` | `128k` | Fast and lightweight |
| `copilot:gpt-5.4-nano` | `/responses` | `400k` | Large-context option via `/responses` |

*(Actual availability depends on your Copilot plan/token; run `python tools/copilot_healthcheck.py` to probe your active token.)*

## Environment Variables & Secrets

Never commit API keys or tokens. Supply them via environment variables or a `.env` file loaded on startup:

- **Models & routing:** `AJA_ACTIVE_MODEL` (takes precedence over `AJA_MODEL`), `AJA_MODEL_CHAIN`, `AJA_FALLBACK_MODELS`, `AJA_OFFLINE`, `COPILOT_GITHUB_TOKEN`, `AJA_COPILOT_TOS_ACKNOWLEDGED`, `OPENAI_API_KEY`, `GOOGLE_API_KEY` / `GEMINI_API_KEY`, `OPENROUTER_API_KEY`, `GATE_API_KEY` / `GATEWAY_KEY`
- **Telegram:** `TELEGRAM_BOT_TOKEN` (legacy alias `TELEGRAM_TOKEN`), `TELEGRAM_ALLOWED_USER_ID` (plural alias `TELEGRAM_ALLOWED_USER_IDS` also accepted; mandatory on internet-facing hosts)
- **Paths & local tools:** `AJA_DATA_DIR`, `AJA_CONFIG_PATH` (`aja.json`), `AJA_CONFIG_FILE` (`config.toml`), `AJA_VAULT_PATH` (checked before `OBSIDIAN_VAULT_PATH`), `AJA_MODELS_DIR`, `AJA_LLAMA_SERVER_PATH`, `AJA_OBSCURA_PATH`, `AJA_EMBEDDING_BACKEND`
- **Security & API bridge:** `AJA_BATON_SECRET`, `AJA_API_TOKEN`, `AJA_ALLOWED_ORIGINS`

See [docker/.env.vps.example](../../docker/.env.vps.example) for a complete VPS template.
