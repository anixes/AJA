"""
libs/aja-core/aja/core/exceptions.py
====================================
Typed fail-loud exception hierarchy for AJA Core.
Every public method that cannot perform real work must raise a typed exception
carrying a clear remediation hint for the user or agent.
"""

class AJAError(Exception):
    """Base exception for all AJA domain errors."""
    pass

class ConfigurationError(AJAError):
    """Raised when configuration, environment variables, or machine paths are invalid."""
    pass

class ModelNotRegisteredError(ConfigurationError):
    """Raised when an unregistered or unconfigured model ID is requested."""
    pass

class CapabilityUnavailableError(AJAError):
    """Raised when a requested capability, tool, or runtime service is missing."""
    def __init__(self, message: str, component: str = "Unknown"):
        super().__init__(f"[{component}] {message}")
        self.component = component

class RetrieverNotInitializedError(CapabilityUnavailableError):
    """Raised when the vector or keyword retriever has not been initialized."""
    pass

class IndexNotBuiltError(RetrieverNotInitializedError):
    """Raised when LanceDB or BM25 index does not exist on disk."""
    pass

class ToolNotAvailableError(CapabilityUnavailableError):
    """Raised when a specific execution tool or binary is not available."""
    pass

class ExecutionFailedError(AJAError):
    """Raised when an operation runs but encounters a non-recoverable execution error."""
    def __init__(self, message: str, component: str = "Unknown"):
        super().__init__(f"[{component}] {message}")
        self.component = component
