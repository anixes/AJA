# tests/python/unit/interface/test_tui_model_switch.py
from unittest.mock import MagicMock
from aja.interface.tui_app import AJATuiApp
from aja.core.conversation import ConversationCore

def test_conversation_core_set_active_model():
    core = ConversationCore(
        gateway=MagicMock(),
        tools_registry=MagicMock(),
        executor=MagicMock(),
        model="qwen3-8-flash-free",
    )
    assert core._model == "qwen3-8-flash-free"

    core.set_active_model("glm-5.3-flash")
    assert core._model == "glm-5.3-flash"

def test_tui_app_set_model_mutates_conversation_core():
    app = AJATuiApp()
    mock_core = MagicMock(spec=ConversationCore)
    app._core = mock_core

    app.set_model("glm-5.3-flash")
    assert app._model_name == "glm-5.3-flash"
    mock_core.set_active_model.assert_called_once_with("glm-5.3-flash")
