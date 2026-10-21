# Triad Architectural Consultation: Phase 2 Encapsulation & Concurrency Design Decisions

**Date:** 2026-10-19  
**Panel:** Triad Multi-Model Architecture Review (Antigravity Lead + Constellation GLM-5.3 + Constellation Qwen-2.5)  
**Topic:** Architectural Decision Points for Phase 2: Packaging (`packages/aja-copilot`), Entry Points, Two-Tier TokenManager Lock, and Backward-Compatibility Shims.

---

## Decision Point 1: Entry Point Loading & Fallback Semantics
In `libs/aja-core/aja/orchestration/providers/__init__.py`:
- Proposal:
  ```python
  def get_adapter_class(provider: str) -> Optional[Type[ProviderAdapter]]:
      if provider in _REGISTRY:
          return _REGISTRY[provider]
      for ep in importlib.metadata.entry_points(group="aja.providers"):
          if ep.name == provider:
              cls = ep.load()
              _REGISTRY[provider] = cls
              return cls
      return None
  ```
- If a user runs `aja --model copilot:gpt-4o` and `aja-copilot` is not installed:
  `LLMGateway` raises `ProviderUnavailableError("Provider 'copilot' requires the 'aja-copilot' package. Run 'pip install aja-copilot' to enable it.")`.
- **Question:** Is dynamic entry-point discovery via `importlib.metadata` with in-memory registry caching optimal, and does `ProviderUnavailableError` provide the right fail-fast UX?

---

## Decision Point 2: Two-Tier TokenManager Concurrency Design
- **Tier 1 (Lock-free Fast Path):**
  Check in-memory cached token. If valid with `expires_at - now > 300s` (5 minutes), return immediately without acquiring any lock.
- **Tier 2 (Process-local Mutex):**
  If expired or near expiry, acquire `asyncio.Lock()` to serialize concurrent coroutines in the same event loop (single-flight refresh).
- **Tier 3 (Multi-process Coordination on Windows / POSIX):**
  For inter-process coordination, how should file locking be handled cross-platform?
  - Option A: Use `portalocker` / `filelock` (if installed) or fallback to an atomic `.lock` timestamp directory/file.
  - Option B: Use `os.replace` on a temporary file when writing the updated token cache, with non-blocking read-through.
- **Question:** What is the most reliable cross-platform (specifically Windows 11 NTFS + POSIX) file-locking / token-cache update mechanism that avoids deadlocks or file-locking permission errors?

---

## Decision Point 3: In-Tree Backward Compatibility Shims
Existing scripts and tests import `aja.copilot_auth` or `aja.orchestration.providers.copilot_adapter`.
- Proposal:
  Move the actual implementation to `packages/aja-copilot/src/aja_copilot/`.
  Retain `libs/aja-core/aja/copilot_auth.py` and `libs/aja-core/aja/orchestration/providers/copilot_adapter.py` as thin shims:
  ```python
  import warnings
  warnings.warn("aja.copilot_auth is moved to aja_copilot.auth; this shim will be removed in v3.0", DeprecationWarning, stacklevel=2)
  from aja_copilot.auth import *
  ```
- **Question:** Does retaining these thin shims in `libs/aja-core` violate Option 2 isolation, or is it the mandatory requirement for zero-downtime backward compatibility during the v2.x release cycle?

---
