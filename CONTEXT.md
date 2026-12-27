# AJA Session Context & Handover

**Updated:** 2026-12-27
**Branch:** `master` (ahead of `origin/master` by 3 local commits: `eb2a7f4`, `e7f6f13`, `eccb7b1` — pending push once `github.com:443` clears)
**Code Baseline:** `master` `eccb7b1` (P0–P2 committed locally) + **unstaged P3** (Copilot/dashboard/hygiene/`CONTEXT.md`, awaiting review)
**Product Focus:** Self-hosted personal & VPS operator (`aja serve` + Telegram + cron + vault memory + `aja` TUI), with coding/scripting as a secondary capability.

> **New operator guides:** See [`docs/README.md`](docs/README.md) for the full docs index and [`docs/operator/VAULT_MEMORY.md`](docs/operator/VAULT_MEMORY.md) for Obsidian/Vault memory setup.

---

## 1. Current Verified State

### Recent Commit Baseline (`761a8cc` → `eccb7b1`) + Unstaged P3
- **`761a8cc`:** Fixed `fetch_url`/`search_web` TLS verification (`_build_ssl_context()` with `certifi`), `compose_briefing()` standalone defaults, Windows 11 operator hint (`_os_runtime_hint()`), deduped `PENDING APPROVAL` logs, and explicit no-retry approval/blocked messages.
- **`47cc02b`:** Overhauled repo docs (`docs/README.md`, `docs/operator/VAULT_MEMORY.md`, `scripts/README.md`), and aligned CLI/config defaults.
- **`f6832fa`:** Completed end-to-end MCP client (`streamable_http`, env isolation, catalog refresh, `test_mcp_integration.py`).
- **`b945fe7`:** Wave 1 fixes — scheduler metadata, autonomy/reflection, `remote_control`, `lm_studio`, goal engine, and cleaned fake surfaces.
- **`649f631`:** Waves 2–3 & CI — hardened Telegram/scheduler/VPS/approvals, ACP streaming, eval CLI, and `test_wave3_polish.py`.
- **`f5230fb`:** Wave 4 fixes — separated `execution_workspaces`, fixed FRAME timeline, planning contracts, feedback/metrics, and ToolGuard.
- **`cabc62f`:** CI stub — stubbed `verify_plan` in `test_goal_engine_execute_goal_inside_running_loop_failure_replan`.
- **`eb2a7f4` (P0, local ahead — push pending):** Pinned `mcp>=1,<2` in `pyproject.toml` to match installed v1 SDK.
- **`e7f6f13` (P1, local ahead — push pending):** Hardened `BatonManager`/maintenance, Vault indexing/paths (`obsidian_store.py`, `vault_indexer.py`), `ExperienceStore`, and calendar `graph_sync.py`.
- **`eccb7b1` (P2, local HEAD — push pending):** Implemented Telegram `/help`, `/missions`, `/clear`, `/sethome`, `/doctor`; fixed `parse_mode` and reminders; added Telegram Tier 3 (`audio_transcriber.py`, `tg_client.py`, `orchestrator.py`).
- **Unstaged P3 (on `eccb7b1`, awaiting review — NOT committed/pushed):**
  1. **4-link `extra_headers` / `Copilot-Vision-Request` chain:** keyed `_get_cached_provider_gateway()` (`llm.py`) and `get_async_openai_client()` (`client_factory.py`) by canonical sorted headers; updated `aclose_cached_client()` to close all header-keyed variants when `extra_headers=None`; passed `extra_headers` through `LLMGateway._get_adapter()` (`gateway.py`) into `OpenAICompatAdapter.__init__()` (`openai_compat.py`) before `_resolve_api_key()`.
  2. **Legacy `/tui` honesty & loop safety (`curses_tui.py`):** gated `generate_simulated_activity()` off by default (`simulate=None` defaults to `bool(dry_run)`), replaced deprecated `asyncio.get_event_loop()` with running-loop lookup + closed-loop `call_soon_threadsafe` guard, and pointed users to `aja` / `aja tui`.
  3. **Dashboard honesty, approval IDs & core hygiene:** updated `bridge.py` `build_status_payload()` (real paths, optional `psutil` CPU/RAM, `os`/`python`/`cores`, defensive LanceDB `table.stats()` fragment count — no fake `% 100` load or `Path("src")`), `app.js` (`!= null` checks and `"N/A"` fallbacks), `web/public/index.html` (`data-approval-id` + `{id}` POST body), `priority_engine.py` (`fromisoformat()` with UTC-aware comparisons), and `strategy_store.py` + `exploration.py` (dynamic `aja.config.DATA_DIR`, lazy singleton loading, `logger` instead of `print()`).
  4. **`packages/aja-copilot` polish:** per-loop weakref-keyed `asyncio.Lock` map guarded by `_state_lock` + `_restrict_file_acl(tmp_path)` before `os.replace()` in `token_manager.py`; verifying `_build_ssl_context()` (with `certifi`) on all 3 `urlopen()` calls in `auth.py`; routed `gpt-3.5-turbo`, `gpt-4-turbo`, `gpt-4.1-mini`, and `gpt-4.1-nano` to `/chat/completions` in `adapter.py`.
  5. **Regression tests:** added `tests/python/unit/test_p3_copilot_dashboard.py` and tightened `test_web_proxy.py` explicit approval ID assertions.
