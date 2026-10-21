"""
Unit tests for the AJA Copilot Terms of Service (TOS) gate.

These tests verify that the TOS acknowledgment mechanism works correctly,
ensuring users must explicitly acknowledge GitHub Terms of Service before
using AJA Copilot features.
"""

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from aja_copilot.tos_gate import (
    TOSAcknowledgmentRequiredError,
    check_tos_acknowledgment,
    _check_env_var,
    _check_config_file,
    _get_config_path,
)


@pytest.mark.anyio
async def test_copilot_first_run_requires_tos_acknowledgment():
    """
    Test that when AJA_COPILOT_TOS_ACKNOWLEDGED is unset or '0',
    calling check_tos_acknowledgment() raises TOSAcknowledgmentRequiredError
    with 'GitHub Terms of Service' in the message.
    
    This simulates a first-run scenario where the user has not yet acknowledged
    the terms of service.
    """
    # Ensure environment variable is not set to an acknowledging value
    with patch.dict(os.environ, {}, clear=True):
        # Also ensure config file does not exist or doesn't have acknowledgment
        with patch("aja_copilot.tos_gate._check_config_file", return_value=False):
            with pytest.raises(TOSAcknowledgmentRequiredError) as exc_info:
                check_tos_acknowledgment()
            
            error_message = str(exc_info.value)
            assert "GitHub Terms of Service" in error_message, (
                f"Expected 'GitHub Terms of Service' in error message, got: {error_message}"
            )


@pytest.mark.anyio
async def test_copilot_first_run_requires_tos_acknowledgment_with_zero():
    """
    Test that when AJA_COPILOT_TOS_ACKNOWLEDGED is explicitly set to '0',
    calling check_tos_acknowledgment() raises TOSAcknowledgmentRequiredError.
    """
    with patch.dict(os.environ, {"AJA_COPILOT_TOS_ACKNOWLEDGED": "0"}):
        with patch("aja_copilot.tos_gate._check_config_file", return_value=False):
            with pytest.raises(TOSAcknowledgmentRequiredError) as exc_info:
                check_tos_acknowledgment()
            
            error_message = str(exc_info.value)
            assert "GitHub Terms of Service" in error_message


@pytest.mark.anyio
async def test_copilot_tos_acknowledged_via_env_one():
    """
    Test that when AJA_COPILOT_TOS_ACKNOWLEDGED is '1',
    check_tos_acknowledgment() passes without raising an exception.
    """
    with patch.dict(os.environ, {"AJA_COPILOT_TOS_ACKNOWLEDGED": "1"}):
        # Should not raise any exception
        check_tos_acknowledgment()


@pytest.mark.anyio
async def test_copilot_tos_acknowledged_via_env_true():
    """
    Test that when AJA_COPILOT_TOS_ACKNOWLEDGED is 'true',
    check_tos_acknowledgment() passes without raising an exception.
    """
    with patch.dict(os.environ, {"AJA_COPILOT_TOS_ACKNOWLEDGED": "true"}):
        # Should not raise any exception
        check_tos_acknowledgment()


@pytest.mark.anyio
async def test_copilot_tos_acknowledged_via_env_case_insensitive():
    """
    Test that AJA_COPILOT_TOS_ACKNOWLEDGED accepts case-insensitive values.
    """
    for value in ["TRUE", "True", "tRuE"]:
        with patch.dict(os.environ, {"AJA_COPILOT_TOS_ACKNOWLEDGED": value}):
            # Should not raise any exception
            check_tos_acknowledgment()


@pytest.mark.anyio
async def test_copilot_tos_acknowledged_via_config():
    """
    Test that when ~/.aja/copilot.json contains tos_acknowledged true,
    check_tos_acknowledgment() passes without raising an exception.
    """
    # Create a temporary directory structure to simulate ~/.aja/copilot.json
    import tempfile
    
    with tempfile.TemporaryDirectory() as tmpdir:
        config_dir = Path(tmpdir) / ".aja"
        config_dir.mkdir(parents=True, exist_ok=True)
        
        config_file = config_dir / "copilot.json"
        config_data = {"tos_acknowledged": True}
        config_file.write_text(json.dumps(config_data), encoding="utf-8")
        
        # Patch _get_config_path to return our temp config file
        with patch("aja_copilot.tos_gate._get_config_path", return_value=config_file):
            # Ensure env var is not set so we rely on config file
            with patch.dict(os.environ, {}, clear=True):
                # Should not raise any exception
                check_tos_acknowledgment()


@pytest.mark.anyio
async def test_copilot_tos_acknowledged_via_config_string_true():
    """
    Test that when ~/.aja/copilot.json contains tos_acknowledged as string "true",
    check_tos_acknowledgment() passes.
    """
    import tempfile
    
    with tempfile.TemporaryDirectory() as tmpdir:
        config_dir = Path(tmpdir) / ".aja"
        config_dir.mkdir(parents=True, exist_ok=True)
        
        config_file = config_dir / "copilot.json"
        config_data = {"tos_acknowledged": "true"}
        config_file.write_text(json.dumps(config_data), encoding="utf-8")
        
        with patch("aja_copilot.tos_gate._get_config_path", return_value=config_file):
            with patch.dict(os.environ, {}, clear=True):
                check_tos_acknowledgment()


