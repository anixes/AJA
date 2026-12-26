# Deprecation and Compatibility Policy

As AJA transitions from an experimental AI project into a maintained runtime platform, we enforce strict policies regarding API drift and legacy containment.

## 1. Runtime API Stability
The `LanceRuntimeTaskStore`, `CronScheduler`, and `RuntimeEventSink` are considered stable Public APIs.
- Breaking changes to these interfaces require a deprecation warning cycle.
- Database schema changes (e.g., in Pydantic models in `config_schema.py`) must include a migration strategy so existing tasks are not orphaned.

## 2. Legacy Containment Philosophy
Because AJA evolved from a chatbot-style assistant, there are legacy LLM "persona" prompts and tight coupling artifacts scattered in the repository.
- We do not hard-delete legacy endpoints immediately if they are actively used by older clients.
- Instead, we **box them** into the `aja/gateway/` adapters layer or explicitly mark them with `@deprecated`.
- New runtime features must never rely on legacy presentation surfaces.

## 3. Worker Baton Compatibility
`BatonManager` uses **Columnar Baton Schema v2** by default (`aja/runtime/handover.py`), with legacy v1 output selectable via `AJA_BATON_SCHEMA=1` and backward-compatible readers for legacy single-column / 6-column IPC payloads (`write_baton_ipc` / `read_baton_ipc`). See [`docs/architecture/IPC_AND_BATONS.md`](../architecture/IPC_AND_BATONS.md).

## 4. Documentation Archiving
When architectural components or plans are superseded, keep them tracked in git with a clear `Superseded / Historical` status banner in place (note: `docs/archive/` is gitignored in `.gitignore`, so moving tracked files there would remove them from version control).
