> [!WARNING] **Superseded Historical Snapshot (Oct 2026)**
> This document reflects an older `native-worker-3` / PKB / Constellation Triad snapshot (Constellation `*-free` models are retired and `cli.main` is obsolete; use `aja` / `aja.cli.registry`). For current repo state, verified models, CI status, and handover notes, see [`CONTEXT.md`](CONTEXT.md).

# 🧠 AJA System Context & Session Handover
**Timestamp**: 2026-10-23T20:18:00+05:30  
**Branch**: `native-worker-3`  
**Host Environment**: Windows 10 (AMD64), Python 3.11.7 (`D:\ANACONDA py\python.exe`)  
**Universal Multi-Agent PKB**: Obsidian Vault at `E:\PersonalVault`  

---

## 👤 1. Operator & Identity Context
- **Operator**: **Animesh Dwivedi** (Data Scientist & ML Engineer).
- **Location**: Lucknow, India.
- **Key Projects**:
  - **AJA OS**: Autonomous multi-agent cognitive architecture and execution kernel.
  - **NCR Property Intelligence System**: CatBoost ➔ FastAPI ➔ Docker ➔ Next.js 14 ➔ AWS production deployment.
  - **Llama MTP Build**: Multi-Token Prediction architecture.
- **Communication Protocol**:
  - **ADHD-Optimized**: Bottom-Line-Up-Front (BLUF), highly structured, scannable bullet points, zero patronizing lectures or conversational filler.
  - **Precision**: Clickable `file:///` paths for files and functions.

---

## 🏛️ 2. The Triad Architecture & Model Specifications
The system delegates complex architectural reviews, codegen, and terminal loops to the **Triad** via the Constellation Gateway (`https://gateway.constellationgate.ai/v1`):

1. **`constellation/qwen3-8-flash-free` (Qwen3.8 Flash)**:
   - **Total Parameters**: **~176B–180B Sparse MoE** (~125B base + 51B n-gram lookup + 4B MTP).
   - **Active Parameters**: **~6B–7.3B per token** (512 fine-grained experts, 10 routed + 1 shared active).
   - **Context Window**: 1,000,000 tokens (131k max output tokens).
   - **Role**: Ultra-fast terminal assistant and code synthesis worker.
2. **`constellation/glm-5-3-flash-free` (GLM-5.3 Flash)**:
   - **Total Parameters**: **320 Billion Sparse MoE (320B)**.
   - **Active Parameters**: **18B per token**.
   - **Context Window**: 1,000,000 tokens (131k max output tokens), native multimodal (vision/PDF/video).
   - **Role**: Architecture council reviews, deep logic auditing, and long-horizon planning.
3. **Primary IDE Agent**: **Antigravity** (Google DeepMind) operating in pair-programming capacity.

---

## 🛠️ 3. Critical Recent Milestones & Bug Fixes

### A. Universal Multi-Agent PKB Architecture (ADR-001)
- Configured `E:\PersonalVault` as the single source of truth across all human notes and agent memory.
- Staging Quarantine: Agents write to `Inbox/<agent>/` as `status: draft`. Human promotes to `Knowledge/<Category>/` as `status: verified`.
- Invariant: Human notes and daily logs are strictly read-only for agents.

### B. Two-Tier $O(1)$ Frontmatter ID Resolution
- **File**: `libs/aja-core/aja/memory/obsidian_store.py`
- **Problem**: Notes like `User_Profile_Animesh_Dwivedi.md` contain `id: kb-fact-user-profile` in YAML frontmatter. Previous `rglob(f"{safe_id}.md")` returned `None`, causing `read_memory_note` failures.
- **Solution**: Implemented `_id_to_path_cache` and `_rebuild_index_cache()` that indexes file stems, sanitized stems, and frontmatter `id` values. Synchronized on `create_note`, `promote_draft`, and `delete_memory_note`.

