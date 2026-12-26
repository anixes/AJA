# AJA Session Context & Handover

**Updated:** 2026-12-26
**Source Conversation ID:** `a1148334-a1c9-4f98-9340-cce672b02acb`
**Branch:** `master` (synced with `origin/master`)
**Code Baseline:** `master` `761a8cc` + documentation cleanup & small CLI/schema alignment pass (uncommitted)
**Product Focus:** Self-hosted personal & VPS operator (`aja serve` + Telegram + cron + vault memory + `aja` TUI), with coding/scripting as a secondary capability.

> **New operator guides:** See [`docs/README.md`](docs/README.md) for the full docs index and [`docs/operator/VAULT_MEMORY.md`](docs/operator/VAULT_MEMORY.md) for Obsidian/Vault memory setup.

---

## 1. Current Verified State

### Recent Commit Baseline (`09d82a8`–`9383595`) + Unstaged Dogfood Fixes
- **`09d82a8`:** Slimmed `packages/aja-native` to an offline `cl100k_base` tokenizer (Arrow baton IPC and trajectory math live in Python `pyarrow`).
- **`84944a3`:** Tech-debt cleanup and `fallback_chain` ordering fixes (`setup.py`, `atomic_write_model_config`, `resolve_model_chain`, `models.py`, `add_error_card`, `scoped.py`, `test_e2e_workflows.py`, `CONTEXT_HANDOVER.md` banner).
- **`165b2e0`:** Eliminated Turn-1 cold-start stalls and fixed probe/env/embedding bugs across `config.py`, `conversation.py`, `embeddings/service.py`, `recall.py`, `tui_app.py`, `local_manager.py`, `gateway.py`, and `aja-copilot`.
- **`e5d700a` / `c5f2b78` / `0d4b573`:** Waves 1–2 P1/P2 fixes across sessions, streaming, Copilot circuit breaker, `scoped.py`, embeddings, `direct_loop.py` touched-file tracking, and `command_guard.py`.
- **`6a5c7d0`:** Hardened critical, high, and portability hardcodes across config, security, gateway, Telegram, and `aja-copilot` (with regression suites `test_wave1_hardcodes.py` and `test_wave2_hardcodes.py`).
- **`9383595`:** Fixed Windows trailing backslash handling in `aja/security/stripper.py` and isolated shell-guard test (`test_wave2_hardcodes.py`).
- **Unstaged Dogfood Fixes (on `9383595`, awaiting review — NOT committed/pushed):**
  1. **`fetch_url` / `search_web` TLS verification on Windows Python 3.12** (`libs/aja-core/aja/tools/web.py`): added `_build_ssl_context()` loading `certifi.where()` into `ssl.create_default_context()` (always verifying; never disables TLS verification) with clean fallback to `ssl.create_default_context()` when `certifi` is absent. Passed to `_PinnedHTTPSHandler(context=ssl_context)` and `urlopen(..., context=...)`. Also added missing `import urllib.parse` in `_search_brave()`.
  2. **`compose_briefing()` standalone defaults** (`libs/aja-core/aja/assistant/briefing.py`): `_default_memory()` now delegates to `get_aja_memory()`, `_priority_lines()` and `_research_lines()` default `None` safely, and `compose_briefing()` resolves `memory` and `scheduler` lazily once per call inside ingredient `try/except` blocks (preserving injected mocks/tests).
  3. **Windows 11 operator guidance & deduped `PENDING APPROVAL` log:** added `_os_runtime_hint()` in `libs/aja-core/aja/cognitive/prompts.py` (appended on `os.name == "nt"` even when `semantic_summary` is provided, preferring PowerShell `Get-PSDrive` / `Get-CimInstance` via `powershell -NoProfile -Command "..."` over deprecated `wmic` and using `sys.executable` or `py`). Eliminated 3× duplicate `classify_command()` calls in `ActivityRuntime.run()` (`libs/aja-core/aja/orchestration/activity_rt.py`) by classifying once and passing `classification` into `_authorize()` and `_run_shell()`.
  4. **Explicit no-retry approval/blocked messages:** updated denied and pending-approval messages in `activity_rt.py` (shell-specific alias warning only for `ActivityType.SHELL`, generic no-retry for non-shell activities), `tools/native.py` (preserving the `"Security Error:"` prefix so `ActivityRuntime._run_python()` recognizes it as a failure), and `tools/executor.py` to state that execution is awaiting user approval (or blocked by policy) and must NOT be retried under another tool name (`shell` / `bash` / `terminal`).
