"""
aja/embeddings/service.py
============================
Phase 13 - Embedding Service (hardened).

Provides a unified `EmbeddingService` for converting text to vectors.

Backend selection (resolution order — first match wins):
1. ``AJA_MOCK_EMBEDDINGS=1``            -> deterministic hashing mock.
2. ``AJA_EMBEDDING_BACKEND`` env var    -> "sentence_transformers" | "onnx" | "mock".
3. ``SwarmSettings.embedding_backend``  -> same values (default "auto").
4. "auto": ONNX via fastembed when available, else sentence-transformers.

Failure semantics: when a REAL backend is selected and fails to load, this
service raises :class:`OnnxBackendUnavailable` instead of silently degrading
to mock embeddings — silent degradation would poison persistent LanceDB
vector spaces with hash-mock vectors. The mock backend is available ONLY via
explicit selection (``AJA_MOCK_EMBEDDINGS=1`` or ``AJA_EMBEDDING_BACKEND=mock``),
which is how the test suite consumes it.

ONNX backend note: we deliberately use fastembed with the model name
"sentence-transformers/all-MiniLM-L6-v2" (NOT "BAAI/bge-small-en-v1.5").
The bge model is also 384-dim but produces DIFFERENT vectors than MiniLM;
switching to it would require a full LanceDB reindex. Using MiniLM weights
through ONNX yields byte-compatible 384-dim vectors, so no reindex is needed
(the vector-dim check at aja/memory/vector.py:78 passes unchanged).
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import random
import re
import threading
import time
import warnings
from collections import OrderedDict
from typing import List, Optional

logger = logging.getLogger(__name__)

# Model identifiers -----------------------------------------------------------
# Registry of supported embedding models.
# Supports 384-dim (MiniLM, bge-small) and 1024-dim (bge-m3).
# Switching models changes the vector space: run 'aja reindex-embeddings' afterwards.
from aja.paths import AJAPaths

_models_dir = AJAPaths.get_models_dir()
_bge_m3_local = _models_dir / "bge-m3"
_embeddinggemma_local = _models_dir / "embeddinggemma-2"

EMBEDDING_MODELS: dict = {
    "all-MiniLM-L6-v2": {
        "st": "all-MiniLM-L6-v2",
        "fastembed": "sentence-transformers/all-MiniLM-L6-v2",
        "dim": 384,
    },
    "bge-small-en-v1.5": {
        "st": "BAAI/bge-small-en-v1.5",
        "fastembed": "BAAI/bge-small-en-v1.5",
        "dim": 384,
    },
    "bge-m3": {
        "st": str(_bge_m3_local) if _bge_m3_local.exists() else "BAAI/bge-m3",
        "fastembed": "BAAI/bge-m3",
        "dim": 1024,
    },
    "embeddinggemma-2": {
        "st": str(_embeddinggemma_local) if _embeddinggemma_local.exists() else "google/embeddinggemma-2",
        "fastembed": "google/embeddinggemma-2",
        "dim": 768,
    },
}
DEFAULT_EMBEDDING_MODEL = "all-MiniLM-L6-v2"

def get_model_dimension(model_key: Optional[str] = None) -> int:
    """Returns the vector dimension for the given or active embedding model."""
    key = model_key or get_active_model()
    spec = EMBEDDING_MODELS.get(key, {})
    return spec.get("dim", 384)

# Back-compat constants (default model identifiers).
MINILM_MODEL_NAME = DEFAULT_EMBEDDING_MODEL
FASTEMBED_MINILM = EMBEDDING_MODELS[DEFAULT_EMBEDDING_MODEL]["fastembed"]

import json
import urllib.error
import urllib.request

VALID_BACKENDS = ("auto", "sentence_transformers", "onnx", "llama_cpp", "mock")

_CACHE_CAPACITY = 4096


class OnnxBackendUnavailable(RuntimeError):
    """Raised when the selected embedding backend cannot be loaded."""


# Singleton instances to avoid reloading models
_SENTENCE_MODEL = None
_ONNX_MODEL = None
_LOADED_BACKENDS: dict[str, str] = {}  # backend -> loaded model_key
_MODEL_LOADED = False  # kept in sync with bool(_LOADED_BACKENDS) for compat

# Cached SwarmSettings.embedding_backend value (None = not yet read).
_CONFIG_BACKEND: Optional[str] = None
# Cached SwarmSettings.embedding_model value (None = not yet read).
_CONFIG_MODEL: Optional[str] = None

# Process-wide service singleton + text-keyed vector cache.
_SERVICE: Optional["EmbeddingService"] = None
_CACHE_LOCK = threading.Lock()
_MODEL_LOAD_LOCK = threading.RLock()
_VECTOR_CACHE: "OrderedDict[str, List[float]]" = OrderedDict()

# Short-TTL cache for llama.cpp availability probes to avoid repeated refused-TCP stalls.
_LLAMA_PROBE_LOCK = threading.Lock()
_LLAMA_PROBE_CACHE: dict[str, tuple[float, bool]] = {}
_LLAMA_PROBE_NEG_TTL = 30.0
_LLAMA_PROBE_POS_TTL = 10.0


def _read_config_backend() -> str:
    """Reads embedding_backend from SwarmSettings, tolerating any load failure."""
    global _CONFIG_BACKEND
    if _CONFIG_BACKEND is not None:
        return _CONFIG_BACKEND
    try:
        from aja.config import load_and_validate_config

        cfg = load_and_validate_config()
        value = getattr(cfg.swarm_settings, "embedding_backend", "auto") or "auto"
    except Exception:  # best-effort: config may be absent/corrupt in test sandboxes
        value = "auto"
    _CONFIG_BACKEND = str(value).strip().lower()
    return _CONFIG_BACKEND


def _read_config_model() -> str:
    """Reads embedding_model from SwarmSettings, tolerating any load failure."""
    global _CONFIG_MODEL
    if _CONFIG_MODEL is not None:
        return _CONFIG_MODEL
    try:
        from aja.config import load_and_validate_config

        cfg = load_and_validate_config()
        value = (
            getattr(cfg.swarm_settings, "embedding_model", DEFAULT_EMBEDDING_MODEL)
            or DEFAULT_EMBEDDING_MODEL
        )
    except Exception:  # best-effort: config may be absent/corrupt in test sandboxes
        value = DEFAULT_EMBEDDING_MODEL
    model = str(value).strip()
    if model not in EMBEDDING_MODELS:
        logger.warning(
            "Unknown embedding model '%s'. Valid: %s. Falling back to '%s'.",
            model,
            ", ".join(EMBEDDING_MODELS),
            DEFAULT_EMBEDDING_MODEL,
        )
        model = DEFAULT_EMBEDDING_MODEL
    _CONFIG_MODEL = model
    return _CONFIG_MODEL


def get_active_model() -> str:
    """Returns the canonical model key (e.g. 'all-MiniLM-L6-v2')."""
    if os.environ.get("AJA_MOCK_EMBEDDINGS") == "1":
        return DEFAULT_EMBEDDING_MODEL
    override = os.environ.get("AJA_EMBEDDING_MODEL")
    if override:
        model = override.strip()
        if model in EMBEDDING_MODELS:
            return model
        logger.warning(
            "Unknown AJA_EMBEDDING_MODEL '%s'. Valid: %s. Using config/default.",
            override,
            ", ".join(EMBEDDING_MODELS),
        )
    return _read_config_model()


def _fastembed_available() -> bool:
    try:
        from fastembed import TextEmbedding  # noqa: F401

        return True
    except Exception:
        return False


def _resolve_llama_cpp_embed_url() -> str:
    """Resolve the llama.cpp embeddings endpoint, deriving from LLAMA_CPP_URL if unset."""
    explicit = (os.getenv("LLAMA_CPP_EMBED_URL") or "").strip()
    if explicit:
        return explicit
    base = (os.getenv("LLAMA_CPP_URL") or "http://localhost:8080/v1").strip().rstrip("/")
    if base.lower().endswith("/v1"):
        return f"{base}/embeddings"
    return f"{base}/v1/embeddings"


def _llama_cpp_available() -> bool:
    url = _resolve_llama_cpp_embed_url()
    now = time.monotonic()
    with _LLAMA_PROBE_LOCK:
        entry = _LLAMA_PROBE_CACHE.get(url)
        if entry is not None:
            expires_at, available = entry
            if now < expires_at:
                return available
    available = False
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps({"input": "ping"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "AJA-Embeddings/1.0"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=0.5) as resp:
            available = resp.status == 200
    except Exception:
        available = False
    ttl = _LLAMA_PROBE_POS_TTL if available else _LLAMA_PROBE_NEG_TTL
    with _LLAMA_PROBE_LOCK:
        _LLAMA_PROBE_CACHE[url] = (time.monotonic() + ttl, available)
    return available


def get_active_backend() -> str:
    """
    Resolves the active embedding backend.

    Returns one of "mock", "onnx", "llama_cpp", or "sentence_transformers".
    Resolution order: AJA_MOCK_EMBEDDINGS=1 > AJA_EMBEDDING_BACKEND env >
    SwarmSettings.embedding_backend field > auto detection.
    """
    if os.environ.get("AJA_MOCK_EMBEDDINGS") == "1":
        return "mock"

    raw = os.environ.get("AJA_EMBEDDING_BACKEND") or _read_config_backend()
    backend = (raw or "auto").strip().lower()
    if backend not in VALID_BACKENDS:
        logger.warning(
            "Unknown embedding backend '%s'. Valid: %s. Falling back to 'auto'.",
            raw,
            ", ".join(VALID_BACKENDS),
        )
        backend = "auto"

    if backend != "auto":
        return backend

    # auto: prefer llama_cpp if running, then fastembed ONNX, then sentence_transformers
    if _llama_cpp_available():
        return "llama_cpp"
    return "onnx" if _fastembed_available() else "sentence_transformers"


def is_offline() -> bool:
    """Checks if running in offline mode or if outbound connectivity is unavailable."""
    if (
        os.environ.get("HF_HUB_OFFLINE") == "1"
        or os.environ.get("TRANSFORMERS_OFFLINE") == "1"
        or os.environ.get("AJA_OFFLINE") == "1"
    ):
        return True
    try:
        import socket
        sock = socket.create_connection(("huggingface.co", 443), timeout=0.8)
        sock.close()
        return False
    except Exception:
        return True


def _check_hf_cache(repo_id: str, cache_dir: Optional[str] = None) -> bool:
    """Inspects HuggingFace Hub local cache using try_to_load_from_cache."""
    if os.path.isdir(repo_id):
        return True
    try:
        from huggingface_hub import try_to_load_from_cache
        from huggingface_hub.constants import _CACHED_NO_EXIST
    except ImportError:
        return False

    repos_to_check = [repo_id]
    if "/" not in repo_id:
        repos_to_check.append(f"sentence-transformers/{repo_id}")

    key_files = (
        "model.safetensors",
        "pytorch_model.bin",
        "model.onnx",
        "onnx/model.onnx",
        "config.json",
        "modules.json",
    )
    for r in repos_to_check:
        for fname in key_files:
            try:
                res = try_to_load_from_cache(r, fname, cache_dir=cache_dir)
                if res is not None and res is not _CACHED_NO_EXIST and os.path.exists(res):
                    return True
            except Exception:
                continue
    return False


def _check_fastembed_cache(model_name: str, cache_dir: Optional[str] = None) -> bool:
    """Inspects FastEmbed cache directories on disk without initiating downloads."""
    import tempfile
    from pathlib import Path

    candidates: List[Path] = []
    if cache_dir:
        candidates.append(Path(cache_dir))
    env_cache = os.environ.get("FASTEMBED_CACHE_PATH")
    if env_cache:
        candidates.append(Path(env_cache))

    candidates.append(AJAPaths.get_models_dir() / "fastembed_cache")
    candidates.append(Path.home() / ".cache" / "fastembed")
    candidates.append(Path(tempfile.gettempdir()) / "fastembed_cache")
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / "fastembed")

    base_name = model_name.split("/")[-1]
    normalized_names = [
        model_name,
        model_name.replace("/", "--"),
        model_name.replace("/", "_"),
        model_name.replace("/", "-"),
        f"models--{model_name.replace('/', '--')}",
        f"models--qdrant--{base_name}-onnx",
        f"qdrant--{base_name}-onnx",
        f"fast-{base_name}",
    ]

    for base in candidates:
        if not base.exists() or not base.is_dir():
            continue
        for name in normalized_names:
            model_dir = base / name
            if model_dir.exists() and model_dir.is_dir():
                if list(model_dir.glob("*.onnx")) or list(model_dir.glob("**/*.onnx")):
                    return True
                if (model_dir / "config.json").exists() or (model_dir / "tokenizer.json").exists():
                    return True
    return False


def is_model_cached(
    model_key: Optional[str] = None,
    backend: Optional[str] = None,
    cache_dir: Optional[str] = None,
) -> bool:
    """
    Pre-flight probe to check if model weights are present locally without phoning home.
    Returns True if model is cached or mock backend is selected, False if missing.
    """
    if os.environ.get("AJA_MOCK_EMBEDDINGS") == "1":
        return True

    be = (backend or get_active_backend()).strip().lower()
    if be == "mock":
        return True

    key = model_key or get_active_model()
    spec = EMBEDDING_MODELS.get(key, {})
    st_identifier = spec.get("st", key)
    fastembed_identifier = spec.get("fastembed", key)

    if be == "onnx":
        if _check_fastembed_cache(fastembed_identifier, cache_dir=cache_dir):
            return True
        return bool(_check_hf_cache(fastembed_identifier, cache_dir=cache_dir))
    elif be == "sentence_transformers":
        import sys
        if "sentence_transformers" in sys.modules:
            st_mod = sys.modules["sentence_transformers"]
            st_cls = getattr(st_mod, "SentenceTransformer", None)
            if st_cls is not None and not getattr(st_cls, "__module__", "").startswith("sentence_transformers"):
                return True
        if os.path.isdir(str(st_identifier)):
            return True
        return _check_hf_cache(st_identifier, cache_dir=cache_dir)
    elif be == "llama_cpp":
        return _llama_cpp_available()
    else:  # 'auto' or fallback
        if os.path.isdir(str(st_identifier)):
            return True
        if _check_fastembed_cache(fastembed_identifier, cache_dir=cache_dir):
            return True
        return bool(_check_hf_cache(st_identifier, cache_dir=cache_dir))


def get_embedding_service(model_name: Optional[str] = None) -> "EmbeddingService":
    """Returns the process-wide EmbeddingService singleton or model-specific instance.

    A shared singleton matters because the vector cache is keyed on text
    alone; per-call instances would fragment it.
    """
    global _SERVICE
    if model_name:
        return EmbeddingService(model_name=model_name)
    if _SERVICE is None:
        _SERVICE = EmbeddingService()
    return _SERVICE


def _cache_get(text: str, model_key: str = "", dim: int = 0) -> Optional[List[float]]:
    cache_key = (model_key, dim, text) if (model_key or dim) else text
    with _CACHE_LOCK:
        vec = _VECTOR_CACHE.get(cache_key)
        if vec is not None:
            _VECTOR_CACHE.move_to_end(cache_key)
        return vec


def _cache_put(text: str, vec: List[float], model_key: str = "", dim: int = 0) -> None:
    cache_key = (model_key, dim, text) if (model_key or dim) else text
    with _CACHE_LOCK:
        _VECTOR_CACHE[cache_key] = vec
        _VECTOR_CACHE.move_to_end(cache_key)
        while len(_VECTOR_CACHE) > _CACHE_CAPACITY:
            _VECTOR_CACHE.popitem(last=False)


def _reset_for_tests() -> None:
    """Drops cached singletons/config so env changes take effect (test helper)."""
    global _SENTENCE_MODEL, _ONNX_MODEL, _LOADED_BACKENDS, _MODEL_LOADED, _CONFIG_BACKEND, _CONFIG_MODEL, _SERVICE
    _SENTENCE_MODEL = None
    _ONNX_MODEL = None
    _LOADED_BACKENDS.clear()
    _MODEL_LOADED = False
    _CONFIG_BACKEND = None
    _CONFIG_MODEL = None
    _SERVICE = None
    with _CACHE_LOCK:
        _VECTOR_CACHE.clear()
    with _LLAMA_PROBE_LOCK:
        _LLAMA_PROBE_CACHE.clear()


def _raise_onnx_unavailable() -> None:
    raise OnnxBackendUnavailable(
        "Embedding backend 'onnx' selected but the fastembed package is not "
        "installed. Setup step: pip install 'aja[vps]' (or 'pip install fastembed'). "
        "fastembed runs all-MiniLM-L6-v2 ONNX weights, producing identical "
        "384-dim vectors to sentence-transformers (no LanceDB reindex needed)."
    )


class EmbeddingService:
    """Unified text-embedding gateway with a shared process-wide vector cache.

    Prefer :func:`get_embedding_service()` over constructing instances
    directly — the cache is global, but a shared service keeps intent clear.
    """

    def __init__(self, dim: Optional[int] = None, model_name: Optional[str] = None):
        """
        Initializes the service.
        `dim` is used primarily for mock fallback or explicit dimension overrides.
        `model_name` allows targeting a specific registered model (e.g. 'bge-m3').
        """
        self._configured_dim = dim
        self._model_name = model_name
        self._local_model = None
        self._local_backend: Optional[str] = None

    @property
    def dim(self) -> int:
        if self._configured_dim is not None:
            return self._configured_dim
        return get_model_dimension(self._model_name)

    @dim.setter
    def dim(self, value: int):
        self._configured_dim = value

    def get_dimension(self) -> int:
        """Returns the vector dimension for the active embedding model."""
        return self.dim

    def get_model_name(self) -> str:
        """Returns the identifier of the active embedding model."""
        backend = get_active_backend()
        if backend == "mock":
            return "mock-bag-of-words"
        self._load_model(backend=backend)
        model_key = self._model_name if self._model_name else get_active_model()
        spec = EMBEDDING_MODELS.get(
            model_key, {"st": model_key, "fastembed": model_key, "dim": 384}
        )
        if backend == "onnx" and (
            self._local_backend == "onnx"
            if self._model_name
            else _ONNX_MODEL is not None
        ):
            return f"fastembed/{spec['fastembed']}"
        if backend == "sentence_transformers" and (
            self._local_backend == "sentence_transformers"
            if self._model_name
            else _SENTENCE_MODEL is not None
        ):
            return f"sentence-transformers/{spec['st']}"
        return "mock-bag-of-words"

    def embed_text(self, text: str) -> List[float]:
        """Alias for compatibility with planning modules."""
        return self.embed(text)

    def embed_query(self, text: str) -> List[float]:
        """Alias for query embedding compatibility (e.g. ObsidianStore / LangChain conventions)."""
        return self.embed(text)

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        """Batch embed document texts (alias for embed_many())."""
        return self.embed_many(texts)

    def is_cached(self) -> bool:
        """Returns True if the active or configured model is cached locally."""
        model_key = self._model_name if self._model_name else get_active_model()
        return is_model_cached(model_key)

    def _cache_model_key(self, backend: Optional[str] = None) -> str:
        resolved = (backend or get_active_backend()).strip().lower()
        base = self._model_name if self._model_name else get_active_model()
        return f"{resolved}:{base}"

    def embed(self, text: str) -> List[float]:
        """Convert text into a dense vector (cached, thread-safe)."""
        if not text or not text.strip():
            return [0.0] * self.dim
        backend = get_active_backend()
        mkey = self._cache_model_key(backend)
        cached = _cache_get(text, model_key=mkey, dim=self.dim)
        if cached is not None:
            return cached
        vec = self._compute_embed(text)
        _cache_put(text, vec, model_key=mkey, dim=self.dim)
        return vec

    def embed_many(self, texts: List[str]) -> List[List[float]]:
        """Embed a batch of texts with one backend call for cache misses.

        Empty/whitespace entries map to zero vectors without touching the
        backend. Results are stored in the shared cache.
        """
        backend = get_active_backend()
        mkey = self._cache_model_key(backend)
        results: List[Optional[List[float]]] = [None] * len(texts)
        missing: List[int] = []
        for i, text in enumerate(texts):
            if not text or not text.strip():
                results[i] = [0.0] * self.dim
                continue
            cached = _cache_get(text, model_key=mkey, dim=self.dim)
            if cached is not None:
                results[i] = cached
            else:
                missing.append(i)

        if missing:
            self._load_model(backend=backend)
            batch_texts = [texts[i] for i in missing]
            onnx_model = (
                self._local_model
                if self._model_name and self._local_backend == "onnx"
                else (_ONNX_MODEL if not self._model_name else None)
            )
            active_st = (
                self._local_model
                if self._model_name and self._local_backend == "sentence_transformers"
                else (_SENTENCE_MODEL if not self._model_name else None)
            )
            if backend == "mock":
                computed = [self._mock_embed(t) for t in batch_texts]
            elif backend == "onnx" and onnx_model is not None:
                import numpy as np

                vectors = list(onnx_model.embed(batch_texts))
                computed = [
                    v.tolist() if isinstance(v, np.ndarray) else list(v)
                    for v in vectors
                ]
            elif backend == "sentence_transformers" and active_st is not None:
                import numpy as np

                vectors = active_st.encode(batch_texts)
                computed = [
                    v.tolist() if isinstance(v, np.ndarray) else list(v)
                    for v in vectors
                ]
            elif backend == "llama_cpp":
                computed = []
                for t in batch_texts:
                    vec = self._compute_embed_llama_cpp(t)
                    if vec is None:
                        raise OnnxBackendUnavailable(
                            "llama_cpp embedding backend returned no vector."
                        )
                    computed.append(vec)
            elif onnx_model is not None:
                import numpy as np

                vectors = list(onnx_model.embed(batch_texts))
                computed = [
                    v.tolist() if isinstance(v, np.ndarray) else list(v)
                    for v in vectors
                ]
            elif active_st is not None:
                import numpy as np

                vectors = active_st.encode(batch_texts)
                computed = [
                    v.tolist() if isinstance(v, np.ndarray) else list(v)
                    for v in vectors
                ]
            else:
                computed = [self._mock_embed(t) for t in batch_texts]
            for i, vec in zip(missing, computed, strict=True):
                _cache_put(texts[i], vec, model_key=mkey, dim=self.dim)
                results[i] = vec

        return [vec for vec in results if vec is not None]

    def _is_backend_loaded(self, resolved_backend: str, model_key: str) -> bool:
        if resolved_backend == "mock":
            return True
        if self._model_name:
            return self._local_model is not None and self._local_backend == resolved_backend
        if resolved_backend == "onnx":
            return _LOADED_BACKENDS.get("onnx") == model_key and _ONNX_MODEL is not None
        if resolved_backend == "sentence_transformers":
            return (
                _LOADED_BACKENDS.get("sentence_transformers") == model_key
                and _SENTENCE_MODEL is not None
            )
        return _LOADED_BACKENDS.get(resolved_backend) == model_key

    def _load_model(self, backend: Optional[str] = None) -> None:
        global _SENTENCE_MODEL, _ONNX_MODEL, _MODEL_LOADED
        if os.environ.get("AJA_MOCK_EMBEDDINGS") == "1":
            return

        resolved_backend = (backend or get_active_backend()).strip().lower()
        if resolved_backend == "mock":
            return

        model_key = self._model_name if self._model_name else get_active_model()
        if self._is_backend_loaded(resolved_backend, model_key):
            return

        with _MODEL_LOAD_LOCK:
            if os.environ.get("AJA_MOCK_EMBEDDINGS") == "1":
                return
            resolved_backend = (backend or get_active_backend()).strip().lower()
            if resolved_backend == "mock":
                return
            model_key = self._model_name if self._model_name else get_active_model()
            if self._is_backend_loaded(resolved_backend, model_key):
                return

            spec = EMBEDDING_MODELS.get(model_key, {"st": model_key, "fastembed": model_key, "dim": 384})
            offline = is_offline()

            try:
                if resolved_backend == "onnx":
                    try:
                        # fastembed with MiniLM weights => vector-compatible with the
                        # sentence-transformers path (same model, same 384-dim output).
                        from fastembed import TextEmbedding
                    except ImportError:
                        # Explicit selection must fail loudly rather than silently
                        # degrade vectors (which would corrupt LanceDB similarity).
                        if os.environ.get("AJA_EMBEDDING_BACKEND") == "onnx" or _read_config_backend() == "onnx":
                            _raise_onnx_unavailable()
                        raise
                    if not is_model_cached(model_key, backend=resolved_backend) and offline:
                        raise OnnxBackendUnavailable(
                            f"Embedding model '{model_key}' ({spec['fastembed']}) weights are not cached locally "
                            f"and the system is operating offline. Outbound download blocked to prevent socket hang. "
                            f"To fix: 1) Run online to cache weights ('python -m aja setup --models'), "
                            f"2) Place weights in {AJAPaths.get_models_dir() / model_key}, or "
                            f"3) Enable mock embeddings with AJA_MOCK_EMBEDDINGS=1."
                        )
                    cache_dir = os.environ.get("FASTEMBED_CACHE_PATH") or str(
                        AJAPaths.get_models_dir() / "fastembed_cache"
                    )
                    logger.info("Loading ONNX embedding model (%s) via fastembed (cache=%s)...", spec["fastembed"], cache_dir)
                    if offline:
                        try:
                            onnx_inst = TextEmbedding(
                                model_name=spec["fastembed"],
                                cache_dir=cache_dir,
                                local_files_only=True,
                            )
                        except TypeError:
                            onnx_inst = TextEmbedding(model_name=spec["fastembed"], cache_dir=cache_dir)
                    else:
                        onnx_inst = TextEmbedding(model_name=spec["fastembed"], cache_dir=cache_dir)
                    if self._model_name:
                        self._local_model = onnx_inst
                        self._local_backend = "onnx"
                    else:
                        _ONNX_MODEL = onnx_inst
                elif resolved_backend == "sentence_transformers":
                    if not is_model_cached(model_key, backend=resolved_backend) and offline:
                        raise OnnxBackendUnavailable(
                            f"Embedding model '{model_key}' ({spec['st']}) weights are not cached locally "
                            f"and the system is operating offline. Outbound download blocked to prevent socket hang. "
                            f"To fix: 1) Run online to cache weights ('python -m aja setup --models'), "
                            f"2) Place weights in {AJAPaths.get_models_dir() / model_key}, or "
                            f"3) Enable mock embeddings with AJA_MOCK_EMBEDDINGS=1."
                        )
                    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
                    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        try:
                            import huggingface_hub.utils

                            huggingface_hub.utils.disable_progress_bars()
                        except Exception:
                            pass
                        from sentence_transformers import SentenceTransformer

                        logger.info("Loading sentence-transformers model (%s)...", spec["st"])
                        # Always prefer local cache to run 100% offline without phoning home.
                        # Never fall back to an online download when offline.
                        try:
                            st_inst = SentenceTransformer(spec["st"], local_files_only=True)
                        except TypeError:
                            st_inst = SentenceTransformer(spec["st"])
                        except Exception:
                            if offline:
                                raise
                            st_inst = SentenceTransformer(spec["st"])

                        if self._model_name:
                            self._local_model = st_inst
                            self._local_backend = "sentence_transformers"
                        else:
                            _SENTENCE_MODEL = st_inst
                elif resolved_backend == "llama_cpp":
                    _LOADED_BACKENDS["llama_cpp"] = model_key
                    _MODEL_LOADED = True
                    return
                else:  # explicit "mock" or unknown fallback
                    return
            except OnnxBackendUnavailable:
                raise
            except Exception as e:
                # Fail loudly: silent mock fallback would write garbage vectors
                # into persistent LanceDB tables and corrupt similarity search.
                raise OnnxBackendUnavailable(
                    f"Embedding backend '{resolved_backend}' failed to load "
                    f"({type(e).__name__}: {e}). Install a real backend with "
                    f"'pip install fastembed' (lightweight ONNX) or "
                    f"'pip install sentence-transformers' (torch), or force the "
                    f"test mock with AJA_MOCK_EMBEDDINGS=1."
                ) from e
            if not self._model_name:
                _LOADED_BACKENDS[resolved_backend] = model_key
                _MODEL_LOADED = bool(_LOADED_BACKENDS)

    def _compute_embed_llama_cpp(self, text: str) -> Optional[List[float]]:
        url = _resolve_llama_cpp_embed_url()
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps({"input": text}).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": "AJA-Embeddings/1.0"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                if resp.status == 200:
                    payload = json.loads(resp.read().decode("utf-8"))
                    data = payload.get("data", [])
                    if data and isinstance(data[0], dict) and "embedding" in data[0]:
                        vec = data[0]["embedding"]
                        if isinstance(vec, list):
                            return vec
        except Exception as e:
            logger.debug("llama.cpp embedding request failed: %s", e)
            return None
        return None

    def _compute_embed(self, text: str) -> List[float]:
        backend = get_active_backend()
        self._load_model(backend=backend)
        if backend == "mock":
            return self._mock_embed(text)
        if backend == "llama_cpp":
            vec = self._compute_embed_llama_cpp(text)
            if vec is not None:
                if len(vec) > self.dim:
                    return vec[: self.dim]
                elif len(vec) < self.dim:
                    return vec + [0.0] * (self.dim - len(vec))
                return vec
            logger.debug("llama.cpp embeddings returned None, falling back to local model.")

        onnx_model = (
            self._local_model
            if self._model_name and self._local_backend == "onnx"
            else (_ONNX_MODEL if not self._model_name else None)
        )
        active_st = (
            self._local_model
            if self._model_name and self._local_backend == "sentence_transformers"
            else (_SENTENCE_MODEL if not self._model_name else None)
        )
        if backend == "onnx" and onnx_model is not None:
            import numpy as np

            vec = next(iter(onnx_model.embed([text])))
            if isinstance(vec, np.ndarray):
                return vec.tolist()
            return list(vec)
        if backend == "sentence_transformers" and active_st is not None:
            # sentence-transformers returns a numpy array, convert to standard python float list
            import numpy as np

            vec = active_st.encode(text)
            if isinstance(vec, np.ndarray):
                return vec.tolist()
            return list(vec)
        if onnx_model is not None:
            import numpy as np

            vec = next(iter(onnx_model.embed([text])))
            if isinstance(vec, np.ndarray):
                return vec.tolist()
            return list(vec)
        if active_st is not None:
            import numpy as np

            vec = active_st.encode(text)
            if isinstance(vec, np.ndarray):
                return vec.tolist()
            return list(vec)
        return self._mock_embed(text)

    def _mock_embed(self, text: str) -> List[float]:
        """
        Deterministic mock embedding using word hashing.
        This provides a simple bag-of-words-like property so tests testing
        semantic overlap will see non-zero similarities.
        """
        vec = [0.0] * self.dim
        if not text:
            return vec

        words = re.findall(r"\b\w+\b", text.lower())
        for word in words:
            # Hash each word to a few indices
            seed = int(hashlib.sha256(word.encode("utf-8")).hexdigest()[:8], 16)
            rng = random.Random(seed)
            idx1 = rng.randint(0, self.dim - 1)
            idx2 = rng.randint(0, self.dim - 1)
            vec[idx1] += 1.0
            vec[idx2] += 1.0

        # Normalize to unit length (like cosine embeddings)
        mag = math.sqrt(sum(v * v for v in vec))
        if mag > 0:
            vec = [v / mag for v in vec]

        return vec