### C. Safe Hook Dispatch & Sandbox Integrity
- **Files**: `libs/aja-core/aja/orchestration/direct_loop.py` & `libs/aja-core/aja/core/conversation.py`
- **Problem**: When `read_memory_note` missed, model fell back to `list_directory('E:\PersonalVault')`. Sandbox blocked it (`E:` escapes workspace root `C:\Users\Asus`), but error handler evaluated `hooks.on_quota_exceeded`, which crashed with `AttributeError` on `SimpleNamespace`.
- **Solution**: Added `_dispatch_hook(hooks, hook_name, ...)` with `getattr` and `callable` safety. Typed `DirectLoopHooks` instantiated in `conversation.py`.
- **Security Boundary**: Maintained least-privilege boundary (vault operations must route through vault tools, never generic filesystem tools).

### D. Multi-Tier Token Relevance Search Engine
- **Files**: `libs/aja-core/aja/memory/obsidian_store.py`, `native.py`, `prompts.py`
- **Problem**: Exact substring matching in `search_vault` returned 0 results when queries contained punctuation or conversational phrasing (`who are you and who is me?`). Also skipped metadata (`id`, `title`).
- **Solution**:
  - Implemented multi-tier scoring with static stop-word filtering (`_STOP_WORDS`).
  - Search corpus expanded to include `content`, `tags`, `id`, `title` (from metadata), and `filename`.
  - Exact phrase match (+60/35), token match (+15/12/3), AND-boost (+25).
  - Schema updated with concrete keyword examples; zero-results returns actionable search hints.
  - System prompt updated to instruct agent to pass concise keywords (`user profile`, `agents`).

---

## 📂 4. Canonical Vault Knowledge Map (`E:\PersonalVault`)

| Note ID | Path | Description / Tags |
|---|---|---|
| `kb-fact-user-profile` | `Knowledge/Facts/User_Profile_Animesh_Dwivedi.md` | Operator profile, skills, contact, education (`#profile`, `#fact/user`) |
| `kb-pref-001` | `Knowledge/Preferences/User_Coding_and_Communication_Style.md` | ADHD guidelines, concise format, architecture standards |
| `kb-fact-projects-archive` | `Knowledge/Facts/Portfolio_Projects_Archive.md` | NCR Property Intelligence, AJA OS, Llama MTP details |
| `kb-fact-skills-inventory` | `Knowledge/Facts/Technical_Skills_Inventory.md` | Python, SQL, FastAPI, CatBoost, AWS, Docker |
| `kb-agents-registry` | `Agents/Agents_Registry.md` | Agent roles and staging write permissions |
| `project_aja_os` | `Projects/AJA OS.md` | High-level system architecture and roadmap |
| `kb-moc-001` | `Knowledge/Knowledge_MOC.md` | Universal Knowledge Map of Content hub |
| `kb-adr-001` | `Knowledge/Decisions/ADR_001_Universal_MultiAgent_PKB.md` | Architecture Decision Record for PKB structure |

---

## 🧪 5. Validation Suite & Verification Commands

1. **Unit Test Suite**:
   ```powershell
   & 'D:\ANACONDA py\python.exe' -m pytest tests/python/unit/test_obsidian_store.py tests/python/unit/tools/test_chat_and_vault_tools.py -v
   ```
   *Current Status*: **58 passed, 0 failed**.

2. **Real Vault Retrieval Check**:
   ```powershell
   & 'D:\ANACONDA py\python.exe' -c "from aja.orchestration.tools.native import NativeToolRegistry; reg = NativeToolRegistry(); print(reg.search_vault('user profile'))"
   ```
   *Verified*: Returns `kb-fact-user-profile` as Rank #1.

3. **AJA Terminal Assistant Interactive Launch**:
   ```powershell
   & 'D:\ANACONDA py\python.exe' -m aja.cli.main --model gate:qwen
   ```

---

## 🚨 6. Key Invariants for Successive Agents
- **Do not relax sandbox roots** for `E:\PersonalVault`. All vault interactions must pass through `search_vault`, `read_memory_note`, `record_memory`, and `vault_health`.
- **Never inspect memory using raw shell commands** (`dir`, `ls`, `find`).
- **Always preserve ADHD formatting**: BLUF, scannable bullets, zero fluff.
- **Consult with Triad**: On significant architectural shifts, invoke `scratch/consult_triad_*.py` using `constellation/glm-5-3-flash-free` and `constellation/qwen3-8-flash-free`.
