import base64
import binascii
import contextlib
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import string
import threading
import time
import asyncio
from pathlib import Path
from typing import Any, Dict, Optional

from aja.config import DATA_DIR, PROJECT_ROOT
from aja.runtime.baton_state import (
    BatonCorruptionError,
    ColumnarBatonState,
    _state_from_dict,
    atomic_write_json,
    build_baton_dict,
    build_baton_v1_dict,
    read_baton,
    state_from_buffer,
)
from aja.runtime.baton_types import MissionBatonPayload, WorkerBatonPayload

_IN_MEMORY_BATONS: Dict[str, tuple[float, bytes]] = {}
_BATON_LOCK = threading.Lock()
_MAX_IN_MEMORY_BATONS = 128
_IN_MEMORY_BATON_TTL_SECONDS = 3600


logger = logging.getLogger(__name__)

_BATON_CODE_PATTERN = re.compile(r"^[A-Z0-9]{6}$")
_MAX_RECEIVED_BATON_BYTES = 10 * 1024 * 1024


def _baton_secret() -> bytes:
    """Shared HMAC secret used to authenticate baton transfers between hosts."""
    return os.getenv("AJA_BATON_SECRET", "").encode("utf-8")


def _sign_payload(body: bytes) -> str:
    return hmac.new(_baton_secret(), body, hashlib.sha256).hexdigest()


def _is_local_endpoint(endpoint_url: str) -> bool:
    lowered = endpoint_url.lower()
    return any(
        marker in lowered
        for marker in ("//localhost", "//127.0.0.1", "//[::1]")
    )


def _validate_code(code: str) -> str:
    """Validates a baton code to prevent path traversal via interpolated filenames."""
    if not isinstance(code, str) or not _BATON_CODE_PATTERN.match(code):
        raise ValueError(f"Invalid baton code: {code!r}")
    return code


def _cache_baton(code: str, buffer: bytes) -> None:
    now = time.time()
    payload_bytes = bytes(buffer) if not isinstance(buffer, bytes) else buffer
    with _BATON_LOCK:
        stale_codes = [
            cached_code
            for cached_code, (cached_at, _cached_buffer) in _IN_MEMORY_BATONS.items()
            if now - cached_at > _IN_MEMORY_BATON_TTL_SECONDS
        ]
        for cached_code in stale_codes:
            _IN_MEMORY_BATONS.pop(cached_code, None)

        _IN_MEMORY_BATONS[code] = (now, payload_bytes)

        while len(_IN_MEMORY_BATONS) > _MAX_IN_MEMORY_BATONS:
            oldest_code = min(_IN_MEMORY_BATONS, key=lambda item: _IN_MEMORY_BATONS[item][0])
            _IN_MEMORY_BATONS.pop(oldest_code, None)


def _get_cached_baton(code: str) -> Optional[bytes]:
    now = time.time()
    with _BATON_LOCK:
        cached = _IN_MEMORY_BATONS.get(code)
        if cached is None:
            return None
        cached_at, buffer = cached
        if now - cached_at > _IN_MEMORY_BATON_TTL_SECONDS:
            _IN_MEMORY_BATONS.pop(code, None)
            return None
        return buffer


def write_baton_ipc(path: Path, baton_data: Dict[str, Any]) -> None:
    """
    Atomically write a worker baton as a unified JSON file.

    Function name is retained for caller compatibility.
    """
    try:
        payload = WorkerBatonPayload(dict(baton_data)).data
        atomic_write_json(path, payload)
    except Exception as e:
        logger.exception("Failed to write worker baton JSON state to %s", path)
        raise RuntimeError(f"Failed to write worker baton IPC state: {path}") from e


