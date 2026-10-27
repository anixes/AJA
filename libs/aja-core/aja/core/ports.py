"""
libs/aja-core/aja/core/ports.py
===============================
Domain interfaces (Protocols) for clean architecture decoupling in AJA Core.
Components must depend on these contracts rather than concrete adapters.
"""
from typing import Protocol, Sequence, runtime_checkable, Any, Dict, List
from dataclasses import dataclass, field

@dataclass(frozen=True)
class SearchHit:
    doc_id: str
    score: float
    content: str
    metadata: Dict[str, Any] = field(default_factory=dict)

@runtime_checkable
class VectorBackend(Protocol):
    """Protocol for semantic vector search stores (e.g. LanceDB)."""
    def search(self, embedding: Sequence[float], k: int = 5) -> List[SearchHit]: ...

@runtime_checkable
class BM25Backend(Protocol):
    """Protocol for full-text keyword search engines (e.g. BM25 / Tantivy)."""
    def search(self, query: str, k: int = 5) -> List[SearchHit]: ...

@runtime_checkable
class ToolExecutor(Protocol):
    """Protocol for executing tools in bounded sandboxes."""
    def execute(self, tool_name: str, payload: Dict[str, Any]) -> Dict[str, Any]: ...
    def available_tools(self) -> frozenset[str]: ...

@runtime_checkable
class MultimodalGateway(Protocol):
    """Protocol for vision-language multimodal inference."""
    async def describe(self, image_bytes: bytes, mime: str = "image/jpeg", prompt: str = "") -> str: ...
