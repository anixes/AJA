import io
from unittest.mock import MagicMock
import pytest
from rich.console import Console

from aja.interface.repl import TerminalREPL


def make_console() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, width=200, legacy_windows=False)
    return console, buf


class DummyCore:
    def __init__(self):
        self.active_agent = "generalist"

    def set_active_agent(self, role: str):
        if "[" in role:
            raise ValueError(f"Agent error [code=404]: role [{role}] not found")
        mock_spec = MagicMock()
        mock_spec.name = f"custom-[specialist]-{role}"
        mock_spec.description = "Performs [nested] operations & <tags>"
        mock_spec.get_available_tools.return_value = ["tool_a", "tool_b"]
        return mock_spec


def test_agent_command_markup_escaping_success():
    console, buf = make_console()
    core = DummyCore()
    repl = TerminalREPL(core=core, console=console, banner=False)

    res = repl._handle_slash_command("/agent custom")
    assert res == "handled"
    out = buf.getvalue()
    assert "Active agent switched to:" in out
    assert "custom-[specialist]-custom" in out
    assert "Performs [nested] operations & <tags>" in out


def test_agent_command_markup_escaping_error():
    console, buf = make_console()
    core = DummyCore()
    repl = TerminalREPL(core=core, console=console, banner=False)

    # Bracketed input causing bracketed exception message
    res = repl._handle_slash_command("/agent [invalid]")
    assert res == "handled"
    out = buf.getvalue()
    assert "Error switching agent:" in out
    assert "[code=404]" in out
    assert "role [[invalid]] not found" in out
