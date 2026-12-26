---
name: writeback
description: Guidelines on how agents can write back execution logs and feedback.
---
# Writeback Protocol

When updating task completion status:
1. Ensure all task transitions and worker outcomes are committed to the immutable append-only `.jsonl` timeline log.
2. Verify Fast-path LanceDB projections with `aja doctor` and rebuild vector embeddings via `aja reindex-embeddings` when changing embedding models.
3. Save local JSON results and patch diffs in the session execution folder (`<DATA_DIR>/executions/<session_id>/`).
