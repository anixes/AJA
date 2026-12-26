# Obsidian & Vault Memory Guide

AJA treats your Obsidian Markdown vault as a durable, human-readable **Second Brain** backed by dual-timeline SQLite FTS5 indexing and LanceDB vector search.

---

## 1. Setup

Configure the vault path using any of the following (in priority order):

1. **Environment variable:** `AJA_VAULT_PATH` (checked before legacy `OBSIDIAN_VAULT_PATH`)
2. **User paths config (`~/.aja/config.toml`):**
   ```toml
   [paths]
   vault_path = "/path/to/your/ObsidianVault"
   ```
   *(Override the TOML file location with `AJA_CONFIG_FILE`.)*
3. **Fallback:** `AJAPaths.get_vault_path()` defaults to `~/Documents/ObsidianVault`, while `ObsidianVaultStore` (`libs/aja-core/aja/memory/obsidian_store.py`) falls back to `<DATA_DIR>/vault` when neither env var is set.

Both `ObsidianVaultStore` and `ObsidianCapability` (`libs/aja-core/aja/capabilities/obsidian.py`) check `AJA_VAULT_PATH` before `OBSIDIAN_VAULT_PATH`.

---

## 2. Indexing & Embeddings

### Index Obsidian Notes
```bash
# Incremental index of configured vault
aja index-vault

# Force full re-index
aja index-vault --force

# Target an explicit vault directory (note: '=' is required)
aja index-vault --vault=/path/to/ObsidianVault
```
Short flag `-f` is also accepted for `--force`.

### Rebuild Vector Embeddings
When switching `swarm_settings.embedding_model` in `aja.json` (e.g. `all-MiniLM-L6-v2`, `bge-small-en-v1.5`, or `bge-m3`):
```bash
aja reindex-embeddings
```
`aja reindex-embeddings` re-embeds the three secretary/vector memory tables:
- `mission_semantic`
- `aja_episodes`
- `aja_territory_knowledge`

*(It does **not** re-index `vault_multimodal_memory`; use `aja index-vault --force` for vault notes.)*

---

## 3. Vault Tools

AJA exposes 5 native Vault tools to the agent (`libs/aja-core/aja/orchestration/tools/native.py`):

| Tool | Purpose |
|------|---------|
| `search_vault` | Search vault notes and indexed memories |
| `read_memory_note` | Read a specific Markdown memory note |
| `record_memory` | Write a structured note under the configured vault subcategories (`episodes`, `facts`, `skills`, `missions`, `reflections`) |
| `patch_note_section` | Update a targeted section inside an existing note without clobbering the rest |
| `vault_health` | Check vault layout, index freshness, and consistency |

---

## 4. Storage Architecture

- **Human-readable source:** Markdown files with YAML frontmatter inside your vault (optionally scoped by `AJA_VAULT_NAMESPACE`).
- **Bi-temporal knowledge graph:** SQLite FTS5 database at `<DATA_DIR>/temporal_graph.db` (`libs/aja-core/aja/cognitive/temporal_graph.py`; falls back to `~/.aja/state/temporal_graph.db` only if `DATA_DIR` is unavailable) for fast lexical/temporal lookup.
- **Vector memory:** LanceDB table `vault_multimodal_memory` (`libs/aja-core/aja/memory/vault_indexer.py`, `libs/aja-core/aja/memory/vector.py`) storing chunk embeddings.
- **Optional embeddings backend:** Set `AJA_EMBEDDING_BACKEND=onnx` (slim VPS CPU profile via `fastembed`), `llama_cpp`, `sentence_transformers`, `auto`, or `mock`.

For the underlying design spec, see [`docs/architecture/MULTIMODAL_MEMORY_SPEC.md`](../architecture/MULTIMODAL_MEMORY_SPEC.md) and [`docs/operator/CONFIGURATION.md`](CONFIGURATION.md).
