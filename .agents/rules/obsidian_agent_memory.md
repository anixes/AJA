# Universal Obsidian Knowledge Base & Memory Protocol

You have access to the user's active Obsidian Knowledge Vault.
The vault location is dynamically resolved via `OBSIDIAN_VAULT_PATH`, workspace `.env`, or auto-discovered from Obsidian's application config (`obsidian.json`).
This vault acts as the long-term associative memory and universal personal knowledge base for the human user and all AI agents (Antigravity, AJA, Triad, etc.).

## 1. READ PERMISSIONS & SESSION INITIALIZATION
- **Binding User Preferences**: At the start of tasks, check `<vault>/Knowledge/Preferences/User_Coding_and_Communication_Style.md` to adhere to user communication preferences (concise, direct, ADHD-scannable) and technical standards.
- **Architecture Context**: Consult `<vault>/Knowledge/Decisions/` for established ADRs.
- **Projects & Knowledge**: You may read any notes across the vault (e.g. `Projects/`, `DSA Patterns/`, `Knowledge/`, `AJA/`). Treat `status: verified` notes as canonical truth, and `status: draft` notes as staged hypotheses.
- **Privacy Boundary**: Never read or expose sensitive personal logs from `Daily Logs/` unless specifically requested by the user.

## 2. WRITE BOUNDARIES & STAGING INBOX
- **Never Vandalize Human Notes**: NEVER directly modify or overwrite human notes (`00 Index.md`, `Projects/`, `Daily Logs/`, `DSA Patterns/`) unless the user explicitly gives a direct instruction to edit that specific file in the current turn.
- **Proposals & Discoveries**: When generating long-term knowledge, insights, or architecture proposals, stage them in:
  `<vault>/Inbox/antigravity/<YYYY-MM-DD>_<descriptive_title>.md`
  (Or run the bundled skill CLI: `python "$env:USERPROFILE\.gemini\config\skills\obsidian-vault-memory\scripts\vault_helper.py" stage-proposal ...`)
- **Standard YAML Frontmatter**: Every note written by you must include:
  ```yaml
  ---
  id: "kb-antigravity-<timestamp>-<hash>"
  title: "Human Readable Title"
  author: "antigravity"
  created: "YYYY-MM-DD"
  updated: "YYYY-MM-DD"
  type: "concept" | "fact" | "decision" | "learning" | "preference" | "episode"
  status: "draft"
  confidence: 0.90
  tags:
    - "#agent/antigravity"
    - "#kb/draft"
  related:
    - "[[Knowledge/Knowledge_MOC]]"
  ---
  ```
- **Promotion to Canonical Knowledge**: Notes remain in `Inbox/` until reviewed and moved to `Knowledge/` with `status: verified`.