- **Pending GitHub push:** `eb2a7f4`, `e7f6f13`, `eccb7b1` (and P3 once reviewed/committed) are queued locally until `github.com:443` connectivity recovers. Last confirmed green GitHub Actions CI run before the outage was `9383595` (run `51958144189`, 5/5 jobs green).

### Local Verification Snapshot (2026-12-27, P3)
- **Prior baseline (`761a8cc`, 2026-12-26):** targeted unit suite **166/166 passed**, LanceDB **2/2 passed**, live `copilot:gpt-4.1` dogfood scenarios 4–7 passed.
- **P3 verification:** see P3 review report / re-run commands below (ruff CI gate, `git diff --check`, live LanceDB `Table.stats()` check, and 16 targeted pytest items incl. `packages/aja-copilot/tests/`).
- **Deferred roadmap items:** `/v1/responses` SSE streaming (deferred until live Copilot `/responses` access is restored), renaming/removing `copilot:claude-3.5-sonnet` across `context_window.py` and existing tests (kept pending live `/models` verification), and pushing `eb2a7f4` → `e7f6f13` → `eccb7b1` → P3 once `github.com:443` clears.

### Local Environment Notes (Windows)
- **Active Python for pytest:** `C:\Users\Asus\AppData\Local\Programs\Python\Python312\python.exe` (Textual `8.2.6`, Rich `15.0.0`).
- **Multiple `aja.exe` installs on `PATH`:** both `C:\Users\Asus\AppData\Local\Programs\Python\Python312\Scripts\aja.exe` and `D:\ANACONDA py\Scripts\aja.exe`. `packages/aja-copilot` is now installed editable into **both** (fixed `ModuleNotFoundError: No module named 'aja_copilot'` when running `aja` from `~`).
- **Ruff CI gate:**
  ```powershell
  & "D:\ANACONDA py\Scripts\ruff.exe" check --select F,B,C4,E7,SIM --ignore F401,B008,SIM108 libs/aja-core packages/aja-copilot/src
  ```
- **Rust (`packages/aja-native`):** Lean offline `cl100k_base` tokenizer (`count_tokens`, `count_tokens_batch` using `encode_ordinary` and `PyBackedStr`; Arrow baton IPC and trajectory math live in Python `pyarrow`). MSVC `link.exe` **is** installed locally via VS 2022 Build Tools (`C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat`), so `cargo test`, `cargo clippy --all-targets`, and `maturin build --release` all run locally.
- **Sandbox caveats:** `git` writes, `gh`, network/live LLM calls, and LanceDB-backed pytest runs require running outside the sandbox on Windows (`os error 5`). `.env` and keyring hold secrets — never print or commit them.

---

## 2. What Was Achieved (Chronological Milestones)

