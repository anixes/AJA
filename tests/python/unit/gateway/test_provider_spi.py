import pytest
from aja.orchestration.providers.base import ProviderAdapter, ModelSpec, LLMResponse
from aja.orchestration.providers import (
    _REGISTRY,
    _MODEL_SPECS,
    register_adapter,
    get_adapter_class,
    register_model_spec,
    resolve_model_spec,
    available_model_specs,
)


@pytest.fixture(autouse=True)
def _restore_provider_registry():
    saved_registry = dict(_REGISTRY)
    saved_specs = dict(_MODEL_SPECS)
    try:
        yield
    finally:
        _REGISTRY.clear()
        _REGISTRY.update(saved_registry)
        _MODEL_SPECS.clear()
        _MODEL_SPECS.update(saved_specs)


def test_provider_spi_contract_and_dynamic_model_specs():
    class CustomAdapter(ProviderAdapter):
        provider_name = "test-provider"

        async def chat(self, model, messages, **kwargs):
            return LLMResponse(content="ok", model=model)

        async def stream(self, model, messages, **kwargs):
            yield "ok"

        async def close(self):
            pass

    register_adapter("custom-p", CustomAdapter)
    assert get_adapter_class("custom-p") is CustomAdapter

    spec = ModelSpec(
        id="custom-p:fast",
        context_window=64000,
        max_output_tokens=4096,
        supports_streaming=True,
        supports_tools=True,
    )
    register_model_spec(spec)

    resolved = resolve_model_spec("custom-p:fast")
    assert resolved is not None
    assert resolved.context_window == 64000
    assert resolved.max_output_tokens == 4096
    assert resolved.supports_tools is True
    assert "custom-p:fast" in available_model_specs()


def test_context_window_dynamic_registry_resolution():
    from aja.orchestration.context_window import resolve_model_limit

    register_model_spec(ModelSpec(id="custom:deep-ctx", context_window=200000))
    limit = resolve_model_limit(model="custom:deep-ctx")
    assert limit == int(200000 * 0.8)

