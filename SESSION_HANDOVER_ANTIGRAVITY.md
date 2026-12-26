> [!WARNING] **Superseded / Historical Handover (Oct 2026)**
> This document reflects an older `native-worker-3` session workflow. For current repo state, verified models, CI status, and handover notes, see [`CONTEXT.md`](CONTEXT.md).

# 🛸 Antigravity Session Handover & Collaborative Workflow Guide

> **Target Audience**: Future Antigravity sessions and autonomous pair-programming agents resuming work on this repository.  
> **Repository**: `Project1(no-name)` / **AJA (Autonomous Journey Agent)**  
> **Active Branch**: `native-worker-3`  
> **Date**: 2026-10-23  

---

## 🎯 1. The Operator Persona & Communication Rules

- **Operator**: **Animesh Dwivedi** (Data Scientist & Machine Learning Engineer based in Lucknow, India).
- **Communication Protocol**:
  - **ADHD-Optimized**: Always lead with **Bottom-Line-Up-Front (BLUF)**. Use scannable, high-density bullet points.
  - **Zero Patronizing Fluff**: Avoid lecturing, conversational padding, or repetitive pleasantries.
  - **Clickable File Links**: Every mentioned file or code symbol must be a markdown link using `file:///` format (e.g., `[obsidian_store.py](file:///d:/AgenticAI/Project1%28no-name%29/libs/aja-core/aja/memory/obsidian_store.py)`).
  - **Empirical Validation**: Always verify code changes with real terminal commands (`pytest`, python one-liners against real files) before concluding.

---

## 🔁 2. Our Established Collaboration Workflow

The development pattern developed during this session follows the **Triad-Assisted Agent Loop**:

```
[Problem / User Request]
         │
         ▼
[Antigravity Pre-Analysis]
  • Diagnose root causes via AST, ripgrep, and code trace
         │
         ▼
[Consult Triad Architecture Council]
  • Run: python "$env:USERPROFILE\.gemini\config\skills\triad-consultation\scripts\consult_triad.py"
  • Council: GLM-5.3-Flash (320B MoE) + Qwen3.8-Flash (~180B MoE)
         │
         ▼
[Synthesize Consensus & Reject Bad Ideas]
  • Distill unanimous rulings (e.g. strict sandbox boundaries, static stop-word sets)
  • Reject layer violations (e.g. hardcoded conversational synonyms in storage engines)
         │
         ▼
[Surgical Implementation]
  • Minimal lines changed in libs/aja-core
         │
         ▼
[Automated & Real-Environment Verification]
  • Run pytest suite (all tests must pass)
  • Test against real environment (e.g. real vault at E:\PersonalVault)
         │
         ▼
[Deliver Concise BLUF Summary to Operator]
```

---

## 📜 3. Chronological Narrative of What Was Done in This Session

### Step 1: Obsidian as Universal Multi-Agent Long-Term Memory (ADR-001)
- Operator proposed using their personal Obsidian vault (`E:\PersonalVault`) as a shared, long-term personal knowledge base (PKB) across human journaling and all AI agents (Antigravity, AJA, Triad).
- Established the **Quarantine / Staging Architecture**:
  - Agents write to `Inbox/<agent>/` with `status: draft`.
  - Human curator promotes verified knowledge into `Knowledge/<Category>/` with `status: verified`.
  - Invariant: Human daily logs and personal folders are strictly read-only for agents.
- Bootstrapped canonical notes:
  - `kb-fact-user-profile` (`Knowledge/Facts/User_Profile_Animesh_Dwivedi.md`)
  - `kb-pref-001` (`Knowledge/Preferences/User_Coding_and_Communication_Style.md`)
  - `kb-fact-projects-archive` (`Knowledge/Facts/Portfolio_Projects_Archive.md`)
  - `kb-fact-skills-inventory` (`Knowledge/Facts/Technical_Skills_Inventory.md`)
  - `kb-agents-registry` (`Agents/Agents_Registry.md`)
  - `project_aja_os` (`Projects/AJA OS.md`)
  - `kb-adr-001` (`Knowledge/Decisions/ADR_001_Universal_MultiAgent_PKB.md`)