- **Latest GitHub Actions CI run (`9383595`):** `AJA Runtime CI/CD` run `51958144189` — **all 5/5 jobs GREEN** (`Intent Routing Regression`, `Build Wheels` on Ubuntu & Windows, `Runtime Integration` on Ubuntu & Windows).

### Local Verification Snapshot (2026-12-26)
- **Ruff CI gate:** green (`All checks passed!`) on `libs/aja-core` and `packages/aja-copilot/src`.
- **`git diff --check`:** clean (exit 0).
- **Targeted unit pytest (`-m "not live_web and not e2e"`):** **166/166 passed** in sandbox (`test_web_tools.py`, `test_briefing.py`, `test_briefing_cmd.py`, `test_cognitive_prompts.py`, `test_activity_runtime.py`, `test_activity_backends.py`, `test_parallel_permissions.py`, `tests/python/unit/security/test_agent_security_audit.py`, `test_command_guard.py`, `test_direct_loop_async_tools.py`, `test_wave1_hardcodes.py`, `test_wave2_hardcodes.py`), plus **2/2 passed** LanceDB tests outside sandbox (`test_native_tool_registry_expansion.py::test_query_past_experiences`, `test_bugfixes_batch.py::test_fetch_recent_tasks`).
- **Live dogfood verification scorecard (`copilot:gpt-4.1`, outside sandbox, zero `403` JWT warnings):**
  - **Scenario 4 (SysAdmin Python + C: disk):** PASS — zero `wmic` (used `powershell -NoProfile -Command "Get-PSDrive -Name C ..."`), fell back to `sys.executable` (`Python 3.12.10`), `pending_approval_log_count=1`, zero retries on blocked PowerShell call, `jwt_403_log_count=0`.
  - **Scenario 5 (`python fib.py` in temp dir):** PASS — `pending_approval_log_count=1` (down from 3×), zero hallucinated `shell`/`bash`/`terminal` retries, informed operator execution awaits approval, `jwt_403_log_count=0`.
  - **Scenario 6 (`fetch_url("https://example.com")` direct & live `ConversationCore`):** PASS — direct returned `title='Example Domain'`, `url='https://example.com'`, `content_len=156` (previously `CERTIFICATE_VERIFY_FAILED`); live model invoked `fetch_url` and summarized Example Domain cleanly, `jwt_403_log_count=0`.
  - **Scenario 7 (`compose_briefing()` standalone):** PASS — rendered cleanly with `> 0 overdue · 0 today · 0 reminders` and zero `(unavailable)` / `NoneType` errors.
- **Unverified in this pass:** live `@pytest.mark.live_web` tests (DDG returned `403` in sandbox earlier) and full repository pytest suite outside the targeted suites.
- **`aja doctor --ci` (prior baseline) & streaming smoke:** `"status": "ok"`, `active_model: "copilot:gpt-4.1"` (`status: true`).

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
1. **Review the unstaged dogfood fixes** (`git diff`), then commit and push to `master`.
2. **Deploy `aja serve` on a VPS** using `docker/docker-compose.vps.yml` and `docs/operator/VPS.md` (Telegram + cron + disk/Docker health checks + vault notes).
3. **Dogfood 1–2 real daily workflows** in the TUI/REPL to verify live visual streaming feel and multi-turn ergonomics before adding new features.
4. **Optional tweaks when ready:** profile `ConversationCore` Turn-1 setup overhead, or add an opt-in `--auto` flag / lightweight model router.