### Repo Cleanup, Hardening, VPS Readiness & CI Green
- Merged branches into `master`, audited and slimmed dead layers/unreachable modules/dead web UI tabs (`82df94f`), added VPS config/hardening (`5fc69d5`, `docker/Dockerfile` with `[vps,copilot]`), and fixed audit findings (`6e08a3f`–`7cc6e17`).
- Fixed Windows CI regressions: vendored `cl100k_base.tiktoken` LF preservation via `.gitattributes` (`e72ea64`), UTF-8 encoding in JS test piping (`9bafa99`), `pywinpty 3.x` teardown (`7cc6e17`), API/web fixes (`4fed02d`), `direct_loop` double-exec & E2E mock/echo fixes (`7572126`).
- Switched default `active_model` to `copilot:gpt-4o-mini` (later upgraded to `copilot:gpt-4.1` in Wave 1) and fixed live `tools/copilot_healthcheck.py` (`11daa82`, live check `HEALTHY`).

### OpenCode-Parity Textual TUI (`6d18625`)
Decomposed monolithic `tui_app.py` (2,779 lines) into `libs/aja-core/aja/interface/tui_widgets/` (`autocomplete.py`, `chrome.py`, `composer.py`, `helpers.py`, `messages.py`, `modals.py`, `model_catalog.py`, `sessions.py`) with backward-compatible re-exports in `tui_app.py`:
- **Fixed invisible chrome:** switched `HeaderBar` and `StatusBar` to borderless 1-row tinted bars (`content_region.height == 1`, responsive `ShortcutsHint`, `LEADER` pill, no overflow/clipping at `80×24`, `120×32`, `160×40`).
- **Honest state:** `get_git_branch()` returns `""` outside git repos (no fake `Branch: main`), real package version from metadata (`v0.1.0`), compact `ZeroStateHero` with clickable recent sessions (escaping `[brackets]`, sanitized/width-aware status lines, no dangling `│`).
- **Composer & keybindings:** inline fuzzy `/` commands and git-aware `@` file search (with `#start-end` line ranges), mode-tinted border (`BUILD` emerald / `PLAN` amber / `!` shell in `Path.cwd()`), Windows-safe multiline (`Ctrl+J` / `Alt+Enter` / `Shift+Enter`), prompt history, `$EDITOR` suspend (`Ctrl+X e`), and OpenCode `Ctrl+X` leader chords (`n`, `l`, `m`, `a`, `b`, `d`, `c`, `e`, `x`, `h`, `q`). Freed `Ctrl+A`; removed colliding `Ctrl+M` and `Ctrl+S`.
- **Backend truth & timeline:** added `ToolFinished.output`, extracted real `ActivityResult` (`data`, `stderr`, `modified_files`, `duration_ms`), forwarded `direct_loop` `token_usage` into `Final.usage`, switched `AssistantMessage` to throttled Rich `Markdown`, added `(+N -M)` diff counters + `Ctrl+X d` global expand/collapse, keyboard-navigable `ApprovalGateCard` (`y`/`n`/`a`, leader-safe), atomic `FileSessionStore` (new/switch/replay/rename/delete/export, stripping `[MODE: PLAN ...]`), shared `model_catalog.py`, clickable enriched `SidebarPanel`, and searchable auto-highlighted modals.
- **Error-card fix:** escaped `[code]` in `ConversationViewport.add_error_card` so Rich no longer swallows `[TURN_ERROR]`.
- **CLI alignment:** updated `registry.py`, `help_cmd.py`, `models.py`, and `repl.py`.