def read_baton_ipc(path: Path, mmap: bool = False) -> Dict[str, Any]:
    """
    Read a worker baton from a unified JSON file.

    Supports v2 baton envelopes (flattening metadata keys to top level for
    worker compatibility), legacy single-key ``{"payload": "<json>"}``
    wrappers, and plain worker baton JSON dicts. ``mmap`` is retained for
    signature compatibility and treated as a no-op.
    """
    _ = mmap
    try:
        raw_text = Path(path).read_text(encoding="utf-8")
        data = json.loads(raw_text)
        if not isinstance(data, dict):
            raise ValueError("Worker baton JSON payload must be an object")

        if data.get("schema_version") == 2 and not isinstance(data.get("schema_version"), bool):
            c_state = ColumnarBatonState(data)
            merged = dict(c_state.to_state())
            merged.update(c_state.metadata)
            merged.update(c_state.envelope)
            return merged

        if list(data.keys()) == ["payload"] and isinstance(data["payload"], str):
            return WorkerBatonPayload.from_json(data["payload"]).data

        return data
    except Exception as e:
        logger.exception("Failed to read worker baton JSON state from %s", path)
        raise RuntimeError(f"Failed to read worker baton IPC state: {path}") from e


class HandoverManager:
    """Base class for handovers."""

    def __init__(self):
        self.state_dir = DATA_DIR / "handovers"
        self.state_dir.mkdir(parents=True, exist_ok=True)


