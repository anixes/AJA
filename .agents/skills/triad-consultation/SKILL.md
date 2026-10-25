---
name: triad-consultation
description: Consult the Triad Core Architecture Council (GLM-5.3-Flash 320B MoE and Qwen3.8-Flash ~180B MoE) via Constellation Gateway for architecture decisions, complex debugging, code reviews, and design validation.
---

# 🏛️ Triad Architecture Council Consultation Skill

This skill enables Antigravity and workspace agents to consult the **Triad**—AJA's autonomous architecture deliberation council powered by **GLM-5.3-Flash** (320B MoE) and **Qwen3.8-Flash** (~180B MoE) via the Constellation Gateway (`https://gateway.constellationgate.ai/v1`).

---

## 1. When to Use This Skill

Activate and run this skill whenever:
- The user requests: `"consult with triad"`, `"check with triad"`, `"get triad's opinion"`, or asks for a council review.
- Planning a significant architectural refactor (e.g. state management, memory substrate, tool profiles).
- Diagnosing complex failure cascades, sandbox violations, or subtle runtime errors.
- Performing adversarial code reviews before major merges or commits.

---

## 2. Council Models & Roles

| Council Member | Underlying Model | Architecture | Role & Specialty |
|---|---|---|---|
| **GLM** | `constellation/glm-5-3-flash-free` | **320B MoE** (18B active, 1M context) | Deep Reasoner, Architecture Auditor, Edge-Case & Failure Mode Detective |
| **Qwen** | `constellation/qwen3-8-flash-free` | **~180B MoE** (~7B active, 1M context) | Fast Synthesizer, Code Integrity, Pragmatic Implementation & Terminal Ergonomics |

---

## 3. How to Run Triad Consultations

Use the pre-configured CLI script that auto-discovers credentials from `~/.triad/config.env`, `CONSTELLATION_API_KEY`, or workspace `.env`:

```powershell
# Direct prompt:
python "$env:USERPROFILE\.gemini\config\skills\triad-consultation\scripts\consult_triad.py" --prompt "Should we refactor X to use Y? Evaluate pros and cons." --title "Refactoring Proposal"

# From file:
python "$env:USERPROFILE\.gemini\config\skills\triad-consultation\scripts\consult_triad.py" --file "path/to/proposal.md" --title "ADR-002 Review"

# Target specific model:
python "$env:USERPROFILE\.gemini\config\skills\triad-consultation\scripts\consult_triad.py" --model glm --prompt "Audit this security gate logic."
```