### Live Copilot Model Probe & Day-One Trust Fixes (`e9004d8`, `99f98e1`)
- Queried live `https://api.githubcopilot.com/models` (49 listed) and probed tool calling (`get_weather({"city":"Tokyo"})`) on the user's `.env` `COPILOT_GITHUB_TOKEN`:
  - **Verified working (`HTTP 200` + tool calling):**
    - `copilot:gpt-4.1` (`/chat/completions`, `128k`, `2359ms`) — **current default & best overall for agentic/tool work**
    - `copilot:gpt-4o` (`/chat/completions`, `128k`, `1969ms`)
    - `copilot:gpt-4o-mini` (`/chat/completions`, `128k`, `1672ms`)
    - `copilot:gpt-5.4-nano` (`/responses`, `400k`, `1750ms`)
    - *(Also `HTTP 200` on ping: `gpt-3.5-turbo` [16k] and `copilot-search-a`.)*
  - **Rejected (`HTTP 400 model_not_supported`):** `claude-haiku-4.5`, `claude-sonnet-5.6`, `gpt-5.3-codex`, `gpt-5.6-luna`, `gpt-6-luna`, `mai-code-2-flash`, `hawk-goshawk`, `hawk-redtail`. *(Note: Constellation Gate `gate:qwen` / `*-free` models are retired.)*
- Reordered `CURATED_MODELS` in `model_catalog.py` to put verified models first and exclude the 8 rejected IDs; synced `aja/cli/commands/setup.py` to derive Copilot choices from `CURATED_MODELS`.
- Fixed specialist tool-name drift in `libs/aja-core/aja/cognitive/specialists.py` to match `NativeToolRegistry` (`run_shell_command`, `git_status`, `git_diff`, `git_commit`, `inspect_host_hardware`, etc.) and added `tests/python/unit/test_day_one_trust_regressions.py`.

### CI Fixes (`116663b`, `5070738`)
- `116663b` — Updated `tests/python/test_remediation_phases.py::test_phase3_tui_app_bindings` for `ctrl_c` / `escape_action` (still asserting both delegate to `action_interrupt()`).
- `5070738` — Switched `FileSessionStore._now_iso()` to `timespec="microseconds"` and added `st_mtime_ns` tie-breaking in `list_sessions()` to fix a Linux sub-second ordering race.

### Docs Refresh (Committed After `5070738`)
- Updated `README.md`, `docs/operator/OPERATOR.md`, `docs/operator/CONFIGURATION.md`, `docs/operator/INSTALL.md`, and `docs/architecture/STRUCTURE_MAP.md` (verified zero broken relative Markdown links).

---

## 3. Known Caveats & Out-of-Scope Items
- **No global `--auto` toggle or auto model router:** `[BUILD]` still gates risky commands via `CommandGuard`/`ApprovalGateCard` (pressing `a` allows a shell prefix for the current session). `hybrid` mode only auto-routes vision calls.
- **Turn-1 cold-start vs warm TTFT:** warm `ConversationCore` multi-turn probe reached `first_delta` in `3.766s` (`final=4.125s`), comparable to raw `LLMGateway` (`3.703s`); an earlier cold-start probe saw `13.142s` single-turn / `25.151s` multi-turn (likely Copilot JWT/network jitter).
- **Unverified in live interactive session:** full visual multi-turn `copilot:gpt-4.1` TUI loop across exit/relaunch, `copilot:gpt-5.4-nano` inside full `direct_loop` via `/responses`, `Ctrl+X e` `$EDITOR` suspend, live Ollama/LM Studio scan, and non-Copilot live streaming endpoints (Anthropic/Google/OpenAI).
- **Historical files / minor notes:** `CONTEXT_HANDOVER.md` remains in the repo as a superseded historical reference pointing to `CONTEXT.md`. Local `llama-server` and `obscura_browser` binaries are not installed in this Windows environment (non-fatal preflight flags in `aja doctor --ci`).

---

## 4. Recommended Next Steps (Fresh Chat)
1. **Review the unstaged P3 changes** (`git diff`), then commit P3 on top of `eccb7b1`.
2. **Push `eb2a7f4` (P0) → `e7f6f13` (P1) → `eccb7b1` (P2) → P3** once `github.com:443` clears and confirm green CI across both Ubuntu and Windows.
3. **Revisit deferred Copilot items when live `api.githubcopilot.com` is reachable:** verify `/v1/responses` SSE streaming end-to-end and probe `claude-3.5-sonnet` against `/models`.
4. **Deploy `aja serve` on a VPS** using `docker/docker-compose.vps.yml` and `docs/operator/VPS.md`, then dogfood 1–2 real daily workflows in the TUI/REPL and Telegram.