@pytest.mark.anyio
async def test_copilot_tos_acknowledged_via_config_string_one():
    """
    Test that when ~/.aja/copilot.json contains tos_acknowledged as string "1",
    check_tos_acknowledgment() passes.
    """
    import tempfile
    
    with tempfile.TemporaryDirectory() as tmpdir:
        config_dir = Path(tmpdir) / ".aja"
        config_dir.mkdir(parents=True, exist_ok=True)
        
        config_file = config_dir / "copilot.json"
        config_data = {"tos_acknowledged": "1"}
        config_file.write_text(json.dumps(config_data), encoding="utf-8")
        
        with patch("aja_copilot.tos_gate._get_config_path", return_value=config_file):
            with patch.dict(os.environ, {}, clear=True):
                check_tos_acknowledgment()


@pytest.mark.anyio
async def test_copilot_tos_not_acknowledged_via_config_false():
    """
    Test that when ~/.aja/copilot.json contains tos_acknowledged false,
    check_tos_acknowledgment() raises TOSAcknowledgmentRequiredError.
    """
    import tempfile
    
    with tempfile.TemporaryDirectory() as tmpdir:
        config_dir = Path(tmpdir) / ".aja"
        config_dir.mkdir(parents=True, exist_ok=True)
        
        config_file = config_dir / "copilot.json"
        config_data = {"tos_acknowledged": False}
        config_file.write_text(json.dumps(config_data), encoding="utf-8")
        
        with patch("aja_copilot.tos_gate._get_config_path", return_value=config_file):
            with patch.dict(os.environ, {}, clear=True):
                with pytest.raises(TOSAcknowledgmentRequiredError):
                    check_tos_acknowledgment()


@pytest.mark.anyio
async def test_copilot_tos_missing_config_file():
    """
    Test that when ~/.aja/copilot.json does not exist and env var is not set,
    check_tos_acknowledgment() raises TOSAcknowledgmentRequiredError.
    """
    import tempfile
    
    with tempfile.TemporaryDirectory() as tmpdir:
        # Config file does not exist in this temp dir
        config_file = Path(tmpdir) / ".aja" / "copilot.json"
        
        with patch("aja_copilot.tos_gate._get_config_path", return_value=config_file):
            with patch.dict(os.environ, {}, clear=True):
                with pytest.raises(TOSAcknowledgmentRequiredError):
                    check_tos_acknowledgment()


@pytest.mark.anyio
async def test_copilot_tos_malformed_config_file():
    """
    Test that when ~/.aja/copilot.json is malformed JSON,
    check_tos_acknowledgment() raises TOSAcknowledgmentRequiredError.
    """
    import tempfile
    
    with tempfile.TemporaryDirectory() as tmpdir:
        config_dir = Path(tmpdir) / ".aja"
        config_dir.mkdir(parents=True, exist_ok=True)
        
        config_file = config_dir / "copilot.json"
        config_file.write_text("{ invalid json }", encoding="utf-8")
        
        with patch("aja_copilot.tos_gate._get_config_path", return_value=config_file):
            with patch.dict(os.environ, {}, clear=True):
                with pytest.raises(TOSAcknowledgmentRequiredError):
                    check_tos_acknowledgment()


@pytest.mark.anyio
async def test_check_env_var_returns_true_for_valid_values():
    """
    Unit test for _check_env_var helper function.
    """
    for value in ["1", "true", "TRUE", "True", " 1 ", " true "]:
        with patch.dict(os.environ, {"AJA_COPILOT_TOS_ACKNOWLEDGED": value}):
            assert _check_env_var() is True, f"Expected True for value '{value}'"


@pytest.mark.anyio
async def test_check_env_var_returns_false_for_invalid_values():
    """
    Unit test for _check_env_var helper function with invalid values.
    """
    for value in ["0", "false", "FALSE", "", "yes", "no", "2"]:
        with patch.dict(os.environ, {"AJA_COPILOT_TOS_ACKNOWLEDGED": value}):
            assert _check_env_var() is False, f"Expected False for value '{value}'"


@pytest.mark.anyio
async def test_check_env_var_returns_false_when_unset():
    """
    Unit test for _check_env_var when environment variable is not set.
    """
    with patch.dict(os.environ, {}, clear=True):
        assert _check_env_var() is False


@pytest.mark.anyio
async def test_get_config_path_returns_expected_location():
    """
    Unit test for _get_config_path helper function.
    """
    path = _get_config_path()
    assert isinstance(path, Path)
    assert path.name == "copilot.json"
    assert path.parent.name == ".aja"
