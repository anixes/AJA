# Cognitive Architecture: Frontier Autonomous Agent OS

AJA incorporates a state-of-the-art cognitive runtime synthesizing peer-reviewed research and enterprise standards in cognitive architectures, operating systems for language agents, executable action spaces, test-time compute, and temporal knowledge graphs.

---

## 1. Research & Industry Foundations

AJA's cognitive layer is built on five core pillars:

1. **CoALA 2.0 & Bi-Temporal Knowledge Graphs** (*Zep/Graphiti / Letta standard*):
   - Implements a bi-temporal relational graph separating **Valid Time** (when a fact was true in the environment) from **Transaction Time** (when the system recorded it). Contradictions are resolved non-destructively via cascade invalidation (`valid_to = now`), preserving full historical provenance.
2. **System-2 Test-Time Compute (TTC) & State Tree Backtracking**:
   - For high-stakes, ambiguous, or multi-step missions, AJA generates $N$ candidate execution branches, scores rollouts based on predicted utility, and maintains an in-memory state tree with checkpoints that automatically rewinds to the parent node upon step failures.
3. **Autonomous Procedural Self-Evolution** (*agentskills.io standard*):
   - Automatically distills winning multi-turn trajectories into verified, parameterized skills under `~/.aja/skills/<name>/` (`SKILL.md` + `run.py`) with AST dry-run validation gates.
4. **Persistent MCP Client Layer (`aja.api.mcp_client.MCPClientManager`)**:
   - Single canonical MCP client supporting `stdio` and `sse` transports, `${ENV_VAR}` environment/header expansion, runtime `tools/list` discovery, normalized `CallToolResult` / `isError` handling, and `max_token_budget` context protection.
5. **AIOS & Replay-Authoritative Execution Kernel**:
   - Host operating system kernel abstraction providing priority scheduling (`URGENT`, `NORMAL`, `BACKGROUND`), coroutine-isolated `WorkspaceContext`, and zero-copy Apache Arrow memory batons (`pyarrow`).

---

## 2. Memory Substrates (The CoALA 2.0 Bi-Temporal Stack)

