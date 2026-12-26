# Architecture Overview

AJA is an ambient, local-first **Autonomous Cognitive Agent OS** and replay-authoritative durable execution substrate. This document describes the high-level system topology and the fundamental design decisions underlying the architecture.

---

## System Topology

AJA enforces a clean separation between **Clients & Gateways**, the **Cognitive Agent OS & Specialists**, the **Kernel Scheduler & Multi-Workspace Manager**, and the **Hybrid Memory Substrates**.

```mermaid
graph TD
    subgraph Clients & Gateways
        CLI[Terminal CLI / aja ws]
        TUI[Textual TUI]
        TG[Telegram Remote Gateway]
        HTTP[HTTP / API]
    end

    subgraph Cognitive Layer [CoALA / Magentic-One / CodeAct]
        CogOrch(Cognitive Orchestrator)
        SysAdmin(SysAdmin Specialist)
        WebResearch(Web Research Specialist)
        CodeEngineer(Code Engineer Specialist)
        CodeAct(CodeAct Execution Engine)
    end

    subgraph Kernel & Workspaces [AIOS Substrate]
        KernelSched(Priority Kernel Scheduler)
        WSMgr(Multi-Workspace Manager)
        ActivityCtx(ActivityContext / Replay Interception)
        CommandGuard(Ambient / Workspace CommandGuard)
    end

    subgraph Hybrid Storage & Memory Substrates
        WM[(Working Memory: Coroutine RAM)]
        SM[(Semantic Memory: ~/.aja/state/semantic.json)]
        PM[(Procedural Memory: ~/.aja/skills/)]
        EM[(Episodic Memory: LanceDB Vector Tables)]
        Journal[(Append-Only .jsonl Event Journal)]
        SQLiteDB[(SQLite State & Task Lineage: WAL)]
    end

    CLI --> |ws add / run / use| WSMgr
    CLI --> |missions / chat| CogOrch
    TG --> |remote commands| KernelSched
    
    KernelSched --> CogOrch
    CogOrch --> |routes to| SysAdmin
    CogOrch --> |routes to| WebResearch
    CogOrch --> |routes to| CodeEngineer

    SysAdmin --> CodeAct
    WebResearch --> CodeAct
    CodeEngineer --> CodeAct

    CogOrch <--> WM
    CogOrch <--> SM
    CogOrch <--> PM
    CogOrch <--> EM

    CodeAct --> |validates & runs| CommandGuard
    CodeAct --> ActivityCtx
    ActivityCtx --> |records step result| Journal
    Journal --> SQLiteDB
```

---

## Event-Sourcing Architecture

### The Journal is the Source of Truth

All mission and task state originates from the **append-only `.jsonl` event journal**. LanceDB tables are **read-projections** derived from the journal — they are never authoritative.

```
Event Occurs
    │
    ▼
journal.append(event)          ← Always first, atomic write
    │
    ▼
reducer.apply(event, state)    ← Pure function, no side effects
    │
    ▼
projection.upsert(new_state)   ← LanceDB read-projection update
```

**Key invariants:**
1. No event is ever mutated or deleted from the journal.
2. The `MissionReducer` is a pure function: `(events[]) → state`.
3. `aja doctor` verifies journal/projection health (legacy `aja rebuild-projections` is deprecated).

### Durable Activity Execution

`ActivityContext` (a `ContextVar`-based manager) wraps each execution step:
- In **live mode**: executes the step, records result in the journal, returns result.
- In **replay mode**: reads the stored result from the journal, returns it without re-executing.
- On **divergence**: raises `ReplayDivergenceError` — the runtime fails fast rather than silently lying.

This provides Temporal-style durable execution semantics without an external workflow engine dependency.

### Schema Versioning

Every journal event carries a `schema_version` field. The `VersionedEventRehydrator` in `event_schema.py` handles forward-compatibility migrations, ensuring old journals replay correctly after schema upgrades.

---

## Security & Execution Boundaries

AJA enforces defense-in-depth across every layer of execution:

1. **CommandGuard Fail-Fast Filter**: Shell commands are analyzed via regex and AST before permission authorization or process spawning. High-risk commands (e.g., destructive system mutations, fork bombs) are immediately rejected in `<1ms`.
2. **Permission Engine**: Scoped access policies (`shell.*`, `mcp.*`, `browser.*`, `desktop.*`, `fs.*`) govern tool invocations. Automated test environments bypass interactive prompt timeouts (`PYTEST_CURRENT_TEST`) to prevent test hangs.
3. **Workspace Isolation & Git Diffs**: Sandbox executions operate in isolated ephemeral copies with heavy asset ignore lists (`.understand-anything`, `docker`, `docs`, `packages`) and automated `git diff` tracking to detect unauthorized file tree mutations.
4. **Intent Router Fast-Path**: Layer 1 deterministic matching fast-paths direct terminal and file commands (`dir`, `ls`, `read`, `open`) directly into execution, bypassing expensive multi-second LLM classification latency.

---

## Hybrid Rust/Python Design Philosophy

AJA is built as a hybrid runtime to maximize both performance and developer velocity.

### What Python Owns (`libs/aja-core`)
Python owns high-level I/O operations, orchestration logic, the `asyncio` event loop, shell semantics (via `subprocess`), Apache Arrow baton IPC (via `pyarrow`, Columnar Baton Schema v2), trajectory window management (`aja/gateway/orchestrator.py` + `aja/utils/tokenizer_map.py`), and the event journal.
- **Rationale**: Python + `pyarrow` provide fast zero-copy IPC reads, clean schema evolution, and rapid iteration across async scheduling (`aja/scheduler/cron_scheduler.py`), client adapters, and event-sourcing infrastructure.

### What Rust Owns (`packages/aja-native`)
Rust owns the lean offline `cl100k_base` BPE tokenizer (`count_tokens` and `count_tokens_batch`) built on `tiktoken-rs` with a SHA-256-verified vendored blob.
- **Rationale**: Tokenization is pure CPU work that benefits from compiled Rust and GIL-free execution (`py.detach`). Both functions use `encode_ordinary` so untrusted strings (e.g., `<|endoftext|>`) cannot spoof token counts. Arrow IPC, JSON handling, and trajectory window math live in Python so the native extension stays tiny and free of duplicate schemas.

---

## Core Directives

1. **Event Journal Supremacy**: The `.jsonl` journal is immutable and authoritative. LanceDB tables are projections only.
2. **Explicit Data Ownership**: No global mutable state exists outside the journal and the strictly-locked `_IN_MEMORY_BATONS` buffer.
3. **Protocolized Persistence**: The orchestration engine does not know about LanceDB; it speaks to a `RuntimeTaskStore` protocol.
4. **Deterministic Constraints**: Tasks are bounded by time (default 10-minute / `600.0s` scheduled job timeout via `_DEFAULT_JOB_TIMEOUT_S` / `AJA_JOB_TIMEOUT_S`; `ExecutionPolicy.max_timeout` defaults to `900.0s`) and resources (sandbox constraints). Nondeterminism introduced by LLM planners is caged by the deterministic runtime loop. See [Resource Governance](GOVERNANCE.md) for enforcement details.
5. **Fail-Fast Divergence**: Any mismatch between live execution and journal replay is a `ReplayDivergenceError` — the system never silently lies about state.
