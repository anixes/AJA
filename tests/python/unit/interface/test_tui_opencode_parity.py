"""Comprehensive OpenCode-parity tests for AJATuiApp and aja.interface.tui_widgets."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rich.markdown import Markdown
from textual.geometry import Region
from textual.widgets import OptionList, Static

from aja.core.conversation import ConversationCore
from aja.core.events import Final, ThinkingDelta, ToolFinished, ToolStarted
from aja.interface.tui_app import (
    AJATuiApp,
    ApprovalGateCard,
    AssistantMessage,
    DiffCard,
    FileSessionStore,
    HeaderBar,
    HelpModal,
    InlineAutocompletePopup,
    InputDock,
    InputTextArea,
    ModelSelectorModal,
    SessionListModal,
    SidebarPanel,
    StatusBar,
    ThinkingBlock,
    ToolExecutionCard,
    ZeroStateHero,
    get_git_branch,
)
from aja.interface.tui_widgets.autocomplete import detect_completion_trigger
from aja.interface.tui_widgets.helpers import COMMAND_REGISTRY, SLASH_COMMANDS
from aja.interface.tui_widgets.model_catalog import CURATED_MODELS, list_model_entries
from aja.messaging.envelope import InboundMessage


BANNED_EMOJIS = [
    "👤", "🤖", "🛸", "⚙", "🚀", "⏳", "📊", "🌊", "🔍", "⚡",
    "❌", "⚠", "💭", "📄", "⌨", "🧑‍💻", "🗂",
]


def test_zero_consumer_emojis_across_all_tui_modules():
    """Every file under aja/interface/tui_widgets/ and tui_app.py must be emoji-free."""
    import aja.interface.tui_app as tui_app_mod

    app_path = Path(tui_app_mod.__file__)
    widgets_dir = app_path.parent / "tui_widgets"
    files = [app_path] + sorted(widgets_dir.glob("*.py"))
    assert len(files) >= 8
    for py_file in files:
        src = py_file.read_text(encoding="utf-8")
        for emoji in BANNED_EMOJIS:
            assert emoji not in src, f"Banned emoji '{emoji}' found in {py_file.name}"


def test_get_git_branch_returns_empty_outside_git_repo(tmp_path: Path):
    """Never fake 'main' outside a git repository."""
    assert get_git_branch(tmp_path) == ""


@pytest.mark.parametrize("size", [(80, 24), (120, 32), (160, 40)])
@pytest.mark.anyio
async def test_header_and_status_bars_visible_without_overflow(size):
    """HeaderBar and StatusBar must allocate 1 full row and never overflow horizontally."""
    app = AJATuiApp()
    app._model_name = "copilot:gpt-4o-mini"
    app._git_branch = "master"
    async with app.run_test(size=size) as pilot:
        await pilot.pause()
        header = app.query_one(HeaderBar)
        status = app.query_one(StatusBar)

        assert header.content_region.height == 1
        assert status.content_region.height == 1
        assert status.virtual_size.width <= size[0]

        header_line = header.render().plain if hasattr(header.render(), "plain") else str(header.render())
        assert "AJA OS" in header_line
        assert "master" in header_line

        mode_text = str(status.mode_badge.render())
        assert "[BUILD]" in mode_text

        model_text = str(status.model_badge.render())
        if size[0] >= 100:
            assert "copilot:gpt-4o-mini" in model_text
            assert ".." not in model_text


@pytest.mark.anyio
async def test_header_omits_branch_when_empty():
    app = AJATuiApp()
    app._git_branch = ""
    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        header = app.query_one(HeaderBar)
        assert "main" not in header.header_text
        assert "Branch" not in header.header_text


@pytest.mark.anyio
async def test_zero_state_hero_fits_80x24_without_scrollbar():
    app = AJATuiApp()
    app._model_name = "copilot:gpt-4o-mini"
    app._git_branch = ""
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        vp = app.conversation_viewport
        assert vp.max_scroll_y == 0


@pytest.mark.parametrize("size", [(80, 24), (120, 32), (160, 40)])
@pytest.mark.anyio
async def test_zero_state_hero_status_no_dangling_separator_or_orphan_branch(size):
    """ZeroStateHero status must never wrap with a dangling '│' or orphaned branch token."""
    from aja.interface.tokens import GLYPH_SEPARATOR

    app = AJATuiApp()
    app._model_name = "copilot:gpt-4o-mini"
    app._workspace_path = "D:/AgenticAI/Project1(no-name)"
    app._git_branch = "master"
    async with app.run_test(size=size) as pilot:
        await pilot.pause()
        hero = app.query_one(ZeroStateHero)
        status = hero.query_one(".hero-status", Static)

        assert app.conversation_viewport.max_scroll_y == 0

        # Check every rendered strip inside ZeroStateHero (header, status, buttons, hints)
        for child in hero.query("Static, Button"):
            w, h = child.content_region.width, child.content_region.height
            if w <= 0 or h <= 0:
                continue
            strips = child.render_lines(Region(0, 0, w, h))
            for strip in strips:
                text = strip.text.rstrip()
                assert not text.endswith(GLYPH_SEPARATOR), (
                    f"Dangling separator in {child.classes} at {size}: {text!r}"
                )
                assert not text.lstrip().startswith(GLYPH_SEPARATOR), (
                    f"Leading separator in {child.classes} at {size}: {text!r}"
                )

        # Verify status lines specifically: no orphan branch token and visually centered.
        sw, sh = status.content_region.width, status.content_region.height
        status_strips = status.render_lines(Region(0, 0, sw, sh))
        non_empty = [s.text.rstrip() for s in status_strips if s.text.strip()]
        assert non_empty, f"Empty ZeroStateHero status at {size}"
        assert all(line.strip() != "master" for line in non_empty), (
            f"Orphaned branch token at {size}: {non_empty!r}"
        )

        # Visual centering check on rendered text padding inside hero content region
        for line_strip in status_strips:
            raw = line_strip.text
            if not raw.strip():
                continue
            lpad = len(raw) - len(raw.lstrip())
            rpad = len(raw) - len(raw.rstrip())
            assert abs(lpad - rpad) <= 1, (
                f"Hero status text not centered at {size}: lpad={lpad}, rpad={rpad}, line={raw!r}"
            )

        if size[0] >= 120:
            assert len(non_empty) == 1
            assert "D:/AgenticAI/Project1(no-name)" in non_empty[0]
            assert "master" in non_empty[0]
        else:
            assert len(non_empty) == 1
            assert "Project1(no-name)" in non_empty[0]
            assert "master" in non_empty[0]


@pytest.mark.anyio
async def test_zero_state_hero_status_narrow_and_long_paths_wrap_cleanly():
    """With sidebar open at 80x24 and very long path/branch, group cleanly with no dangling '│'."""
    from aja.interface.tokens import GLYPH_SEPARATOR

    app = AJATuiApp()
    app._model_name = "copilot:claude-sonnet-4.6"
    app._workspace_path = "D:/AgenticAI/DeeplyNested/Workspace/Project1(no-name)"
    app._git_branch = "feat/very-long-branch-name-for-layout-test"
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        hero = app.query_one(ZeroStateHero)
        status = hero.query_one(".hero-status", Static)

        def _rendered_lines():
            strips = status.render_lines(
                Region(0, 0, status.content_region.width, status.content_region.height)
            )
            return [s.text.rstrip() for s in strips if s.text.strip()]

        # 80x24 without sidebar: clean 2-line grouping
        lines = _rendered_lines()
        assert len(lines) == 2
        for line in lines:
            assert not line.endswith(GLYPH_SEPARATOR)
            assert not line.lstrip().startswith(GLYPH_SEPARATOR)
        assert "copilot:claude-sonnet-4.6" in lines[0]
        assert "Project1(no-name)" in lines[1]
        assert "feat/very-long-branch-name-for-layout-test" in lines[1]

        # Open sidebar at 80x24 (very narrow content width): still no dangling '│'
        await pilot.press("ctrl+b")
        await pilot.pause()
        narrow_lines = _rendered_lines()
        assert narrow_lines
        for line in narrow_lines:
            assert not line.endswith(GLYPH_SEPARATOR), f"Dangling separator: {line!r}"
            assert not line.lstrip().startswith(GLYPH_SEPARATOR), f"Leading separator: {line!r}"

        # Dynamic model/agent update while sidebar is open must stay clean.
        hero.set_agent("ArchitectureSpecialist")
        hero.set_model("openrouter:anthropic/claude-sonnet-4-20250514-very-long-id")
        await pilot.pause()
        updated_lines = _rendered_lines()
        assert updated_lines
        for line in updated_lines:
            assert not line.endswith(GLYPH_SEPARATOR), f"Dangling separator: {line!r}"
            assert not line.lstrip().startswith(GLYPH_SEPARATOR), f"Leading separator: {line!r}"

        # Closing sidebar again restores the wider 2-line grouping with full model name.
        await pilot.press("ctrl+b")
        await pilot.pause()
        restored_lines = _rendered_lines()
        assert restored_lines
        for line in restored_lines:
            assert not line.endswith(GLYPH_SEPARATOR), f"Dangling separator: {line!r}"
            assert not line.lstrip().startswith(GLYPH_SEPARATOR), f"Leading separator: {line!r}"
        assert any("ArchitectureSpecialist" in line for line in restored_lines)


def test_zero_state_hero_status_edge_cases():
    """Handle trailing slashes, brackets, drive roots, whitespace, newlines, and narrow widths."""
    from rich.markup import render

    from aja.interface.tokens import GLYPH_SEPARATOR

    assert ZeroStateHero._compact_workspace("D:/AgenticAI/Project1(no-name)/") == "Project1(no-name)"
    assert ZeroStateHero._compact_workspace("D:\\AgenticAI\\app[v2]\\") == "app[v2]"
    assert ZeroStateHero._compact_workspace("D:/") == "D:/"
    assert ZeroStateHero._compact_workspace("~") == "~"
    assert ZeroStateHero._compact_workspace("/") == "/"
    assert ZeroStateHero._compact_workspace("") == ""
    assert ZeroStateHero._compact_workspace("   ") == ""

    hero = ZeroStateHero(
        model_name="copilot:gpt-4o-mini",
        workspace_path="D:/日本語/app[v2]/",
        git_branch="main",
        agent_name="",
    )
    for max_w in (1, 2, 8, 12, 20, 40, 60, 76, 120):
        plain = render(hero._format_status(max_width=max_w)).plain
        for line in plain.splitlines():
            assert not line.rstrip().endswith(GLYPH_SEPARATOR), f"max_w={max_w}: {line!r}"
            assert not line.lstrip().startswith(GLYPH_SEPARATOR), f"max_w={max_w}: {line!r}"

    # Whitespace-only tokens must not produce leading or trailing separators.
    ws_hero = ZeroStateHero(
        model_name="copilot:gpt-4o-mini",
        workspace_path="D:/AgenticAI/Project1(no-name)",
        git_branch="   ",
        agent_name="   ",
    )
    for max_w in (None, 12, 44, 74, 120):
        plain = render(ws_hero._format_status(max_width=max_w)).plain
        for line in plain.splitlines():
            assert not line.rstrip().endswith(GLYPH_SEPARATOR), f"ws max_w={max_w}: {line!r}"
            assert not line.lstrip().startswith(GLYPH_SEPARATOR), f"ws max_w={max_w}: {line!r}"

    # Embedded newlines/tabs must be collapsed to single spaces rather than orphaning lines.
    nl_hero = ZeroStateHero(
        model_name="m1\nm2",
        workspace_path="D:/a/b",
        git_branch="feat\nbranch\tname",
        agent_name="Gen",
    )
    nl_plain = render(nl_hero._format_status(max_width=120)).plain
    assert len(nl_plain.splitlines()) == 1
    assert "m1 m2" in nl_plain
    assert "feat branch name" in nl_plain

    # Wide CJK chars at max_width=1 must not emit blank lines.
    cjk_hero = ZeroStateHero(
        model_name="モデル名",
        workspace_path="D:/日本語/プロジェクト",
        git_branch="ブランチ",
        agent_name="エージェント",
        context_status="",
    )
    cjk_plain = render(cjk_hero._format_status(max_width=1)).plain
    assert cjk_plain == ""


@pytest.mark.anyio
async def test_zero_state_hero_sidebar_close_restores_single_line_and_handles_whitespace_branch():
    """Toggling sidebar closed at 80x24 expands back to 1 line; whitespace branch leaves no '│'."""
    from aja.interface.tokens import GLYPH_SEPARATOR

    app = AJATuiApp()
    app._model_name = "copilot:gpt-4o-mini"
    app._workspace_path = "D:/AgenticAI/Project1(no-name)"
    app._git_branch = "master"
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        hero = app.query_one(ZeroStateHero)
        status = hero.query_one(".hero-status", Static)

        def _lines():
            strips = status.render_lines(
                Region(0, 0, status.content_region.width, status.content_region.height)
            )
            return [s.text.rstrip() for s in strips if s.text.strip()]

        assert len(_lines()) == 1
        await pilot.press("ctrl+b")
        await pilot.pause()
        assert len(_lines()) == 2
        await pilot.press("ctrl+b")
        await pilot.pause()
        restored = _lines()
        assert len(restored) == 1
        assert "Project1(no-name)" in restored[0]
        assert "master" in restored[0]
        assert not restored[0].endswith(GLYPH_SEPARATOR)

    app_ws = AJATuiApp()
    app_ws._model_name = "copilot:gpt-4o-mini"
    app_ws._workspace_path = "D:/AgenticAI/Project1(no-name)"
    app_ws._git_branch = "   "
    async with app_ws.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        status = app_ws.query_one(ZeroStateHero).query_one(".hero-status", Static)
        strips = status.render_lines(
            Region(0, 0, status.content_region.width, status.content_region.height)
        )
        lines = [s.text.rstrip() for s in strips if s.text.strip()]
        assert len(lines) == 1
        assert not lines[0].endswith(GLYPH_SEPARATOR)
        assert not lines[0].lstrip().startswith(GLYPH_SEPARATOR)


def test_unsafe_bindings_removed():
    """Ctrl+M (Enter collision), Ctrl+S (XOFF), and Ctrl+A (editor key) must not be bound."""
    keys = {b.key for b in AJATuiApp.BINDINGS}
    assert "ctrl+m" not in keys
    assert "ctrl+s" not in keys
    assert "ctrl+a" not in keys
    assert "ctrl+x" in keys
    assert "ctrl+d" in keys


@pytest.mark.anyio
async def test_leader_key_chord_dispatch_and_escape_cancel():
    """Ctrl+X shows LEADER pill, dispatches m/l/b/h/d, and Escape cancels cleanly."""
    app = AJATuiApp()
    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        status = app.query_one(StatusBar)
        assert status.leader_badge.display is False

        # Cancel with Escape
        await pilot.press("ctrl+x")
        await pilot.pause()
        assert app._leader_active is True
        assert status.leader_badge.display is True

        await pilot.press("escape")
        await pilot.pause()
        assert app._leader_active is False
        assert status.leader_badge.display is False

        # Ctrl+X m -> ModelSelectorModal
        await pilot.press("ctrl+x", "m")
        await pilot.pause()
        assert isinstance(app.screen, ModelSelectorModal)
        await pilot.press("escape")
        await pilot.pause()

        # Ctrl+X l -> SessionListModal
        await pilot.press("ctrl+x", "l")
        await pilot.pause()
        assert isinstance(app.screen, SessionListModal)
        await pilot.press("escape")
        await pilot.pause()

        # Ctrl+X h -> HelpModal
        await pilot.press("ctrl+x", "h")
        await pilot.pause()
        assert isinstance(app.screen, HelpModal)
        await pilot.press("escape")
        await pilot.pause()

        # Ctrl+X b -> toggle sidebar
        sidebar = app.query_one(SidebarPanel)
        assert not sidebar.has_class("visible")
        await pilot.press("ctrl+x", "b")
        await pilot.pause()
        assert sidebar.has_class("visible")

        # Ctrl+X d -> expand/collapse all cards
        card = ToolExecutionCard("read_file", "a.py")
        think = ThinkingBlock()
        await app.conversation_viewport.mount(card)
        await app.conversation_viewport.mount(think)
        think.finalize()
        card.finish(True, 10.0, "hello output")
        await pilot.pause()
        assert card._expanded is False
        assert think.mode == "hide"

        await pilot.press("ctrl+x", "d")
        await pilot.pause()
        assert card._expanded is True
        assert think.mode == "show"

        await pilot.press("ctrl+x", "d")
        await pilot.pause()
        assert card._expanded is False
        assert think.mode == "hide"


def test_slash_registry_has_no_vault():
    assert "/vault" not in SLASH_COMMANDS
    assert all(spec.slash != "/vault" for spec in COMMAND_REGISTRY)
    assert "/models" in SLASH_COMMANDS
    assert "/sessions" in SLASH_COMMANDS
    assert "/compact" in SLASH_COMMANDS
    assert "/export" in SLASH_COMMANDS
    assert "/help" in SLASH_COMMANDS


def test_detect_completion_trigger_slash_and_file_with_line_range():
    assert detect_completion_trigger("/mod") == ("slash", "mod", "", 0)
    assert detect_completion_trigger("hello /mod")[0] is None
    assert detect_completion_trigger("@src/app.py#10-20") == ("file", "src/app.py", "#10-20", 0)
    assert detect_completion_trigger("check @foo.py") == ("file", "foo.py", "", 6)


@pytest.mark.anyio
async def test_inline_slash_autocomplete_and_tab_does_not_toggle_mode():
    app = AJATuiApp()
    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        dock = app.query_one(InputDock)
        ta = app.query_one("#input-box", InputTextArea)
        assert app.mode == "BUILD"

        ta.load_text("/mod")
        ta.move_cursor((0, 4))
        await pilot.pause()
        assert dock.popup.is_open is True

        await pilot.press("tab")
        await pilot.pause()
        assert app.mode == "BUILD"  # Tab completed slash command instead of flipping mode
        assert ta.text.startswith("/models")
        assert dock.popup.is_open is False


@pytest.mark.anyio
async def test_inline_file_mention_preserves_line_range(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "alpha.py").write_text("print('hi')\n", encoding="utf-8")
    (tmp_path / "beta.py").write_text("print('yo')\n", encoding="utf-8")

    popup = InlineAutocompletePopup()
    app = AJATuiApp()
    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        await app.conversation_viewport.mount(popup)
        popup.invalidate_file_cache()
        popup._populate_files("alpha", tmp_path)
        popup._suffix = "#10-20"
        popup._token_start = len("open ")
        assert popup.is_open is True
        replaced = popup.get_highlighted_replacement("open @alpha#10-20")
        assert replaced == "open @alpha.py#10-20 "


@pytest.mark.anyio
async def test_composer_multiline_ctrl_j_and_history(tmp_path: Path):
    hist_path = tmp_path / "history.json"
    app = AJATuiApp()
    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        dock = app.query_one(InputDock)
        dock._history_path = hist_path
        dock._persist_history = True
        dock.record_history("first prompt")
        dock.record_history("second prompt")

        ta = app.query_one("#input-box", InputTextArea)
        ta.focus()
        await pilot.press("up")
        await pilot.pause()
        assert ta.text == "second prompt"

        await pilot.press("up")
        await pilot.pause()
        assert ta.text == "first prompt"

        await pilot.press("down")
        await pilot.pause()
        assert ta.text == "second prompt"

        ta.clear()
        await pilot.press("a", "ctrl+j", "b")
        await pilot.pause()
        assert ta.text == "a\nb"


@pytest.mark.anyio
async def test_assistant_message_renders_rich_markdown():
    app = AJATuiApp()
    async with app.run_test(size=(120, 32)) as pilot:
        msg = AssistantMessage(model_name="copilot:gpt-4o-mini")
        await app.conversation_viewport.mount(msg)
        md_text = "# Heading\n\n```python\nprint('hello')\n```"
        msg.finalize(md_text)
        await pilot.pause()
        assert msg._rendered_text == md_text
        rendered = msg._body_widget.render()
        assert isinstance(rendered, Markdown) or isinstance(getattr(rendered, "_renderable", None), Markdown) or isinstance(msg._body_widget.content, Markdown)


@pytest.mark.anyio
async def test_tool_output_and_usage_update_status_and_sidebar():
    app = AJATuiApp()
    app._model_name = "copilot:gpt-4o-mini"
    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        app._dispatch_core_event(ToolStarted(name="write_file", args_summary="foo.py", call_id="c1"))
        app._dispatch_core_event(
            ToolFinished(
                name="write_file",
                success=True,
                duration_ms=55.0,
                output_path="foo.py",
                output="Wrote 42 bytes",
                call_id="c1",
            )
        )
        await pilot.pause()
        cards = list(app.conversation_viewport.query(ToolExecutionCard))
        assert len(cards) == 1
        assert cards[0]._details == "Wrote 42 bytes"
        assert "foo.py" in app._sidebar._modified_files

        app._dispatch_core_event(
            Final(
                text="Done.",
                usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=280, total_tokens=1280),
            )
        )
        await pilot.pause()
        assert app.status_bar.token_badge.used == 1280
        assert "%" in str(app.status_bar.token_badge.render())


@pytest.mark.anyio
async def test_approval_gate_keyboard_shortcuts():
    decisions = []
    app = AJATuiApp()
    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()

        app._pending_shell_commands["ap1"] = "echo hi"
        gate = ApprovalGateCard(reason="Run echo hi", approval_id="ap1")
        orig = app.on_approval_decision

        def spy(msg):
            decisions.append((msg.approval_id, msg.granted, msg.session_allow))
            orig(msg)

        app.on_approval_decision = spy
        await app.conversation_viewport.mount(gate)
        await pilot.pause()
        await pilot.press("a")
        await pilot.pause()
        assert decisions == [("ap1", True, True)]
        assert "shell:echo" in app._session_auto_approvals


def test_file_session_store_crud_and_export(tmp_path: Path):
    store = FileSessionStore(base_dir=tmp_path / "sessions")

    async def _exercise():
        await store.save(
            "sess-1",
            {
                "history": [
                    {"role": "user", "content": "Help me refactor parser.py"},
                    {"role": "assistant", "content": "Sure, let's inspect parser.py."},
                ],
                "model": "copilot:gpt-4o-mini",
                "active_agent": "coder",
            },
        )
        loaded = await store.load("sess-1")
        assert loaded["title"] == "Help me refactor parser.py"
        assert len(loaded["history"]) == 2

        listed = store.list_sessions()
        assert len(listed) == 1
        assert listed[0]["id"] == "sess-1"

        assert store.rename_session("sess-1", "Parser Refactor") is True
        assert store.get_session("sess-1")["title"] == "Parser Refactor"

        md_path = store.export_markdown("sess-1", dest=tmp_path / "out.md")
        assert md_path.exists()
        md = md_path.read_text(encoding="utf-8")
        assert "# Parser Refactor" in md
        assert "Help me refactor parser.py" in md

        assert store.delete_session("sess-1") is True
        assert store.get_session("sess-1") is None

    asyncio.run(_exercise())


def test_model_catalog_and_selector_include_copilot_gpt4o_mini():
    ids = [m[0] for m in CURATED_MODELS]
    assert "copilot:gpt-4o-mini" in ids
    entries = list_model_entries(active_model="copilot:gpt-4o-mini")
    active = [e for e in entries if e.id == "copilot:gpt-4o-mini"]
    assert len(active) == 1
    assert active[0].active is True
    assert active[0].context_window == 128_000


@pytest.mark.anyio
async def test_shell_command_runs_in_cwd_not_project_root(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app = AJATuiApp()
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cwd"] = kwargs.get("cwd")
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        with patch("aja.interface.tui_app.subprocess.run", side_effect=fake_run):
            await app._execute_shell_command("echo ok")
    assert Path(captured["cwd"]).resolve() == tmp_path.resolve()


def test_conversation_core_emits_tool_output_and_usage():
    async def _run():
        class FakeExecutor:
            async def dispatch_tool_calls(self, tool_calls=None, **kw):
                return [
                    SimpleNamespace(
                        tool="read_file",
                        success=True,
                        output="file contents here",
                        output_path="a.py",
                        call_id="c1",
                    )
                ]

        core = ConversationCore(
            gateway=MagicMock(),
            tools_registry=MagicMock(),
            executor=FakeExecutor(),
            recall_enabled=False,
        )

        async def fake_loop(*args, executor=None, **kwargs):
            await executor.dispatch_tool_calls(tool_calls=[{"id": "c1", "tool": "read_file", "args": {"path": "a.py"}}])
            return {
                "status": "completed",
                "turns": 1,
                "result": {"answer": "Done."},
                "attribution": {"token_usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}},
            }

        with patch("aja.orchestration.direct_loop.run_direct_loop", side_effect=fake_loop):
            events = [
                ev
                async for ev in core.handle(
                    InboundMessage(surface="cli", chat_id="t1", user_id="u1", text="hi")
                )
            ]

        tool_fins = [e for e in events if isinstance(e, ToolFinished)]
        assert len(tool_fins) == 1
        assert tool_fins[0].output == "file contents here"
        assert tool_fins[0].output_path == "a.py"

        finals = [e for e in events if isinstance(e, Final)]
        assert len(finals) == 1
        assert finals[0].usage is not None
        assert finals[0].usage.total_tokens == 150

    asyncio.run(_run())


def test_conversation_core_extracts_activity_result_fields():
    """Real ActivityResult stores tool output in .data/.stderr and files in .env_state."""
    from aja.orchestration.activity_rt import ActivityResult

    async def _run():
        class FakeExecutor:
            async def dispatch_tool_calls(self, tool_calls=None, **kw):
                return [
                    ActivityResult(
                        tool="read_file",
                        success=True,
                        data="def hello(): pass",
                        stderr="warn line",
                        env_state={"cwd": "/tmp", "modified_files": ["src/hello.py"]},
                        duration_ms=88,
                    )
                ]

        core = ConversationCore(
            gateway=MagicMock(),
            tools_registry=MagicMock(),
            executor=FakeExecutor(),
            recall_enabled=False,
        )

        async def fake_loop(*args, executor=None, **kwargs):
            await executor.dispatch_tool_calls(
                tool_calls=[{"id": "c1", "tool": "read_file", "args": {"path": "src/hello.py"}}]
            )
            return {"status": "completed", "turns": 1, "result": {"answer": "Done."}}

        with patch("aja.orchestration.direct_loop.run_direct_loop", side_effect=fake_loop):
            events = [
                ev
                async for ev in core.handle(
                    InboundMessage(surface="cli", chat_id="t-act", user_id="u1", text="hi")
                )
            ]

        tool_fins = [e for e in events if isinstance(e, ToolFinished)]
        assert len(tool_fins) == 1
        assert "def hello(): pass" in (tool_fins[0].output or "")
        assert "warn line" in (tool_fins[0].output or "")
        assert tool_fins[0].output_path == "src/hello.py"
        assert tool_fins[0].duration_ms == 88.0

    asyncio.run(_run())


@pytest.mark.parametrize("size", [(80, 24), (100, 24), (120, 32), (160, 40)])
@pytest.mark.anyio
async def test_status_bar_children_never_clip_with_leader_and_tokens(size):
    """Visible StatusBar children (especially ShortcutsHint) must not clip past right edge."""
    app = AJATuiApp()
    app._model_name = "copilot:claude-sonnet-4.6"
    app._git_branch = "master"
    async with app.run_test(size=size) as pilot:
        await pilot.pause()
        app.status_bar.token_badge.update_tokens(12345, total=200000)
        app.status_bar.set_leader_active(True)
        await pilot.pause()
        sb = app.query_one(StatusBar)
        right_edge = sb.content_region.right
        for ch in sb.children:
            if not ch.display:
                continue
            assert ch.region.right <= right_edge + 1, (
                f"{type(ch).__name__} right={ch.region.right} > {right_edge} at {size}"
            )
            if ch is sb.shortcuts_hint:
                text = str(ch.render())
                assert ch.region.width >= len(text), (
                    f"ShortcutsHint clipped at {size}: width={ch.region.width} < len({text!r})={len(text)}"
                )


@pytest.mark.anyio
async def test_zero_state_hero_escapes_brackets_and_opens_recent_session(tmp_path: Path):
    store = FileSessionStore(base_dir=tmp_path / "sessions")
    for idx, title in enumerate(
        ["[FIX] bug[0] in parser", "Second", "Third", "Fourth"], start=1
    ):
        await store.save(
            f"s{idx}",
            {
                "history": [
                    {"role": "user", "content": title},
                    {"role": "assistant", "content": f"reply {idx}"},
                ],
                "model": "copilot:gpt-4o-mini",
            },
        )
    # Force s1 to be most recent by renaming it last
    store.rename_session("s1", "[FIX] bug[0] in parser")

    app = AJATuiApp(chat_id="fresh", session_store=store)
    app._model_name = "copilot:gpt-4o-mini"
    app._git_branch = "master"
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        assert app.conversation_viewport.max_scroll_y == 0
        btn = app.query_one("#recent-sess-0")
        assert "[FIX] bug[0] in parser" in str(btn.label)

        await pilot.click("#recent-sess-0")
        await pilot.pause()
        assert app._chat_id == "s1"
        assert app._turn_count == 1


@pytest.mark.anyio
async def test_leader_chord_does_not_auto_approve_focused_gate():
    decisions = []
    app = AJATuiApp()
    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        app._pending_shell_commands["ap-safe"] = "rm -rf /tmp/test"
        gate = ApprovalGateCard(reason="Run dangerous cmd", approval_id="ap-safe")
        app.on_approval_decision = lambda m: decisions.append(
            (m.approval_id, m.granted, m.session_allow)
        )
        await app.conversation_viewport.mount(gate)
        await pilot.pause()

        await pilot.press("ctrl+x", "a")
        await pilot.pause()
        from aja.interface.tui_app import AgentSelectorModal

        assert isinstance(app.screen, AgentSelectorModal)
        assert decisions == []


@pytest.mark.anyio
async def test_modals_autohighlight_and_session_modal_keyflows(tmp_path: Path):
    store = FileSessionStore(base_dir=tmp_path / "sessions")
    await store.save(
        "s1",
        {
            "history": [
                {"role": "user", "content": "[MODE: PLAN - Strictly Read-Only]\nPlan auth refactor\n\nDesign tokens"},
                {"role": "assistant", "content": "Here is the plan."},
            ],
            "model": "copilot:gpt-4o-mini",
        },
    )
    assert store.get_session("s1")["title"] == "Design tokens"

    app = AJATuiApp(chat_id="cur", session_store=store)
    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()

        # CommandPaletteModal search auto-highlights and Enter executes HelpModal
        await pilot.press("ctrl+p")
        await pilot.pause()
        await pilot.press("h", "e", "l", "p")
        await pilot.pause()
        assert app.screen.query_one("#palette-options", OptionList).highlighted == 0
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, HelpModal)
        await pilot.press("escape")
        await pilot.pause()

        # ModelSelectorModal auto-highlights on open and search
        await pilot.press("ctrl+x", "m")
        await pilot.pause()
        ol = app.screen.query_one("#model-options", OptionList)
        assert ol.highlighted == 0
        await pilot.press("4", "o", "-", "m", "i", "n", "i")
        await pilot.pause()
        assert ol.highlighted == 0
        await pilot.press("escape")
        await pilot.pause()

        # SessionListModal defaults to first saved session, supports r rename, x export, d delete
        await pilot.press("ctrl+x", "l")
        await pilot.pause()
        assert isinstance(app.screen, SessionListModal)
        assert app.screen._highlighted_session_id() == "s1"

        await pilot.press("r")
        await pilot.pause()
        for ch in "Auth Refactor":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert store.get_session("s1")["title"] == "Auth Refactor"

        await pilot.press("x")
        await pilot.pause()
        export_path = tmp_path / "exports" / "s1.md"
        assert export_path.exists()
        assert "# Auth Refactor" in export_path.read_text(encoding="utf-8")

        await pilot.press("d")
        await pilot.pause()
        assert store.get_session("s1") is None


@pytest.mark.anyio
async def test_sidebar_recent_session_click_switches_session(tmp_path: Path):
    store = FileSessionStore(base_dir=tmp_path / "sessions")
    await store.save(
        "sb1",
        {
            "history": [
                {"role": "user", "content": "Hello sidebar"},
                {"role": "assistant", "content": "Hi!"},
            ],
            "model": "copilot:gpt-4o-mini",
        },
    )
    app = AJATuiApp(chat_id="cur", session_store=store)
    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+b")
        await pilot.pause()
        btn = app.query_one("Button.sidebar-session-btn")
        await pilot.click(btn)
        await pilot.pause()
        assert app._chat_id == "sb1"
        assert app._turn_count == 1


def test_file_session_store_concurrent_save_and_metadata_stress(tmp_path: Path):
    """Same-session concurrent save (10x5) and ensure_session_metadata (8x10) must succeed cleanly."""
    from concurrent.futures import ThreadPoolExecutor

    from aja.interface.tui_widgets.sessions import _atomic_write_json

    store = FileSessionStore(base_dir=tmp_path / "sessions")
    chat_id = "shared-win-race"

    # 1. save() 10 workers x 5 writes on the same chat_id
    save_errors: list[BaseException] = []

    def _save_worker(worker_idx: int) -> None:
        for i in range(5):
            try:
                asyncio.run(
                    store.save(
                        chat_id,
                        {
                            "history": [
                                {"role": "user", "content": f"w{worker_idx}-i{i}"},
                                {"role": "assistant", "content": f"reply-{worker_idx}-{i}"},
                            ],
                            "model": "copilot:gpt-4o-mini",
                            "active_agent": "coder",
                        },
                    )
                )
            except BaseException as exc:
                save_errors.append(exc)

    with ThreadPoolExecutor(max_workers=10) as pool:
        list(pool.map(_save_worker, range(10)))

    assert save_errors == [], f"Concurrent save() failed: {save_errors!r}"
    saved = store.get_session(chat_id)
    assert saved is not None
    assert saved["id"] == chat_id
    assert len(saved["history"]) == 2
    assert list((tmp_path / "sessions").glob("*.tmp")) == []

    # 2. ensure_session_metadata() 8 workers x 10 writes on the same chat_id
    meta_errors: list[BaseException] = []

    def _meta_worker(worker_idx: int) -> None:
        for i in range(10):
            try:
                store.ensure_session_metadata(
                    chat_id,
                    model=f"copilot:m-{worker_idx}-{i}",
                    active_agent="generalist",
                    workspace=str(tmp_path),
                )
            except BaseException as exc:
                meta_errors.append(exc)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_meta_worker, range(8)))

    assert meta_errors == [], f"Concurrent ensure_session_metadata() failed: {meta_errors!r}"
    after_meta = store.get_session(chat_id)
    assert after_meta is not None
    assert len(after_meta["history"]) == 2  # metadata updates must not clobber history
    assert list((tmp_path / "sessions").glob("*.tmp")) == []

    # 3. _atomic_write_json() removes temp file if serialization fails
    bad_target = tmp_path / "sessions" / "bad.json"
    with pytest.raises(TypeError):
        _atomic_write_json(bad_target, {"bad": object()})
    assert not bad_target.exists()
    assert list((tmp_path / "sessions").glob("*.tmp")) == []

    # 4. _read_raw() retries transient PermissionError so ensure_session_metadata keeps history
    import builtins
    from unittest.mock import patch

    real_open = builtins.open
    perm_calls = {"n": 0}

    def _flaky_open(file, *args, **kwargs):
        if str(file).endswith(f"{chat_id}.json") and perm_calls["n"] < 2:
            perm_calls["n"] += 1
            raise PermissionError("transient sharing violation")
        return real_open(file, *args, **kwargs)

    with patch("builtins.open", side_effect=_flaky_open):
        recovered = store.ensure_session_metadata(chat_id, model="copilot:recovered")
    assert perm_calls["n"] == 2
    assert len(recovered["history"]) == 2
    assert recovered["model"] == "copilot:recovered"
