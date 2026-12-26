# GitHub Copilot Adapter Lifecycle & Pre-Committed Exit Strategy Policy

**Document ID:** GOV-AJA-004  
**Status:** Approved & Codified  
**Applies To:** `packages/aja-copilot`  
**Governing Standard:** Triad Multi-Model Architecture Consensus (GLM-5.3 & Qwen-2.5)  
**Effective Date:** 2026-10-21  

---

## 1. Executive Summary & Purpose

The `packages/aja-copilot` plugin provides an optional gateway adapter enabling developers to route requests through GitHub Copilot. Because Copilot utilizes undocumented and non-public upstream endpoints (`copilot_internal/v2/token`, `/v1/responses`), it carries inherent volatility risks.

This document codifies the **Pre-Committed Exit Strategy**: objective, non-negotiable trigger criteria that automatically mandate the deprecation, freeze, and eventual deletion of the `aja-copilot` package from the repository.

---

## 2. Core Architectural Invariant: Target Zero Core Coupling (Transition Debt Tracked)

The target provider SPI architecture keeps vendor-specific logic isolated inside `packages/aja-copilot/`, and CI tracks core isolation via `tests/python/unit/gateway/test_gateway_agnosticism.py`.

**Current Reality (tracked transition debt, 2026-12):**
1. **Partial Core Coupling Remains:** `libs/aja-core/aja/` still contains 133 lines referencing `copilot` across 23 files — primarily:
   - `libs/aja-core/aja/llm.py` (30 lines)
   - `libs/aja-core/aja/orchestration/gateway.py` (28 lines)
   - `libs/aja-core/aja/interface/tui_widgets/model_catalog.py` (25 lines)
   - `libs/aja-core/aja/orchestration/providers/copilot_adapter.py` (6 lines)
   - `libs/aja-core/aja/orchestration/adapters.py` (6 lines)
   - `libs/aja-core/aja/copilot_auth.py` (5 lines)
   - `libs/aja-core/aja/models/model_spec.py` (4 lines)
   - `libs/aja-core/aja/config.py` (default active model `copilot:gpt-4.1`), plus small references in `cli/`, `calendar/auth.py`, `interface/`, `orchestration/swarm.py`, `utils/`, and `api/bridge.py`.
   - `pyproject.toml` lines 62 (`copilot = ["aja-copilot"]`), 63 (included in `all`), and 94 (`copilot = "aja.llm:CopilotModelProvider"`).
2. **Removal Requirement:** Excising `packages/aja-copilot/` cleanly requires first draining the remaining core references listed above so that removing the package and its `pyproject.toml` entry point leaves core AJA 100% operational with zero dangling references.
3. **AST Agnosticism Check:** `tests/python/unit/gateway/test_gateway_agnosticism.py::test_core_ast_zero_copilot_leakage` enforces zero Copilot leakage in the pure core modules (`openai_compat.py` and `context_window.py`). Extending this guard across the remaining 23 files is pending draining the transition debt above.

---

## 3. Quantitative Sunset & Deprecation Triggers

The Triad Architecture Panel has ratified three independent, objective triggers. If **ANY** of the following conditions are met, the deprecation process is immediately initiated:

### Trigger A: Upstream Volatility (Patch Churn Threshold)
* **Condition:** If GitHub modifies undocumented internal endpoints, authentication flows, or schema contracts such that:
  - More than **2 emergency patches** are required within any rolling **6-month period**; OR
  - Any single breaking change requires more than **48 engineering hours** to remediate or reverse-engineer.
* **Rationale:** Reverse-engineering upstream APIs creates compounding tech debt that detracts from core agentic engineering.

### Trigger B: Usage & Adoption Threshold
* **Condition:** If active weekly usage drops below **5%** of total routed LLM Gateway invocations across consecutive monthly measurement windows.
* **Rationale:** Maintaining volatile adapters for marginal user cohorts imposes disproportionate CI maintenance overhead.

### Trigger C: Upstream Legal, Terms of Service, or Technical Lockout
* **Condition:** If GitHub or Microsoft introduces hard technological blocking (e.g., hardware-bound device attestations) or formally updates developer terms to prohibit non-editor API interactions.
* **Rationale:** Compliance and legal integrity take precedence over provider optionality.

---

## 4. Phased Deprecation & Sunset Workflow

Upon meeting any sunset trigger:

```
[ Trigger Tripped ] ──> Phase 1: Deprecation Warning (30 Days)
                              │
                              ▼
                        Phase 2: Maintenance Freeze (Read-Only)
                              │
                              ▼
                        Phase 3: Clean Extraction & Archival
```

1. **Phase 1 — Deprecation Notice (Day 0 – 30):**
   - Package version bumped with `FutureWarning` emitted on adapter initialization.
   - CLI outputs a migration recommendation guiding users to standard OpenAI-compatible endpoints or Anthropic direct keys.
2. **Phase 2 — Maintenance Freeze (Day 31 – 60):**
   - Package is placed into read-only status.
   - No new model maps or feature additions accepted; security/redaction fixes only.
3. **Phase 3 — Clean Extraction & Archival (Day 60+):**
   - Directory `packages/aja-copilot` is excised from the monorepo.
   - Entry point removed from workspace.
   - Core CI runs untouched and remains 100% green.

---

## 5. Security Invariants for Maintained State

While `aja-copilot` remains active, the following security controls are non-negotiable:

| Control | Implementation | Audit Test |
| :--- | :--- | :--- |
| **Token Redaction** | `TokenRedactionFilter` & `SecretStr` scrubbing all token prefixes (`gho_`, `ghp_`, `ghu_`, `ghs_`, `ghr_`, `github_pat_`, `tid=`, JWTs) | `packages/aja-copilot/tests/test_copilot_redaction.py` |
| **Circuit Breaker** | 3-strike 401/403 lockout with 300s backoff and canary recovery | `packages/aja-copilot/tests/test_copilot_circuit_breaker.py` |
| **Token Storage** | Local OS Keyring preferred; NTFS ACL-restricted `.env` fallback (chmod 0600 on POSIX) | `tests/python/unit/gateway/test_copilot_token_storage.py` (plus `packages/aja-copilot/tests/test_copilot_token_manager.py`) |
| **TOS Gating** | Explicit consent prompt requiring `AJA_COPILOT_TOS_ACKNOWLEDGED=1` or `~/.aja/copilot.json` | `packages/aja-copilot/tests/test_copilot_tos_gate.py` |
| **Automated Probe** | Weekly CI run of `tools/copilot_healthcheck.py` to detect silent schema drift | CI Scheduled Job |
