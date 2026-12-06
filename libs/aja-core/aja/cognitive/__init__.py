"""
AJA Cognitive Engine: Autonomous Cognitive Agent Architecture
Synthesizing CoALA Tripartite Memory, AIOS Kernel, CodeAct, and Magentic-One.
"""

from aja.cognitive.prompts import (
    DEFAULT_SOUL,
    build_system_prompt,
    load_project_guidelines,
    load_soul,
)

__all__ = [
    "BiTemporalEntityGraph",
    "TemporalEntity",
    "TemporalRelation",
    "BaseSpecialist",
    "SysAdminSpecialist",
    "WebResearchSpecialist",
    "CodeEngineerSpecialist",
    "GeneralistSpecialist",
    "get_specialist",
    "list_specialists",
    "DEFAULT_SOUL",
    "build_system_prompt",
    "load_soul",
    "load_project_guidelines",
]

_LAZY_MODULES = {
    "BiTemporalEntityGraph": "aja.cognitive.temporal_graph",
    "TemporalEntity": "aja.cognitive.temporal_graph",
    "TemporalRelation": "aja.cognitive.temporal_graph",
    "BaseSpecialist": "aja.cognitive.specialists",
    "SysAdminSpecialist": "aja.cognitive.specialists",
    "WebResearchSpecialist": "aja.cognitive.specialists",
    "CodeEngineerSpecialist": "aja.cognitive.specialists",
    "GeneralistSpecialist": "aja.cognitive.specialists",
    "get_specialist": "aja.cognitive.specialists",
    "list_specialists": "aja.cognitive.specialists",
}


def __getattr__(name: str):
    if name in _LAZY_MODULES:
        import importlib

        mod = importlib.import_module(_LAZY_MODULES[name])
        return getattr(mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
