"""
libs/aja-core/aja/testing/fakes.py
==================================
Reusable in-memory test doubles satisfying AJA Core Ports protocols.
"""
from typing import Sequence, List, Dict, Any, Set, Optional
from aja.core.ports import SearchHit

class FakeVectorBackend:
    def __init__(self, hits: Optional[List[SearchHit]] = None):
        self._hits = list(hits) if hits else []

    def search(self, embedding: Sequence[float], k: int = 5) -> List[SearchHit]:
        return self._hits[:k]

class FakeBM25Backend:
    def __init__(self, hits: Optional[List[SearchHit]] = None):
        self._hits = list(hits) if hits else []

    def search(self, query: str, k: int = 5) -> List[SearchHit]:
        return self._hits[:k]

class FakeToolExecutor:
    def __init__(self, tools: Optional[Set[str]] = None, default_result: Optional[Dict[str, Any]] = None):
        self._tools = frozenset(tools or {"terminal.exec", "file.read", "file.write"})
        self._default_result = default_result or {"status": "success"}
        self.call_history: List[Dict[str, Any]] = []

    def execute(self, tool_name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.call_history.append({"tool": tool_name, "payload": payload})
        return dict(self._default_result)

    def available_tools(self) -> frozenset[str]:
        return self._tools
