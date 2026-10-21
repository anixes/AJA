# Triad Architectural Consultation: Phase 3 Resilience & Exit Strategy Decisions

**Date:** 2026-10-21  
**Panel:** Triad Multi-Model Architecture Review (Antigravity Lead + Constellation GLM-5.3 + Constellation Qwen-2.5)  
**Topic:** Architectural Decision Points for Phase 3: Circuit Breaker Design, Token Redaction Guardrails, Healthcheck Probe, and Deprecation Governance.

---

## Decision Point 1: Circuit Breaker State Machine & Recovery Policy
In `packages/aja-copilot/src/aja_copilot/adapter.py`:
- Proposal:
  - Track consecutive auth failures (HTTP 401 and 403 status codes).
  - State transitions: `CLOSED` (normal) -> `OPEN` (tripped after 3 consecutive auth failures) -> `HALF-OPEN` (after 300s lockout, single canary request allowed to probe endpoint health).
  - While `OPEN`, any call to `chat()` fails immediately without making outbound network requests, raising `CircuitBreakerOpenError`.
  - On successful canary response, state resets to `CLOSED` and failure counter clears.
- **Question:** Is a 3-strike threshold with a 300-second half-open canary recovery the optimal resilience pattern to protect user accounts from token rate-limits or temporary lockouts?

---

## Decision Point 2: Universal Secret Redaction Filter
In `packages/aja-copilot/src/aja_copilot/auth.py` and `adapter.py`:
- Proposal:
  - Enforce regex redaction on all GitHub token formats:
    - OAuth Access Tokens: `gho_[A-Za-z0-9_]{36,255}`
    - User-to-Server Tokens: `ghu_[A-Za-z0-9_]{36,255}`
    - Personal Access Tokens: `ghp_[A-Za-z0-9_]{36,255}`
    - Fine-Grained Tokens: `github_pat_[A-Za-z0-9_]{82}`
    - Copilot session tokens: `tid=[A-Za-z0-9_]+` or JWT authorization header payloads.
  - Apply custom logging filter `TokenRedactionFilter` across all module loggers.
- **Question:** Does regex masking at the logger level combined with sanitization in exception handlers provide complete defense-in-depth against secret leakage in telemetry/bug reports?

---

## Decision Point 3: Pre-Committed Deprecation Trigger Governance
In `docs/governance/copilot_lifecycle_policy.md`:
- Proposal:
  - Establish explicit, objective criteria under which `aja-copilot` is deprecated and deleted from the monorepo:
    1. Endpoint schema drift requiring emergency patching >2 times in any 6-month period.
    2. Active community usage drops below 5% of all gateway sessions.
    3. Official vendor deprecation of internal extension endpoint.
  - Because `aja-core` has zero hard dependencies or string references to Copilot, deletion of `packages/aja-copilot` is guaranteed to leave `aja-core` 100% operational with zero code edits.
- **Question:** Are these sunset criteria sufficiently objective and actionable for automated CI/governance evaluation?
