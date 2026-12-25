# AJA Installation Guide

AJA runs on Windows, macOS, and Linux, or inside Docker on a VPS.

## Prerequisites
- **OS:** Windows, macOS, or Linux
- **Python:** 3.11 or 3.12 (CI tests on Python 3.12)
- **Rust:** Stable toolchain (only required when compiling `packages/aja-native` from source)

## Method 1: Local Editable Install (Recommended)

```bash
git clone https://github.com/anixes/AJA.git
cd AJA

# Full install (includes aja-copilot, Discord, browser, metrics, ConPTY on Windows)
pip install -e ".[all]"

# Or minimal + GitHub Copilot adapter
pip install -e ".[copilot]"
```

Verify the installation:

```bash
aja doctor
```

> [!TIP]
> **Windows with multiple Python installs (e.g., Python 3.12 + Anaconda):** If running `aja` raises `ModuleNotFoundError: No module named 'aja_copilot'`, check `Get-Command aja -All` and install the adapter into whichever Python owns the first `aja.exe` on `PATH`:
> ```powershell
> pip install --no-deps -e packages/aja-copilot
> ```

## Method 2: Docker / VPS (Recommended for 24/7)

```bash
cp docker/.env.vps.example docker/.env   # set TELEGRAM_BOT_TOKEN, TELEGRAM_ALLOWED_USER_IDS, AJA_ACTIVE_MODEL
docker compose -f docker/docker-compose.vps.yml build
docker compose -f docker/docker-compose.vps.yml up -d
```

See [VPS.md](VPS.md) for the full hardened VPS runbook (non-root container, zero inbound ports, healthcheck).

## Post-Installation

AJA stores LanceDB projections, config (`aja.json`), TUI sessions, and exports in `DATA_DIR`:

- **Windows:** `C:\Users\<User>\AppData\Local\Anixes\AJA` (or `<PROJECT_ROOT>\.aja` when present)
- **macOS:** `~/Library/Application Support/AJA`
- **Linux:** `~/.local/share/AJA`

Override with `AJA_DATA_DIR`, then run `aja setup` to initialize configuration and `aja` to launch the full-screen TUI.
