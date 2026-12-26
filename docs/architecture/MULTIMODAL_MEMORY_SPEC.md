# AJA Hybrid Multimodal Memory Specification

**Status:** APPROVED (Validated by Triad Architecture Council)  
**Implementation:** `libs/aja-core/aja/memory/vector.py` (`MultimodalVectorMemory`)  
**Storage Substrates:** Configured Obsidian Vault (`AJA_VAULT_PATH`, or `OBSIDIAN_VAULT_PATH` / `[paths].vault_path` in `~/.aja/config.toml`) + LanceDB (`vault_multimodal_memory`)

---

## 1. Overview & Architectural Motivation

A personal AI agent memory system cannot rely purely on text embeddings or purely on raw image-pixel vectors. 
- **The Text Dilemma:** Code symbols, exact note IDs, error traces, and long transcripts need exact-match keyword retention (BM25) and dense semantics (1024D). Pure conversational or vision models miss exact strings.
- **The Multimodal Dilemma:** Users save architecture diagrams, whiteboard photos, receipts, and screenshots. Pure image models (like raw CLIP) cannot read dense code or system diagrams accurately, while text models cannot parse pixels.

AJA solves this by unifying **BGE-M3** and **EmbeddingGemma 2** into a **Dual-Vector Schema** managed by **Pattern A+ Retrieval with Reciprocal Rank Fusion (RRF)**.

---

## 2. Core Pillars

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                   AJA HYBRID MULTIMODAL MEMORY ARCHITECTURE                 │
├─────────────────────────────────────────────────────────────────────────────┤
│  MODALITY INGESTION                                                         │
│   • Text, Code, Journals ──> BGE-M3 (1024D Dense + BM25 Sparse)             │
│   • Photos, UI, Audio    ──> EmbeddingGemma 2 (768D MRL)                    │
│   • Media Attachments    ──> <VAULT_PATH>/Attachments/                        │
│                                                                             │
│  SEMANTIC VLM BRIDGE                                                        │
│   • Image / Screenshot ──> Configured VLM / Vision Model Pipeline           │
│     ├── Raw OCR Extraction                                                  │
│     ├── Dense Structural Scene/Diagram Description                          │
│     └── Auto-generated Companion Note (Knowledge/Assets/)                   │
│                                                                             │
│  LANCEDB DUAL-VECTOR STORAGE (`vault_multimodal_memory`)                     │
│   ├── bge_vector   : float32[1024]                                          │
│   ├── gemma_vector : float32[768]                                           │
│   ├── content      : String                                                 │
│   ├── content_type : "note" | "code" | "screenshot" | "photo" | "audio"     │
│   └── file_path    : Relative Vault Path                                    │
│                                                                             │
│  PATTERN A+ RETRIEVAL (Modality-Aware with RRF Fallback)                    │
│   ├── Fast Path: Text -> bge_vector (~20ms) | Media -> gemma_vector (~30ms) │
│   └── Fallback Guard: If hits < 3 or ambiguous, trigger RRF (k=60)          │
│       RRF(d) = ∑ 1 / (60 + rank_L(d)) across both vector spaces             │
└─────────────────────────────────────────────────────────────────────────────┘
```

---

## 3. The Retrieval Patterns & Trade-Off Matrix

| Pattern | Mechanism | Strengths | Trade-Offs | Status |
| :--- | :--- | :--- | :--- | :--- |
| **Pattern A (Routing)** | Queries route exclusively to `bge_vector` or `gemma_vector` based on input modality. | Zero redundant inference; fastest on desktop CPU (~20ms). | Misses cross-modal connections if user query is ambiguous. | Primary Path |
| **Pattern B (RRF Fusion)** | Queries run against both columns simultaneously; results fused via LanceDB RRF ($k=60$). | Maximum theoretical recall; zero score-normalization bias. | "Double embedding tax": 2 inference passes per query (~100ms on CPU). | Fallback Safety Net |
| **Pattern C (Two-Speed Cascade)** | Gemma 128D MRL slice acts as coarse candidate filter $\to$ BGE-M3 reranks top 50. | Extreme scale (100k+ assets); 6x reduction in vector scan I/O. | Pipeline complexity; false negatives at Stage 1 for small vaults. | Reserved for 100k+ items |

### Pattern A+ (Adopted Standard)
AJA defaults to **Pattern A (Fast Path)**. When the search yields $\ge 3$ confident candidates, it returns immediately with single-model latency. If results are sparse or confidence is low, it automatically cascades to **Pattern B (RRF)** as a fallback.

---

## 4. Obsidian Scribe Integration

1. **Asset Storage:** Media files reside permanently in `<VAULT_PATH>/Attachments/`.
2. **Companion Markdown Note:** When an image is indexed, AJA writes or links a companion note containing:
   ```markdown
   ---
   id: asset-2026-10-25-diagram
   tags: [architecture, lancedb, diagram]
   content_type: screenshot
   source: Attachments/2026-10-25-diagram.png
   ---
   # Architecture Diagram: LanceDB Dual-Vector Engine
   ![[Attachments/2026-10-25-diagram.png]]

   %% scribe:begin {"source": "agent-vlm", "confidence": "high"} %%
   ### Visual Breakdown
   - Shows dual vector columns: bge_vector (1024D) and gemma_vector (768D).
   - Reciprocal Rank Fusion component with k=60.
   - Text flow connecting Obsidian Markdown notes to LanceDB tables.
   %% scribe:end %%
   ```
3. **Obsidian Smart Connections Client:**
   - AJA serves `/v1/embeddings` (OpenAI-compatible) over local HTTP.
   - Smart Connections points to AJA's endpoint, allowing Obsidian and AJA to share the exact same in-memory BGE-M3 weights without running duplicate models in Electron.
