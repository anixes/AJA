# IPC and Batons

A fundamental architectural principle of AJA Runtime is the use of **Batons** to transfer execution state. This completely decouples the orchestration memory from the execution environment.

## 1. What is a Baton?
A Baton (`MissionBatonPayload`) is a strictly defined, serializable snapshot of the current agent's state. It includes:
- The objective/goal.
- The multi-turn conversation history.
- The `trace_id` for observability lineage.

## 2. Apache Arrow (`pyarrow`) Integration
Moving large context windows between worker processes via plain JSON files incurs repeated parsing and memory duplication.

To solve this, AJA uses **Apache Arrow IPC** directly via `pyarrow` (`aja/runtime/handover.py` and `aja/runtime/baton_state.py`):
- `BatonManager.capture()` serializes mission state into Columnar Baton Schema v2 (or legacy v1 via `AJA_BATON_SCHEMA=1`) and writes an `.arrow` file on disk.
- It also caches the Arrow buffer in RAM (`_IN_MEMORY_BATONS`).
- Worker batons use single-column `payload` Arrow IPC files written and read strictly through `pyarrow` (`write_baton_ipc` / `read_baton_ipc`), with backward-compatible reading of legacy 6-column batons and `large_string` variants.
- When reading on POSIX, `BatonManager.pickup()` can use `pyarrow.memory_map()`; on Windows (and in worker subprocesses), `mmap=False` uses `pa.OSFile` so OS file handles are released immediately.

`packages/aja-native` no longer ships Arrow or baton IPC — it is strictly the offline `cl100k_base` tokenizer (`count_tokens` / `count_tokens_batch`).

## 3. State Ownership
Once a baton is captured, it represents an immutable snapshot of time. If a worker modifies its local state, it must `capture()` a *new* baton to hand back to the orchestrator.

## 4. The Remote Baton Protocol
For distributed workers, batons are downgraded to base64-encoded Arrow buffers and transmitted via HTTP POST. The receiving host writes the `.arrow` file and immediately caches it in its own `_IN_MEMORY_BATONS` dictionary.

### Security Guarantees

* **Code validation**: Every baton code touching the filesystem is validated against `^[A-Z0-9]{6}$` in `pickup`, `transmit_baton`, and `receive_baton` — path-traversal codes are rejected outright.
* **HMAC authentication**: When `AJA_BATON_SECRET` is set on both hosts, `transmit_baton` signs the raw request body with HMAC-SHA256 and sends it as the `X-AJA-Signature` header. Receivers verify the signature (constant-time comparison) and reject missing or forged signatures.
* **Transport security**: `transmit_baton` refuses plain HTTP to non-local endpoints — only `https://` (or localhost/loopback) is allowed.
* **Payload caps**: Received payloads are capped at 10 MB with strict base64 validation before anything touches disk.
* **Unpredictable codes**: Baton codes are generated via the `secrets` module, not the predictable Mersenne-Twister PRNG.
