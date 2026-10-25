"""
test_chat_and_vault_tools.py - Unit tests for CHAT tool profile, Obsidian vault tools, and memory protection.
"""

import json
import os
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

from aja.orchestration.tools.native import (
    NativeToolRegistry,
    ToolProfile,
    CODE_TOOL_NAMES,
    CHAT_TOOL_NAMES,
)
from aja.orchestration.direct_loop import resolve_tool_profile
from aja.memory.obsidian_store import ObsidianVaultStore


class TestChatToolProfile:
    """Tests for ToolProfile.CHAT and INTERACTIVE schema resolution."""

    def test_chat_profile_includes_essential_and_memory_tools(self):
        """Verify CHAT profile includes code tools, telegram, and vault tools."""
        registry = NativeToolRegistry()
        schemas = registry.get_schemas(profile=ToolProfile.CHAT)
        tool_names = {s["function"]["name"] for s in schemas}

        # Essential coding tools
        assert "read_file" in tool_names
        assert "write_file" in tool_names
        assert "run_shell_command" in tool_names

        # Telegram and communication
        assert "send_telegram_message" in tool_names

        # Obsidian memory tools
        assert "search_vault" in tool_names
        assert "read_memory_note" in tool_names
        assert "record_memory" in tool_names
        assert "vault_health" in tool_names

        # Web & Utility tools
        assert "get_datetime" in tool_names
        assert "search_web" in tool_names
        assert "fetch_url" in tool_names

        # Desktop and mobile tools must NOT be present
        assert "mobile_send_sms" not in tool_names
        assert "desktop__screenshot" not in tool_names

    def test_interactive_profile_alias(self):
        """Verify INTERACTIVE profile returns the same tool suite as CHAT."""
        registry = NativeToolRegistry()
        chat_schemas = registry.get_schemas(profile=ToolProfile.CHAT)
        interactive_schemas = registry.get_schemas(profile=ToolProfile.INTERACTIVE)

        chat_names = {s["function"]["name"] for s in chat_schemas}
        interactive_names = {s["function"]["name"] for s in interactive_schemas}
        assert chat_names == interactive_names

    def test_code_profile_still_strictly_excludes_chat_tools(self):
        """Verify CODE profile maintains strict token diet and excludes telegram/vault tools."""
        registry = NativeToolRegistry()
        schemas = registry.get_schemas(profile=ToolProfile.CODE)
        tool_names = {s["function"]["name"] for s in schemas}

        assert "send_telegram_message" not in tool_names
        assert "search_vault" not in tool_names
        assert "record_memory" not in tool_names
        assert "vault_health" not in tool_names


class TestNativeToolRegistryVaultMethods:
    """Tests for NativeToolRegistry memory delegation to ObsidianVaultStore."""

    @pytest.fixture
    def isolated_vault(self, tmp_path: Path):
        """Create an isolated vault and patch get_vault_store."""
        vault_dir = tmp_path / "test_vault"
        vault_store = ObsidianVaultStore(vault_path=vault_dir)
        with patch("aja.memory.obsidian_store.get_vault_store", return_value=vault_store):
            yield vault_store

    def test_record_and_search_vault(self, isolated_vault):
        """Verify record_memory creates note and search_vault finds it."""
        registry = NativeToolRegistry()

        # Record a note
        result = registry.record_memory(
            content="Operator prefers dark mode and concise summaries.",
            tags=["preferences", "ui"],
            category="facts",
            note_id="operator_pref",
        )
        assert "operator_pref" in result
        assert "Successfully recorded memory note" in result

        # Search the vault
        search_res = registry.search_vault(query="dark mode")
        assert "operator_pref" in search_res
        assert "preferences" in search_res

        # Search no match
        empty_res = registry.search_vault(query="quantum teleportation")
        assert "No memory notes found" in empty_res

    def test_read_memory_note(self, isolated_vault):
        """Verify read_memory_note retrieves full note details."""
        registry = NativeToolRegistry()

        registry.record_memory(
            content="Deploy secret config via vps service.",
            tags=["devops"],
            note_id="devops_deploy",
        )

        res = registry.read_memory_note("devops_deploy")
        assert "devops_deploy" in res
        assert "Deploy secret config via vps service." in res

        # Not found
        missing = registry.read_memory_note("nonexistent_id_999")
        assert "Error: Memory note 'nonexistent_id_999' not found" in missing

    def test_vault_health(self, isolated_vault):
        """Verify vault_health returns JSON report with healthy status."""
        registry = NativeToolRegistry()
        registry.record_memory(content="Fact 1")

        health_str = registry.vault_health()
        data = json.loads(health_str)
        assert data["status"] == "healthy"
        assert data["total_notes"] >= 1
        assert "facts" in data["categories"]


class TestShellMemoryProtectionGuard:
    """Tests ensuring dangerous shell commands targeting memory paths are intercepted."""

    def test_guard_intercepts_tilde_aja(self):
        """Verify 'ls ~/.aja' is blocked with helpful memory tool guidance."""
        registry = NativeToolRegistry()
        res = registry.run_shell_command("ls -la ~/.aja")
        assert "Notice: Direct shell inspection or manipulation of AJA internal memory paths is restricted." in res
        assert "search_vault" in res

    def test_guard_intercepts_internal_vault_path(self):
        """Verify inspecting obsidian_vault directory is intercepted."""
        registry = NativeToolRegistry()
        res = registry.run_shell_command("cat obsidian_vault/facts.md")
        assert "Notice: Direct shell inspection or manipulation of AJA internal memory paths is restricted." in res


class TestResolveToolProfile:
    """Tests for direct_loop.py resolve_tool_profile logic."""

    def test_interactive_defaults_to_chat(self):
        """Interactive session without explicit profile defaults to 'chat'."""
        with patch.dict(os.environ, {}, clear=True):
            profile = resolve_tool_profile(tool_profile=None, interactive=True)
            assert profile == "chat"

    def test_non_interactive_defaults_to_code(self):
        """Non-interactive session without explicit profile defaults to 'code'."""
        with patch.dict(os.environ, {}, clear=True):
            profile = resolve_tool_profile(tool_profile=None, interactive=False)
            assert profile == "code"

    def test_explicit_profile_takes_precedence(self):
        """Explicit argument always overrides defaults and environment."""
        with patch.dict(os.environ, {"AJA_TOOL_PROFILE": "browser"}):
            profile = resolve_tool_profile(tool_profile="desktop", interactive=True)
            assert profile == "desktop"

    def test_env_var_takes_precedence_over_interactive_default(self):
        """Environment variable overrides interactive default when argument is None."""
        with patch.dict(os.environ, {"AJA_TOOL_PROFILE": "code"}):
            profile = resolve_tool_profile(tool_profile=None, interactive=True)
            assert profile == "code"
