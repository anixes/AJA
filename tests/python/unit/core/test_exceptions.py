# tests/python/unit/core/test_exceptions.py
import pytest
from aja.core.exceptions import (
    AJAError,
    CapabilityUnavailableError,
    RetrieverNotInitializedError,
    IndexNotBuiltError,
    ConfigurationError,
    ModelNotRegisteredError,
    ToolNotAvailableError,
    ExecutionFailedError,
)

def test_exception_hierarchy():
    assert issubclass(CapabilityUnavailableError, AJAError)
    assert issubclass(RetrieverNotInitializedError, CapabilityUnavailableError)
    assert issubclass(IndexNotBuiltError, RetrieverNotInitializedError)
    assert issubclass(ToolNotAvailableError, CapabilityUnavailableError)
    assert issubclass(ConfigurationError, AJAError)
    assert issubclass(ModelNotRegisteredError, ConfigurationError)
    assert issubclass(ExecutionFailedError, AJAError)

def test_exception_carries_remediation_hint():
    err = IndexNotBuiltError("Vault index missing. Run `aja doctor` or `aja index vault`.")
    assert "aja doctor" in str(err)
