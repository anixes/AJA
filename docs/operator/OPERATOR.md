# AJA Operator Manual

AJA is a local-first personal AI operator and durable execution runtime built for terminal use (`aja`), lightweight REPL sessions (`aja chat`), and 24/7 VPS hosting with Telegram and cron (`aja serve`).

---

## 1. CLI Entrypoints

| Command | Purpose |
|---------|---------|
| `aja` | Launch the full-screen Textual TUI (default on interactive TTYs) |
| `aja tui` | Force the full-screen Textual TUI |
| `aja chat` | Lightweight streaming `TerminalREPL` (good for SSH / piped streams) |
| `aja serve` | 24/7 headless daemon (Telegram/Discord gateway + cron scheduler + autonomy loop) |
| `aja run "<objective>"` | Execute a one-shot mission (`--swarm`, `--dry-run`, `--bg`, `--model`) |
| `aja setup` | Interactive configuration wizard |
| `aja doctor` | System diagnostics (`--ci` for quiet keyless checks, `--fix` for auto-remediation) |
| `aja status` | Active batons, tasks, and runtime status |
| `aja healthcheck --quick` | Lightweight container liveness probe (no LanceDB open) |

> **Note:** Legacy aliases `aja ws`, `aja workspace`, `aja daemon`, and `aja ui`/`aja live` map to `aja serve`, `aja chat`, or `aja tui` with a deprecation notice.

---

## 2. Interactive TUI (`aja`) Reference

### Modes & Autocomplete
- **`[BUILD]`** (emerald border): autonomous tool execution and file edits (still guarded by `CommandGuard` / `ApprovalGateCard`).
- **`[PLAN]`** (amber border): prepends a read-only planning policy (no mutating edits).
- **`/`** in composer: inline fuzzy slash-command popup (`/new`, `/sessions`, `/models`, `/agent`, `/build`, `/plan`, `/compact`, `/details`, `/export`, `/clear`, `/doctor`, `/status`, `/help`, `/exit`).
- **`@`** in composer: git-aware fuzzy file search relative to `Path.cwd()` (supports `#start-end` line ranges).
- **`!<cmd>`** in composer: inline shell command run in `Path.cwd()` via `CommandGuard`.

### Keybindings
| Key | Action |
|-----|--------|
| `Tab` | Toggle `[BUILD]` / `[PLAN]` (or accept highlighted completion when popup is open) |
| `Enter` | Submit prompt (or accept completion when popup is open) |
| `Ctrl+J` / `Alt+Enter` / `Shift+Enter` | Insert newline (use `Ctrl+J` or `Alt+Enter` in Windows PowerShell) |
| `Up` / `Down` | Navigate prompt history (when popup is closed) |
| `Ctrl+P` | Open fuzzy Command Palette |
| `Ctrl+O` | Open File Mention modal |
| `Ctrl+B` | Toggle Sidebar (session info, context bar, modified files, tool log, recent sessions) |
| `Ctrl+L` | Clear viewport and start fresh hero view |
| `Ctrl+X` then `n` | New session |
| `Ctrl+X` then `l` | Sessions modal (search, switch/replay, rename `r`, delete `d`, export `x`) |
| `Ctrl+X` then `m` | Model selector modal (shared catalog + readiness indicator + local scan) |
| `Ctrl+X` then `a` | Agent specialist selector modal |
| `Ctrl+X` then `b` | Toggle Sidebar |
| `Ctrl+X` then `d` | Expand or collapse all tool, diff, and thinking cards |
| `Ctrl+X` then `c` | Compact current session history |
| `Ctrl+X` then `e` | Open draft prompt in `$VISUAL` / `$EDITOR` |
| `Ctrl+X` then `x` | Export current session transcript to Markdown |
| `Ctrl+X` then `h` | Open Help & keybindings modal |
| `Ctrl+X` then `q` / `Ctrl+Q` / `Ctrl+D` | Quit |
| `Escape` / `Ctrl+C` | Cancel leader or popup, else interrupt active turn (double `Ctrl+C` when idle quits) |
| `y` / `n` / `a` (on `ApprovalGateCard`) | Approve once / Deny / Allow matching shell prefix for the current session |

> `Ctrl+A` is intentionally left free for normal text editing. `Ctrl+M` and `Ctrl+S` are intentionally not bound due to `Enter`/XOFF terminal collisions.

---

## 3. Specialist Roles (`libs/aja-core/aja/cognitive/specialists.py`)

Switch roles inside `aja` (`Ctrl+X a` or `/agent <name>`) or `aja chat` (`/agent <name>`):

| Role | Name | Scoped Tools |
|------|------|--------------|
| `generalist` | `generalist_specialist` | `*` (all registered tools) |
| `coder` | `code_engineer_specialist` | `read_file`, `write_file`, `apply_patch`, `run_shell_command`, `git_status`, `git_diff`, `git_commit` |
| `researcher` | `web_research_specialist` | `search_web`, `fetch_url`, `read_file`, `write_file` |
| `sysadmin` | `sysadmin_specialist` | `inspect_host_hardware`, `run_shell_command`, `read_file`, `write_file` |

---

## 4. Skills & Memory

- **Persistent sessions (TUI):** stored atomically as JSON under `<DATA_DIR>/sessions/` with prompt history in `<DATA_DIR>/tui_history.json` and Markdown exports under `<DATA_DIR>/exports/`.
- **Skills:** inspected via `/skills` in `aja chat` from `SkillStore` (`aja/skills/skill_store.py`) and Markdown files in `~/.aja/skills/*.md`.

---

## 5. Diagnostics & Remote Operations

```bash
aja doctor                # full checks (Python, native ext, LanceDB, disk, auth)
aja doctor --ci           # quiet checks suitable for keyless CI environments
aja healthcheck --quick   # fast container liveness check
```

For VPS deployment using Docker Compose and Telegram remote control, see [VPS.md](VPS.md) and [TELEGRAM.md](../clients/TELEGRAM.md).