### Step 2: Dynamic Vault Discovery Skill
- Created the [obsidian-vault-memory](file:///C:/Users/Asus/.gemini/config/skills/obsidian-vault-memory/SKILL.md) skill in `C:\Users\Asus\.gemini\config\skills\`.
- Replaced hardcoded paths with dynamic multi-tiered vault resolution (`--vault` flag ➔ `OBSIDIAN_VAULT_PATH` env ➔ `.env` ➔ `obsidian.json` active vault lookup).

### Step 3: Terminal Assistant Failure Cascade & Triad Consultation #1
- Operator launched `python -m aja.cli.main` (`qwen3-8-flash-free`) and tested `"do you know me?"` and `"my name?"`.
- Hit a 3-stage failure cascade:
  1. **Bug 1 (Note ID vs Filename Mismatch)**: Notes have human-readable filenames (e.g. `User_Profile_Animesh_Dwivedi.md`) but structured frontmatter IDs (`id: kb-fact-user-profile`). `_get_note_path()` used `rglob(f"{safe_id}.md")`, causing `read_memory_note` to return `None`.
  2. **Bug 2 (Unsafe Fallback Sandbox Violation)**: Because `read_memory_note` failed, the model attempted to call `list_directory('E:\PersonalVault')`. Because `E:\PersonalVault` is outside workspace root `C:\Users\Asus`, AJA's sandbox correctly raised `SandboxViolationError`.
  3. **Bug 3 (Crash in Error Handler)**: `direct_loop.py` evaluated `hooks.on_quota_exceeded`, but `conversation.py` passed a `SimpleNamespace` without that attribute, crashing the turn with `AttributeError` (`EXECUTE_FAILED`).
- **Triad Verdict**: Patch Bug 3 (safe dispatch) ➔ Bug 1 (ID caching) ➔ Bug 2 (actionable tool guidance). **Never relax sandbox boundaries for raw drive paths**.
- **Fixes Applied**:
  - `libs/aja-core/aja/orchestration/direct_loop.py`: Safe `_dispatch_hook` with `getattr` and `callable` checks.
  - `libs/aja-core/aja/core/conversation.py`: Typed `DirectLoopHooks`.
  - `libs/aja-core/aja/memory/obsidian_store.py`: Two-tier index cache (`_id_to_path_cache` & `_rebuild_index_cache`) resolving YAML frontmatter IDs in $O(1)$.
  - `libs/aja-core/aja/orchestration/tools/native.py`: Clear actionable error in `read_memory_note` guiding model back to `search_vault` and forbidding filesystem tools on the vault.

### Step 4: Natural Language Query Miss & Triad Consultation #2
- Operator asked in terminal: `"hey who are you and who is me?"`.
- Model called `search_vault(query="who are you and who is me?")`.
- Vault returned empty because search was doing exact contiguous substring matching (`if query_lower in note.content.lower():`), completely missing frontmatter titles, IDs, and multi-word token overlap.
- **Triad Verdict**: Approved multi-tier token matching with static stop words, field expansion, and schema examples; rejected in-code hardcoded synonyms.
- **Fixes Applied**:
  - `libs/aja-core/aja/memory/obsidian_store.py`: Upgraded `search_vault` with `_STOP_WORDS`, field expansion (`content`, `tags`, `id`, `title`, `filename`), exact phrase boost, token match scoring, and AND-boosting.
  - `libs/aja-core/aja/cognitive/prompts.py`: Instructed agent to emit concise keyword queries (`user profile`, `agents`).
  - `libs/aja-core/aja/orchestration/tools/native.py`: Added tool schema examples and zero-result search hints.
  - `tests/python/unit/test_obsidian_store.py`: Added 3 regression tests. All 58 unit tests passing. Real vault searches verified (user profile ranks #1).

### Step 5: Triad Model Specifications Clarification
- Corrected initial misconception regarding model sizes:
  - `qwen3-8-flash-free`: **~176B–180B Sparse MoE** (~6B–7.3B active per token across 512 experts).
  - `glm-5-3-flash-free`: **320B Sparse MoE** (18B active per token, ~328 GB FP8 disk footprint).
- Clarified that Triad operates with true frontier MoE reasoning capacity while retaining low-latency token dispatch.

### Step 6: Dedicated Triad Consultation Skill Created
- Built custom skill [triad-consultation](file:///C:/Users/Asus/.gemini/config/skills/triad-consultation/SKILL.md) in `C:\Users\Asus\.gemini\config\skills\triad-consultation\`.
- Created standalone helper script [consult_triad.py](file:///C:/Users/Asus/.gemini/config/skills/triad-consultation/scripts/consult_triad.py). Tested and validated via smoke test.
- Mirrored skill into workspace root at `.agents/skills/triad-consultation/`.

---

## 💻 4. Comprehensive File-by-File Code Changes & Diffs

Here is the exact index of all modified, newly created, and verified files in this session:

### 1. `libs/aja-core/aja/memory/obsidian_store.py` (Core Memory Store)
- **File Link**: [obsidian_store.py](file:///d:/AgenticAI/Project1%28no-name%29/libs/aja-core/aja/memory/obsidian_store.py)
- **Changes**:
  - **Static Stop Words**: Added `_STOP_WORDS = frozenset({...})` containing common English words (`who`, `are`, `you`, `and`, `is`, `me`, etc.) to prevent stop words from breaking keyword extraction.
  - **Two-Tier $O(1)$ ID Cache**:
    - Added `self._id_to_path_cache: Dict[str, Path] = {}` in `__init__`.
    - Added `_rebuild_index_cache(self)` to parse YAML frontmatter `id` as well as markdown file stems across the vault.
    - Updated `_get_note_path()`: fast cache check ➔ direct file check ➔ scan-on-miss fallback.
    - Cache synchronization in `create_note`, `promote_draft`, and `delete_memory_note`.
  - **Multi-Tier Relevance Search in `search_vault`**:
    - Tokenized query, stripped punctuation, filtered by `_STOP_WORDS` with min-length $\ge 2$.
    - Expanded search fields: `content`, `tags`, `id`, `title` (from frontmatter metadata), and `filename`.
    - Exact phrase match boost (+60 tags/id/title/stem, +35 content).
    - Token hits: tags (+15/token), id/title/stem (+12/token), content (+3/token).
    - All-token match boost (+25).
    - Sort results by `(score, updated_at)` descending.

### 2. `libs/aja-core/aja/orchestration/direct_loop.py` (Execution Loop & Hooks)
- **File Link**: [direct_loop.py](file:///d:/AgenticAI/Project1%28no-name%29/libs/aja-core/aja/orchestration/direct_loop.py#L780-L815)
- **Changes**:
  - Added defensive `_dispatch_hook(hooks, hook_name, *args, **kwargs)` helper that safely checks `getattr(hooks, hook_name, None)` and `callable(...)`.
  - Replaced all 5 bare invocations of `hooks.on_quota_exceeded(...)` with `_dispatch_hook(hooks, "on_quota_exceeded", ...)`.
  - Prevents fatal `AttributeError` when hooks are missing attributes during quota or sandbox errors.

### 3. `libs/aja-core/aja/core/conversation.py` (Terminal Conversation Engine)
- **File Link**: [conversation.py](file:///d:/AgenticAI/Project1%28no-name%29/libs/aja-core/aja/core/conversation.py#L125-L135)
- **Changes**:
  - Imported `DirectLoopHooks` from `aja.orchestration.direct_loop`.
  - Replaced ad-hoc `SimpleNamespace(on_command=..., on_tool_result=..., on_synthesis=...)` with typed `DirectLoopHooks(on_command=..., on_quota_exceeded=None)`.

### 4. `libs/aja-core/aja/orchestration/tools/native.py` (Native Tool Registry & Schemas)
- **File Link**: [native.py](file:///d:/AgenticAI/Project1%28no-name%29/libs/aja-core/aja/orchestration/tools/native.py#L1045-L1075) and [lines 1945-2015](file:///d:/AgenticAI/Project1%28no-name%29/libs/aja-core/aja/orchestration/tools/native.py#L1945-L2015)
- **Changes**:
  - Registered 4 native memory tools: `search_vault`, `read_memory_note`, `record_memory`, `vault_health`.
  - Added memory tools to `CHAT` and `INTERACTIVE` profiles.
  - Added shell command interceptor blocking direct shell attempts to inspect `~/.aja` or vault paths.
  - Enhanced `search_vault` schema description with concrete examples (`search_vault(query='user profile')`).
  - Added structured zero-result feedback in `search_vault` with actionable query hints.
  - Added actionable error message in `read_memory_note` guiding model to `search_vault` and explicitly warning against filesystem fallback tools on the vault.

### 5. `libs/aja-core/aja/cognitive/prompts.py` (Cognitive System Prompts)
- **File Link**: [prompts.py](file:///d:/AgenticAI/Project1%28no-name%29/libs/aja-core/aja/cognitive/prompts.py#L46-L55)
- **Changes**:
  - Added **Memory Query Formulation**: instructs agent to emit concise keyword concepts (`query='user profile'`, `query='operator'`, `query='preferences'`, `query='agents'`) rather than long conversational questions.
  - Added **Identity & Context Recall**: explicitly instructs agent to query `'user profile'` and `'agents'` when user asks `"who are you?"`, `"who is me?"`, or `"do you know me?"`.

### 6. `tests/python/unit/test_obsidian_store.py` & `test_chat_and_vault_tools.py` (Unit Test Suites)
- **File Links**:
  - [test_obsidian_store.py](file:///d:/AgenticAI/Project1%28no-name%29/tests/python/unit/test_obsidian_store.py#L520-L570)
  - [test_chat_and_vault_tools.py](file:///d:/AgenticAI/Project1%28no-name%29/tests/python/unit/tools/test_chat_and_vault_tools.py)
- **Changes**:
  - Added `test_search_vault_token_matching` (multi-word natural language query matching).
  - Added `test_search_vault_field_expansion` (matching across title and note ID).
  - Added `test_search_vault_scoring_ranks_metadata_higher` (verifying relevance ranking order).
  - Fixed subcategory directory initialization test.
  - Added dedicated test suite for `CHAT` and `INTERACTIVE` tool profiles verifying memory tools inclusion and exclusion of mobile/desktop tools.
  - All **58 tests pass**.

### 7. `pyproject.toml` (Project Dependencies)
- **File Link**: [pyproject.toml](file:///d:/AgenticAI/Project1%28no-name%29/pyproject.toml#L45-L52)
- **Changes**:
  - Added `pyyaml>=6.0` dependency to support robust YAML frontmatter parsing in `ObsidianVaultStore`.

### 8. Custom Skills Created
- **Triad Consultation**:
  - [`C:\Users\Asus\.gemini\config\skills\triad-consultation\SKILL.md`](file:///C:/Users/Asus/.gemini/config/skills/triad-consultation/SKILL.md)
  - [`C:\Users\Asus\.gemini\config\skills\triad-consultation\scripts\consult_triad.py`](file:///C:/Users/Asus/.gemini/config/skills/triad-consultation/scripts/consult_triad.py)
  - [`.agents/skills/triad-consultation/SKILL.md`](file:///d:/AgenticAI/Project1%28no-name%29/.agents/skills/triad-consultation/SKILL.md)
- **Obsidian Vault Memory**:
  - [`C:\Users\Asus\.gemini\config\skills\obsidian-vault-memory\SKILL.md`](file:///C:/Users/Asus/.gemini/config/skills/obsidian-vault-memory/SKILL.md)
  - [`C:\Users\Asus\.gemini\config\skills\obsidian-vault-memory\scripts\vault_helper.py`](file:///C:/Users/Asus/.gemini/config/skills/obsidian-vault-memory/scripts/vault_helper.py)

---

## 📌 5. Key Architectural Invariants for New Sessions

1. **Sandbox Confinement Invariant**:
   - Do **NOT** add `E:\PersonalVault` to generic filesystem allowed roots in `NativeToolRegistry` or `direct_loop.py`. Generic tools (`read_file`, `list_directory`, `edit_file`) are confined to `C:\Users\Asus` workspace.
   - All Obsidian vault read/write operations must strictly flow through domain tools: `search_vault`, `read_memory_note`, `record_memory`, `vault_health`.

2. **Index Cache Synchronization**:
   - Any code modifying, creating, or moving notes in `obsidian_store.py` must update `self._id_to_path_cache` so $O(1)$ ID lookups never go stale.

3. **Search Querying Convention**:
   - When instructing or prompting agents on memory retrieval, always teach concise keyword queries (`user profile`, `skills`, `agents`, `preferences`) rather than natural language full-sentence questions.

4. **Testing Invariant**:
   - Always run the unit test suite before completing any task:
     ```powershell
     & 'D:\ANACONDA py\python.exe' -m pytest tests/python/unit/test_obsidian_store.py tests/python/unit/tools/test_chat_and_vault_tools.py -q
     ```

