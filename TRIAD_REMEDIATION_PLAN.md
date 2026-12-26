> [!WARNING] **Superseded / Historical Remediation Plan**
> This plan captures a past remediation round. For current verified repo state, CI status, and active handover notes, see [`CONTEXT.md`](CONTEXT.md).

# 🏛️ Triad Architecture Council: AJA Core Remediation Plan

> **Authority**: Triad Architecture Council (GLM-5.3-Flash 320B MoE & Qwen3.8-Flash ~180B MoE via Constellation Gateway)  
> **Ruling**: Unanimous `[MODIFY]` with binding condition approval.  
> **Target**: `libs/aja-core/` (Session Management, Replay Determinism, Journal Snapshots, Subprocess Containment)

---

## Executive Context for Implementer Agents

A code-level audit of `libs/aja-core` confirmed four critical latent failure modes in AJA's execution engine:
1. **`InMemorySessionStore` GC Thrashing**: `copy.deepcopy()` was executed on every `load()` and `save()`, causing $O(N)$ CPU spikes and memory fragmentation on active sessions.
2. **Replay Fragility & Silent Data Corruption**: Durable activity IDs used call-site frame introspection (`sys._getframe(2)` lineno-based keys). Furthermore, `next_recorded_activity()` used an ambiguous base-name fallback that returned Step 0's results for Step 1 if they shared a function name.
3. **Linear Replay Degradation**: Pure event reducers replayed `.jsonl` from event 0 on every restart without snapshots, degrading startup time linearly ($O(E)$).
4. **Windows Subprocess Deadlocks & Orphaned Leaks**: Default OS pipes deadlocked when subprocess stdout exceeded buffer size during timeouts. Additionally, `process.kill()` on Windows left orphaned grandchild processes running in the background.

---

## Phase 1 (P0): Session Store Boundary Freezing
**Target File**: `libs/aja-core/aja/core/conversation.py`

### Changes Implemented
- Eliminated all calls to `copy.deepcopy()`.
- Implemented `_freeze_recursive()` returning `MappingProxyType` and `tuple` so snapshots returned by `load()` are strictly read-only and zero-copy.
- In `_stage_intake()`, unpacked the frozen snapshot into a turn-local mutable dictionary with fresh `history` and `tasks` lists.
- `InMemorySessionStore.save()` isolates stored state by saving fresh list copies of mutable collections.

---

## Phase 2 (P0): Content-Addressed Activity Replay Identity
**Target File**: `libs/aja-core/aja/runtime/execution/activity.py`

### Changes Implemented
- In `ActivityContext`, replaced line-number frame inspection (`sys._getframe(2)`) with content-addressed SHA-256 hashing:
  `sha256(canonical_payload)[:16]`.
- Pinned canonical argument formatting with `sort_keys=True`, `separators=(',', ':')`, `ensure_ascii=True`, `default=repr`.
- In `next_recorded_activity()`, eliminated ambiguous base-name fallback (`evt_base == target_base`) so exact match `evt_id == activity_id` is strictly enforced.
- In `@durable_activity` async and sync wrappers, canonicalized IDs prior to execution and ensured uniform ID matching across live and replay phases.

---

## Phase 3 (P0): Atomic Journal Snapshots
**File**: `libs/aja-core/aja/runtime/snapshot.py`

### Changes Implemented
- Implemented `write_snapshot_atomic(path, seq_no, schema_version, state)`:
  - Magic Header: `b"AJASNAP\x01"`
  - 4-byte big-endian payload length
  - 32-byte SHA-256 payload checksum
  - Serialized UTF-8 JSON payload
  - Atomic write via `.tmp` file + `os.fsync()` + bounded Windows `os.replace` retry loop (5 attempts with exponential backoff).
  - Orphaned tempfile cleanup in `finally`.
- Implemented `read_snapshot_validated(path)`:
  - Verifies magic header, length prefix, and SHA-256 checksum before parsing. Returns `None` on any corruption.

---

## Phase 4 (P1): Windows Subprocess Tree Governance
**Target File**: `libs/aja-core/aja/runtime/execution/governance.py`

### Changes Implemented
- Implemented `run_governed_process(cmd, timeout, cwd=None, env=None)`:
  - Spawned with `asyncio.create_subprocess_exec` using `stdout=asyncio.subprocess.PIPE`, `stderr=asyncio.subprocess.PIPE`, with a 1MB buffer limit to prevent pipe deadlocks.
  - Concurrent async `proc.communicate()` wrapped in `asyncio.wait_for`.
  - On timeout on Windows (`sys.platform == "win32"`), executes `taskkill /F /T /PID <pid>` to reap the entire process tree including grandchildren.
  - Residual pipe buffer draining before raising `TimeoutError`.

---

## Verification Suite

```powershell
# 1. Purity & Session Store immutability
py -3.12 -m pytest tests/python/test_conversation_purity.py -v

# 2. Activity Replay Determinism
py -3.12 -m pytest tests/python/test_durable_activity.py -v

# 3. Governance Process Timeouts & Snapshots
py -3.12 -m pytest tests/python/test_governance.py -v
```