class BatonManager(HandoverManager):
    """
    Specialized manager for mission 'Baton' handoffs using unified atomic JSON files.

    Each baton lives at ``baton_<code>.json`` (no companion file) so directory
    globs never double-count entries.
    """

    def __init__(self):
        super().__init__()
        self.baton_dir = DATA_DIR / "batons"
        self.baton_dir.mkdir(parents=True, exist_ok=True)

    def _generate_code(self, length: int = 6) -> str:
        return "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(length))

    from aja.runtime.execution.activity import durable_activity

    @durable_activity("baton.capture")
    def capture(self, objective: str, orchestrator_state: Dict[str, Any], trace_id: Optional[str] = None) -> str:
        """
        Atomically serializes mission state into a unified ``baton_<code>.json`` file.

        Writes v2 JSON by default; set ``AJA_BATON_SCHEMA=1`` to write the v1
        legacy JSON shape.
        """
        run_id = orchestrator_state.get("run_id")
        if run_id:
            from aja.runtime.replay_guards import derive_baton_code
            stage = len(orchestrator_state.get("history", []))
            code = derive_baton_code(run_id, stage)
        else:
            code = self._generate_code()
        baton_path = self.baton_dir / f"baton_{code}.json"

        envelope = {"code": code, "timestamp": time.time(), "ttl": 3600}

        from aja.observability.telemetry import get_trace_id
        metadata = dict(orchestrator_state.get("metadata", {}))
        metadata["trace_id"] = trace_id or get_trace_id()
        state = {
            **orchestrator_state,
            "objective": objective,
            "metadata": metadata,
        }

        schema_mode = (os.getenv("AJA_BATON_SCHEMA", "2") or "2").strip()
        try:
            if schema_mode == "1":
                payload = MissionBatonPayload.from_state(objective, state)
                doc = build_baton_v1_dict(payload.to_state(), extra=envelope)
            else:
                doc = build_baton_dict(state, extra=envelope)
            atomic_write_json(baton_path, doc)
            buffer = json.dumps(doc, ensure_ascii=False).encode("utf-8")
        except Exception as e:
            logger.exception("Failed to write baton JSON state to %s", baton_path)
            raise RuntimeError(f"Failed to write baton JSON state: {baton_path}") from e

        try:
            _cache_baton(code, buffer)
        except Exception as cache_err:
            logger.warning("Failed in-memory baton caching: %s", cache_err)

        return code

    @durable_activity("baton.pickup")
    def pickup(self, code: str, mutate_global_trace: bool = True, mmap: bool = False) -> Optional[Any]:
        """
        Picks up a baton and restores its state from RAM cache or ``baton_<code>.json``.

        v2 batons return a ColumnarBatonState (dict-index compatible);
        v1 batons return a LegacyJSONState. ``mmap`` is retained for API
        compatibility and ignored.
        """
        _ = mmap
        _validate_code(code)

        buffer = _get_cached_baton(code)
        state_obj = None

        if buffer is not None:
            try:
                state_obj = state_from_buffer(buffer)
            except Exception as in_mem_err:
                logger.warning("Failed in-memory baton read for code %s: %s", code, in_mem_err)

        if state_obj is None:
            baton_path = self.baton_dir / f"baton_{code}.json"
            if not baton_path.exists():
                return None

            try:
                raw_bytes = baton_path.read_bytes()
            except OSError as e:
                raise BatonCorruptionError(f"Corrupt or truncated baton file {baton_path}: {e}") from e

            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                raise BatonCorruptionError(f"Corrupt or truncated baton file {baton_path}: {e}") from e

            if not isinstance(parsed, dict):
                raise BatonCorruptionError(f"Baton file {baton_path} must contain a JSON object")

            # Guard legacy pointer files carrying arrow_ref against directory escape.
            has_inline_state = any(
                key in parsed for key in ("objective", "history", "schema_version")
            )
            if "arrow_ref" in parsed:
                raw_arrow_ref = parsed["arrow_ref"]
                if not isinstance(raw_arrow_ref, str):
                    logger.error(
                        "Rejected baton %s: invalid non-string arrow_ref %r",
                        code,
                        raw_arrow_ref,
                    )
                    return None
                ref_str = raw_arrow_ref.strip()
                arrow_path: Optional[Path] = None
                if ref_str:
                    candidate = Path(ref_str)
                    if not candidate.is_absolute():
                        candidate = self.baton_dir / candidate
                    arrow_path = candidate.resolve()
                    try:
                        arrow_path.relative_to(self.baton_dir.resolve())
                    except ValueError:
                        logger.error(
                            "Rejected baton %s: arrow_ref %s escapes baton directory",
                            code,
                            arrow_path,
                        )
                        return None
                if not has_inline_state:
                    logger.warning(
                        "Legacy pointer baton %s references removed Arrow format (%s)",
                        code,
                        arrow_path,
                    )
                    return None

            state_obj = state_from_buffer(raw_bytes)

        if state_obj is not None:
            trace_id = state_obj.metadata.get("trace_id")
            if trace_id and mutate_global_trace:
                from aja.observability.telemetry import set_trace_id
                set_trace_id(trace_id)

        return state_obj

    @contextlib.contextmanager
    def pickup_scope(self, code: str):
        """Picks up a baton and yields the loaded state locally scoped within its trace context."""
        state = self.pickup(code, mutate_global_trace=False)
        trace_id = state.get("metadata", {}).get("trace_id") if state else None
        from aja.observability.telemetry import TraceContextManager
        with TraceContextManager(trace_id):
            yield state

    def transmit_baton(self, code: str, endpoint_url: str) -> bool:
        """
        Transmits a captured unified JSON baton to a remote worker endpoint
        using HTTP POST signed with ``AJA_BATON_SECRET`` when configured.
        """
        _validate_code(code)
        baton_path = self.baton_dir / f"baton_{code}.json"

        if not endpoint_url.lower().startswith("https://") and not _is_local_endpoint(endpoint_url):
            logger.error(
                "Refusing to transmit baton %s over insecure transport to non-local endpoint: %s",
                code, endpoint_url,
            )
            return False

        if not baton_path.exists():
            logger.error("Cannot transmit baton: file for code %s does not exist.", code)
            return False

        try:
            raw_bytes = baton_path.read_bytes()
            doc = json.loads(raw_bytes.decode("utf-8"))
            meta = {
                "code": doc.get("code", code) if isinstance(doc, dict) else code,
                "timestamp": doc.get("timestamp", time.time()) if isinstance(doc, dict) else time.time(),
                "ttl": doc.get("ttl", 3600) if isinstance(doc, dict) else 3600,
            }

            payload = {
                "code": code,
                "meta": meta,
                "baton_data_b64": base64.b64encode(raw_bytes).decode("utf-8"),
            }

            import urllib.request

            req_data = json.dumps(payload).encode("utf-8")
            headers = {"Content-Type": "application/json"}
            if _baton_secret():
                headers["X-AJA-Signature"] = _sign_payload(req_data)
            req = urllib.request.Request(
                endpoint_url,
                data=req_data,
                headers=headers,
                method="POST",
            )

            with urllib.request.urlopen(req, timeout=10.0) as response:
                if response.status in (200, 201):
                    logger.info("Baton %s successfully transmitted to remote worker: %s", code, endpoint_url)
                    return True
                logger.warning("Failed to transmit baton to %s. Status code: %s", endpoint_url, response.status)
                return False
        except Exception as e:
            logger.error("Error transmitting baton %s to %s: %s", code, endpoint_url, e)
            return False

    async def transmit_baton_async(self, code: str, endpoint_url: str) -> bool:
        """Async-safe wrapper for remote baton transmission."""
        return await asyncio.to_thread(self.transmit_baton, code, endpoint_url)

    def receive_baton(
        self,
        payload_dict: Dict[str, Any],
        signature: Optional[str] = None,
        raw_body: Optional[bytes] = None,
        *,
        allow_unsigned: bool = False,
    ) -> str:
        """
        Receives a remote baton payload, validates and persists it atomically.
        Returns the saved baton code.

        Accepts ``baton_data_b64`` (current wire key) and ``arrow_data_b64``
        (legacy alias). When ``AJA_BATON_SECRET`` is configured, a valid
        HMAC-SHA256 signature over the exact raw request body is required.
        """
        expected_secret = _baton_secret()
        if expected_secret:
            body = raw_body if raw_body is not None else json.dumps(payload_dict).encode("utf-8")
            if not signature or not hmac.compare_digest(signature, _sign_payload(body)):
                logger.error("Rejected baton: missing or invalid HMAC signature")
                raise ValueError("Invalid baton signature")
        elif not allow_unsigned:
            logger.error("Rejected baton: AJA_BATON_SECRET is not configured")
            raise ValueError("AJA_BATON_SECRET is not configured")

        if not isinstance(payload_dict, dict):
            raise ValueError("Invalid baton payload: expected object")
        for required_key in ("code", "meta"):
            if required_key not in payload_dict:
                raise ValueError(f"Invalid baton payload: missing '{required_key}'")

        if "baton_data_b64" in payload_dict:
            data_key = "baton_data_b64"
        elif "arrow_data_b64" in payload_dict:
            data_key = "arrow_data_b64"
        else:
            raise ValueError("Invalid baton payload: missing 'baton_data_b64'")

        code = _validate_code(payload_dict["code"])
        meta = payload_dict["meta"]
        data_b64 = payload_dict[data_key]
        if not isinstance(meta, dict):
            raise ValueError("Invalid baton payload: 'meta' must be an object")
        if not isinstance(data_b64, str):
            raise ValueError(f"Invalid baton payload: '{data_key}' must be a string")

        if len(data_b64) > ((_MAX_RECEIVED_BATON_BYTES + 2) // 3) * 4:
            raise ValueError("Rejected baton: payload exceeds maximum allowed size")
        try:
            decoded_bytes = base64.b64decode(data_b64.encode("utf-8"), validate=True)
        except (binascii.Error, ValueError, TypeError) as e:
            raise ValueError("Invalid baton payload: invalid base64 baton data") from e
        if len(decoded_bytes) > _MAX_RECEIVED_BATON_BYTES:
            raise ValueError("Rejected baton: decoded payload exceeds maximum allowed size")

        sanitized_meta = {k: v for k, v in meta.items() if k != "arrow_ref"}

        if decoded_bytes:
            try:
                decoded_doc = json.loads(decoded_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                raise ValueError("Invalid baton payload: baton data must be valid UTF-8 JSON object") from e
            if not isinstance(decoded_doc, dict):
                raise ValueError("Invalid baton payload: baton data must be a JSON object")
            decoded_doc.pop("arrow_ref", None)
            if any(k in decoded_doc for k in ("schema_version", "history", "metadata")):
                try:
                    _state_from_dict(decoded_doc)
                except BatonCorruptionError as e:
                    raise ValueError(f"Invalid baton payload: {e}") from e
            doc: Dict[str, Any] = {
                **sanitized_meta,
                **decoded_doc,
                "code": code,
            }
            if doc.get("timestamp") is None or isinstance(doc.get("timestamp"), bool) or not isinstance(doc.get("timestamp"), (int, float)) or not math.isfinite(doc["timestamp"]):
                meta_ts = sanitized_meta.get("timestamp")
                doc["timestamp"] = (
                    meta_ts
                    if isinstance(meta_ts, (int, float)) and not isinstance(meta_ts, bool) and math.isfinite(meta_ts)
                    else time.time()
                )
            if doc.get("ttl") is None or isinstance(doc.get("ttl"), bool) or not isinstance(doc.get("ttl"), (int, float)) or math.isnan(doc["ttl"]):
                meta_ttl = sanitized_meta.get("ttl")
                doc["ttl"] = (
                    meta_ttl
                    if isinstance(meta_ttl, (int, float)) and not isinstance(meta_ttl, bool) and not math.isnan(meta_ttl)
                    else 3600
                )
            should_cache = True
        else:
            doc = {
                **sanitized_meta,
                "code": code,
            }
            doc.setdefault("timestamp", time.time())
            doc.setdefault("ttl", 3600)
            should_cache = False

        baton_path = self.baton_dir / f"baton_{code}.json"
        atomic_write_json(baton_path, doc)

        if should_cache:
            try:
                _cache_baton(code, json.dumps(doc, ensure_ascii=False).encode("utf-8"))
            except Exception as e:
                logger.warning("Failed to cache received baton in memory: %s", e)

        logger.info("Baton %s received and persisted locally in %s", code, self.baton_dir)
        return code

    def cleanup_expired(self):
        """Removes expired batons, orphaned legacy ``*.arrow`` files past TTL, and cached entries."""
        now = time.time()
        default_ttl = 3600.0
        baton_dir_resolved = self.baton_dir.resolve()
        referenced_arrows = set()
        expired_items = []

        for baton_path in list(self.baton_dir.glob("*.json")):
            try:
                with baton_path.open("r", encoding="utf-8") as f:
                    data = json.load(f)
            except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
                logger.warning("Skipping unreadable/malformed baton metadata %s: %s", baton_path, exc)
                continue

            if not isinstance(data, dict):
                logger.warning("Skipping malformed baton metadata %s: expected JSON object", baton_path)
                continue

            timestamp = data.get("timestamp")
            ttl = data.get("ttl", default_ttl)
            if (
                not isinstance(timestamp, (int, float))
                or isinstance(timestamp, bool)
                or not isinstance(ttl, (int, float))
                or isinstance(ttl, bool)
                or not math.isfinite(timestamp)
                or math.isnan(ttl)
            ):
                logger.warning("Skipping baton metadata %s: invalid timestamp/ttl", baton_path)
                continue

            arrow_ref_path: Optional[Path] = None
            raw_arrow_ref = data.get("arrow_ref")
            if raw_arrow_ref is not None:
                ref_str = str(raw_arrow_ref).strip() if isinstance(raw_arrow_ref, str) else ""
                if not ref_str or ref_str == ".":
                    logger.warning("Ignoring empty/invalid arrow_ref %r in baton %s", raw_arrow_ref, baton_path)
                else:
                    try:
                        candidate = Path(ref_str)
                        if not candidate.is_absolute():
                            candidate = self.baton_dir / candidate
                        resolved = candidate.resolve()
                        resolved.relative_to(baton_dir_resolved)
                        if resolved == baton_dir_resolved or resolved.is_dir():
                            logger.warning(
                                "Ignoring directory arrow_ref %r in baton %s",
                                raw_arrow_ref,
                                baton_path,
                            )
                        else:
                            arrow_ref_path = resolved
                    except (ValueError, OSError):
                        logger.warning(
                            "Rejected arrow_ref %r in baton %s: escapes baton directory",
                            raw_arrow_ref,
                            baton_path,
                        )

            companion_arrow = baton_path.with_suffix(".arrow")
            if now - float(timestamp) > float(ttl):
                stem_code = baton_path.stem.removeprefix("baton_")
                raw_code = data.get("code")
                codes = [stem_code]
                if isinstance(raw_code, str) and raw_code and raw_code != stem_code:
                    codes.append(raw_code)
                expired_items.append((baton_path, arrow_ref_path, companion_arrow, codes))
            else:
                if arrow_ref_path is not None:
                    referenced_arrows.add(arrow_ref_path)
                with contextlib.suppress(OSError):
                    referenced_arrows.add(companion_arrow.resolve())

        for baton_path, arrow_ref_path, companion_arrow, codes in expired_items:
            try:
                baton_path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Failed to delete expired baton %s: %s", baton_path, exc)

            if arrow_ref_path is not None and arrow_ref_path not in referenced_arrows:
                try:
                    arrow_ref_path.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning("Failed to delete expired legacy baton arrow %s: %s", arrow_ref_path, exc)

            try:
                companion_resolved = companion_arrow.resolve()
                companion_resolved.relative_to(baton_dir_resolved)
                if (
                    companion_resolved != arrow_ref_path
                    and companion_resolved != baton_dir_resolved
                    and not companion_resolved.is_dir()
                    and companion_resolved not in referenced_arrows
                ):
                    companion_resolved.unlink(missing_ok=True)
            except (ValueError, OSError) as exc:
                logger.warning("Failed to delete legacy companion arrow %s: %s", companion_arrow, exc)

            with _BATON_LOCK:
                for code in codes:
                    _IN_MEMORY_BATONS.pop(code, None)

        # Sweep orphaned legacy *.arrow files past TTL with no pointer .json
        for arrow_file in list(self.baton_dir.glob("*.arrow")):
            try:
                resolved_arrow = arrow_file.resolve()
                resolved_arrow.relative_to(baton_dir_resolved)
                if (
                    resolved_arrow == baton_dir_resolved
                    or not arrow_file.is_file()
                    or resolved_arrow in referenced_arrows
                    or arrow_file.with_suffix(".json").exists()
                ):
                    continue
                if now - arrow_file.stat().st_mtime > default_ttl:
                    arrow_file.unlink(missing_ok=True)
            except (ValueError, OSError) as exc:
                logger.warning("Failed to sweep orphan arrow file %s: %s", arrow_file, exc)

        with _BATON_LOCK:
            stale_codes = [
                cached_code
                for cached_code, (cached_at, _cached_buffer) in _IN_MEMORY_BATONS.items()
                if now - cached_at > _IN_MEMORY_BATON_TTL_SECONDS
            ]
            for cached_code in stale_codes:
                _IN_MEMORY_BATONS.pop(cached_code, None)

    def clear_memory_cache(self, code: Optional[str] = None):
        """Clear the process-local baton cache owned by this runtime (or for a specific code)."""
        with _BATON_LOCK:
            if code:
                _IN_MEMORY_BATONS.pop(code, None)
            else:
                _IN_MEMORY_BATONS.clear()

    def capture_task(
        self,
        baton_path: Path,
        task_data: Dict[str, Any],
        run_id: Optional[str] = None,
        trace_id: Optional[str] = None,
    ) -> str:
        """
        Capture task execution state into a single unified atomic JSON v2 file
        at ``baton_path`` and populate the process-local RAM cache.
        """
        from aja.observability.telemetry import get_trace_id
        from aja.runtime.replay_guards import derive_baton_code

        task_id = str(task_data.get("id") or task_data.get("task_id") or "1")
        task_run_id = str(task_data.get("run_id") or run_id or f"task-{task_id}")
        stage = int(task_data.get("stage_idx", 0)) if str(task_data.get("stage_idx", "0")).isdigit() else 0
        code = derive_baton_code(task_run_id, stage)

        metadata = dict(task_data.get("metadata", {}))
        for k, v in task_data.items():
            if k not in ("objective", "run_id", "history", "metadata") and k not in metadata:
                metadata[k] = v

        metadata["trace_id"] = trace_id or metadata.get("trace_id") or get_trace_id()
        metadata["run_id"] = task_run_id

        state = {
            "objective": task_data.get("objective") or task_data.get("task") or "",
            "run_id": task_run_id,
            "history": list(task_data.get("history", [])),
            "metadata": metadata,
        }

        envelope = {
            "code": code,
            "timestamp": time.time(),
            "ttl": 3600,
        }
        doc = build_baton_dict(state, extra=envelope)
        atomic_write_json(baton_path, doc)
        _cache_baton(code, json.dumps(doc, ensure_ascii=False).encode("utf-8"))
        return code

    def update_task(
        self,
        baton_path: Path,
        updates: Dict[str, Any],
    ) -> Any:
        """
        Update an existing unified JSON v2 task baton atomically and refresh the RAM cache.
        """
        state_obj = read_baton(baton_path, mmap=False)
        updated_state = state_obj.with_updates(updates)
        envelope = updated_state.envelope if hasattr(updated_state, "envelope") else {}
        doc = build_baton_dict(updated_state.to_state(), extra=envelope)
        atomic_write_json(baton_path, doc)

        code = doc.get("code")
        if isinstance(code, str) and code:
            _cache_baton(code, json.dumps(doc, ensure_ascii=False).encode("utf-8"))
        return updated_state
