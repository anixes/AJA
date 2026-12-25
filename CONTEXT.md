# AJA Session Context & Handover

**Updated:** 2026-12-25  
**Source Conversation ID:** `a1148334-a1c9-4f98-9340-cce672b02acb`  
**Branch:** `master` (synced with `origin/master`)  
**Code Baseline:** `5070738` (green CI on Ubuntu & Windows + Docker image)  
**Product Focus:** Self-hosted personal & VPS operator (`aja serve` + Telegram + cron + vault memory + `aja` TUI), with coding/scripting as a secondary capability.

---

## 1. Current Verified State

### GitHub Actions CI on `5070738`
- **`Publish Docker Image` (`51651961772`):** `success` (`4m41s`)
- **`AJA Runtime CI/CD` (`51651961611`):** `success` (all 5 jobs green):
  - `Intent Routing Regression` + Ruff critical lint gate (`25s`)
  - `Build Wheels (ubuntu-latest)` (`1m14s`)
  - `Build Wheels (windows-latest)` (`3m24s`)
  - `Runtime Integration (ubuntu-latest)` (`4m39s`)
  - `Runtime Integration (windows-latest)` (`8m54s`)

### Local Environment Notes (Windows)
- **Active Python for pytest:** `C:\Users\Asus\AppData\Local\Programs\Python\Python312\python.exe` (Textual `8.2.6`, Rich `15.0.0`).
- **Multiple `aja.exe` installs on `PATH`:** both `C:\Users\Asus\AppData\Local\Programs\Python\Python312\Scripts\aja.exe` and `D:\ANACONDA py\Scripts\aja.exe`. `packages/aja-copilot` is now installed editable into **both** (fixed `ModuleNotFoundError: No module named 'aja_copilot'` when running `aja` from `~`).
- **Ruff CI gate:**
  ```powershell
  & "D:\ANACONDA py\Scripts\ruff.exe" check --select F,B,C4,E7,SIM --ignore F401,B008,SIM108 libs/aja-core packages/aja-copilot/src
  ```
- **Rust:** `cargo check` requires MSVC `link.exe` locally; wheels build cleanly in CI.
- **Sandbox caveats:** `git` writes, `gh`, network/live LLM calls, and LanceDB-backed pytest runs require running outside the sandbox on Windows (`os error 5`). `.env` and keyring hold secrets — never print or commit them.

---

## 2. What Was Achieved (Chronological Milestones)

### Repo Cleanup, Hardening, VPS Readiness & CI Green
- Merged branches into `master`, audited and slimmed dead layers/unreachable modules/dead web UI tabs (`82df94f`), added VPS config/hardening (`5fc69d5`, `docker/Dockerfile` with `[vps,copilot]`), and fixed audit findings (`6e08a3f`–`7cc6e17`).
- Fixed Windows CI regressions: vendored `cl100k_base.tiktoken` LF preservation via `.gitattributes` (`e72ea64`), UTF-8 encoding in JS test piping (`9bafa99`), `pywinpty 3.x` teardown (`7cc6e17`), API/web fixes (`4fed02d`), `direct_loop` double-exec & E2E mock/echo fixes (`7572126`).
- Switched default `active_model` to `copilot:gpt-4o-mini` and fixed live `tools/copilot_healthcheck.py` (`11daa82`, live check `HEALTHY`).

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
    - `copilot:gpt-4.1` (`/chat/completions`, `128k`, `2359ms`) — **best overall for agentic/tool work**
    - `copilot:gpt-4o` (`/chat/completions`, `128k`, `1969ms`)
    - `copilot:gpt-4o-mini` (`/chat/completions`, `128k`, `1672ms`) — **current default**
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
- **No true token-by-token streaming yet:** `ConversationCore._exec_chat` emits 3-word `Delta` chunks after `run_direct_loop()` returns.
- **No global `--auto` toggle or auto model router:** `[BUILD]` still gates risky commands via `CommandGuard`/`ApprovalGateCard` (pressing `a` allows a shell prefix for the current session). `hybrid` mode only auto-routes vision calls.
- **Unverified in live interactive session:** end-to-end `copilot:gpt-4o-mini` / `copilot:gpt-4.1` multi-turn TUI loop across exit/relaunch, `copilot:gpt-5.4-nano` inside full `direct_loop` via `/responses`, `Ctrl+X e` `$EDITOR` suspend, and live Ollama/LM Studio scan.
- **Minor pre-existing tech debt:** `setup.py` writes legacy `swarm_settings.models.*` keys; `tests/python/unit/interface/test_cli.py` patches `aja.main.cmd_status`; `add_error_card` escapes `code` internally while callers escape `message`; `TOOL_GROUPS["sys_tools"]` in `scoped.py` still lists 5 unregistered helpers; `test_e2e_workflows.py` uses `os.chdir(tmp_path)` without `WorkspaceContext`; `CONTEXT_HANDOVER.md` contains an older Oct 2026 PKB/Triad snapshot.

---

## 4. Recommended Next Steps (Fresh Chat)
1. **Deploy `aja serve` on a VPS** using `docker/docker-compose.vps.yml` and `docs/operator/VPS.md` (Telegram + cron + disk/Docker health checks + vault notes).
2. **Dogfood 1–2 real daily workflows** before adding new architecture (only fix friction encountered in real use).
3. **Optional tweaks when ready:** switch default `active_model` from `copilot:gpt-4o-mini` to `copilot:gpt-4.1` for stronger tool reliability, or add an opt-in `--auto` flag / lightweight model router.
