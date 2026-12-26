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

Validated against `AJAConfig` (`libs/aja-core/aja/config.py`). If both `<PROJECT_ROOT>/aja.json` and `<DATA_DIR>/aja.json` exist and disagree on `active_model`, AJA logs a config-drift warning and prefers the writable workspace config (unless `AJA_CONFIG_PATH` is set).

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

- **Models:** `AJA_ACTIVE_MODEL`, `COPILOT_GITHUB_TOKEN`, `AJA_COPILOT_TOS_ACKNOWLEDGED`, `OPENAI_API_KEY`, `GOOGLE_API_KEY` / `GEMINI_API_KEY`, `OPENROUTER_API_KEY`
- **Telegram:** `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USER_ID` (plural alias `TELEGRAM_ALLOWED_USER_IDS` also accepted; mandatory on internet-facing hosts)
- **Paths & Security:** `AJA_DATA_DIR`, `AJA_CONFIG_PATH`, `AJA_BATON_SECRET`, `AJA_EMBEDDING_BACKEND`

See [docker/.env.vps.example](../../docker/.env.vps.example) for a complete VPS template.