AJA avoids using a single database as a catch-all memory store. Instead, each memory type is assigned to its optimal storage substrate:

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                    AJA FRONTIER COGNITIVE MEMORY STACK                      │
├───────────────────┬─────────────────────────┬───────────────────────────────┤
│ Memory Substrate  │ Storage Medium          │ Primary Function              │
├───────────────────┼─────────────────────────┼───────────────────────────────┤
│ Working Memory    │ Coroutine RAM / Context │ Sub-goals, hypotheses,        │
│                   │ *(design concept)*      │ observation scratchpad        │
├───────────────────┼─────────────────────────┼───────────────────────────────┤
│ Bi-Temporal Graph │ SQLite + FTS5           │ Entity-relationship graph     │
│ Memory            │ (`temporal_graph.db`)   │ with valid_time/valid_to      │
├───────────────────┼─────────────────────────┼───────────────────────────────┤
│ Episodic Memory   │ LanceDB Vector Tables   │ Trajectory post-mortems,      │
│                   │ (`aja_episodes`,        │ vector similarity recall      │
│                   │  `core_experiences`)    │                               │
├───────────────────┼─────────────────────────┼───────────────────────────────┤
│ Procedural Memory │ Filesystem Tree         │ Executable Python/Bash skills │
│                   │ (`~/.aja/skills/`)      │ (agentskills.io standard)     │
├───────────────────┼─────────────────────────┼───────────────────────────────┤
│ Hybrid Multimodal │ LanceDB + Obsidian Vault│ Dual-vector (BGE-M3 1024D +   │
│ Vault Memory      │ (`vault_multimodal_     │ Gemma 768D) with Pattern A+   │
│                   │  memory`)               │                               │
└───────────────────┴─────────────────────────┴───────────────────────────────┘
```

> **Implementation Status Note:** Symbols named `WorkingMemory`, `EpisodeReflection`, `SkillCompiler`, `ProceduralSkill`, `aja_episodic`, and `aja_episodic_reflections` in the design prose below are **conceptual targets** not present as classes/tables in the current codebase. Implemented equivalents are `aja_episodes`, `core_experiences` (`aja/memory/experience_store.py`), `SkillStore` (`aja/skills/skill_store.py`), `BiTemporalEntityGraph` (`aja/cognitive/temporal_graph.py`), and `vault_multimodal_memory` (`aja/memory/vault_indexer.py`).

### A. Working Memory *(conceptual)*
- Lives in volatile, coroutine-isolated memory (`ContextVar`).
- Tracks the active mission goal, sub-goal stack, scratchpad thoughts, and immediate tool observations.
- Uses sliding window compaction to avoid context window degradation during long-running tasks.

### B. Bi-Temporal Entity Graph (`BiTemporalEntityGraph`)
- Stored deterministically in `<DATA_DIR>/temporal_graph.db` (falling back to `~/.aja/state/temporal_graph.db` only if `DATA_DIR` is unavailable) with SQLite WAL mode and FTS5 full-text indexing.
- Tracks dual timelines (`valid_from` / `valid_to` vs `recorded_at`).
- Supports point-in-time historical queries (`get_entity_history`) and non-destructive fact invalidation, eliminating temporal vector collisions.

### C. Episodic Memory *(conceptual target `EpisodeReflection`; implemented via `aja_episodes` & `core_experiences`)*
- Stored in LanceDB vector tables (`aja_episodes`, `core_experiences`; conceptual target name: `aja_episodic_reflections`).
- Encapsulates past task trajectories, key lessons learned, error post-mortems, and successful strategies.
- Queried via cosine similarity to recall relevant past experiences before generating plans.

### D. Procedural Memory *(conceptual targets `ProceduralSkill` & `SkillCompiler`; implemented via `SkillStore`)*
- Stored in standard directory trees (`~/.aja/skills/<skill_name>/`).
- Adheres to the open **agentskills.io** format (`SKILL.md` frontmatter + markdown documentation + executable Python/Bash scripts).

### E. Hybrid Multimodal Vault Memory (`MultimodalVectorMemory` & `ObsidianVaultStore`)
- Physical files stored in local Obsidian markdown notes and `Attachments/` media folder.
- Powered by a dual-vector schema in LanceDB (`vault_multimodal_memory`):
  - `bge_vector` (1024D float32): Dense + BM25 sparse representation via `BAAI/bge-m3` for deep text, code snippets, notes, and exact technical entities.
  - `gemma_vector` (768D float32): Cross-modal representation via `EmbeddingGemma 2` for screenshots, diagrams, photos, and voice notes.
- **Pattern A+ Retrieval:** Fast-path modality routing (text $\to$ BGE-M3, media $\to$ Gemma) with automatic fallback to **Reciprocal Rank Fusion (RRF with $k=60$)** when primary confidence is sparse.
- **Semantic VLM Bridge:** Visual media ingested through the configured vision/VLM model to extract OCR text and dense structural descriptions, enabling text queries to recall visual assets.
- Detailed design: [docs/architecture/MULTIMODAL_MEMORY_SPEC.md](MULTIMODAL_MEMORY_SPEC.md).

---

## 3. System-2 Test-Time Compute (TTC) & Dynamic Backtracking

AJA transitions between **System-1 Fast Reflex** (direct tool execution / telemetry lookups) and **System-2 Test-Time Compute (TTC)**:

```mermaid
graph TD
    Goal[Mission Objective] --> Decision{Risk / Complexity Evaluation}
    
    Decision -->|Low Risk / Telemetry| Reflex[System-1 Fast Reflex Loop]
    Decision -->|High Risk / Refactor| TTC[System-2 TTC Planner]
    
    subgraph TTC Engine
        TTC --> Gen[Generate N Candidate Branches]
        Gen --> Score[Score Utility = P_success * (1 - 0.5 * Risk)]
        Score --> Tree[StateTree Checkpoint Execution]
        Tree --> Step{Step Execution}
        Step -->|Success| NextStep[Next Step / Complete]
        Step -->|Failure / Crash| Backtrack[Auto-Backtrack to Parent Checkpoint]
        Backtrack --> NextBranch[Try Next Highest Scoring Branch]
    end
    
    Reflex --> Outcome[Mission Outcome]
    NextStep --> Outcome
    Outcome --> Compiler[SkillCompiler Auto-Distillation]
    Compiler --> Skills[~/.aja/skills/]
```

---

## 4. Persistent MCP Client Layer

AJA integrates external apps and services via a single persistent `MCPClientManager` (`aja/api/mcp_client.py`):
- **Single Process Manager**: Shared singleton (`get_default_mcp_manager()`) wired across `aja serve`, `aja` TUI, `aja chat`, and `aja run`.
- **Dynamic Discovery & Pruning**: Auto-discovers tools via `tools/list`, registers them as `mcp.<server_id>.<tool>`, and prunes stale tools on reload or disconnect.
- **Context Budget & Error Guards**: Normalizes `CallToolResult` content blocks, preserves `isError`, enforces `max_token_budget` (~4 chars/token), and applies per-server `timeout_s`.
- **Transports & Secrets**: `stdio` subprocesses (with `${ENV_VAR}` expansion merged onto the MCP SDK's minimal safe OS baseline env so ambient secrets aren't leaked) and remote `streamable_http` / `sse` endpoints (with `${ENV_VAR}` headers; skipped when `AJA_OFFLINE=1`). All `mcp.*` calls are gated by `PermissionEngine` (default `"mcp.*": "ask"`).

---

## 5. Tiered System Prompt & SOUL.md Layering

AJA's system prompt is synthesized dynamically across 8 distinct architectural layers:

1. **Stable Tier (Identity & Voice)**: Loaded from `~/.aja/SOUL.md` or `DEFAULT_SOUL` (direct, developer-fluent, non-sycophantic, non-destructive bias).
2. **Specialist Role**: `SysAdminSpecialist`, `WebResearchSpecialist`, or `CodeEngineerSpecialist`.
3. **Unified CodeAct Action Space**: Python and Bash executable block guidelines.
4. **Workspace Context & Sandboxing**: Active workspace ID, root path, and boundary enforcement.
5. **Project Guidelines**: Auto-ingested from `AGENTS.md`, `CLAUDE.md`, or `.cursorrules`.
6. **Bi-Temporal Knowledge Graph Context**: Active environment facts and entity relations.
7. **Procedural Skills Registry**: Available custom skills in `~/.aja/skills/`.
8. **Episodic Recall**: Lessons learned from similar past missions.
