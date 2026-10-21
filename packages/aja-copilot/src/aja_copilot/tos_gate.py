"""
Terms of Service (TOS) gate for AJA Copilot.

This module provides a mechanism to ensure that users have explicitly acknowledged
the GitHub Terms of Service before using the AJA Copilot features. It checks for
acknowledgment via an environment variable or a local configuration file.
"""

import json
import os
from pathlib import Path
from typing import Optional


class TOSAcknowledgmentRequiredError(Exception):
    """
    Exception raised when the user has not acknowledged the GitHub Terms of Service.

    Attributes:
        message (str): The error message containing instructions on how to acknowledge the TOS.
    """

    def __init__(self, message: str = "GitHub Terms of Service acknowledgment is required."):
        self.message = message
        super().__init__(self.message)


def _get_config_path() -> Path:
    """
    Returns the path to the AJA Copilot configuration file.

    The configuration file is located at ~/.aja/copilot.json.

    Returns:
        Path: The absolute path to the configuration file.
    """
    home_dir = Path.home()
    config_dir = home_dir / ".aja"
    config_file = config_dir / "copilot.json"
    return config_file


def _check_env_var() -> bool:
    """
    Checks if the AJA_COPILOT_TOS_ACKNOWLEDGED environment variable is set to '1' or 'true'.

    Returns:
        bool: True if the environment variable indicates acknowledgment, False otherwise.
    """
    env_value = os.environ.get("AJA_COPILOT_TOS_ACKNOWLEDGED", "").strip().lower()
    return env_value in ("1", "true")


def _check_config_file() -> bool:
    """
    Checks if the local configuration file (~/.aja/copilot.json) contains the TOS acknowledgment.

    The expected structure in the JSON file is:
    {
        "tos_acknowledged": true
    }

    Returns:
        bool: True if the configuration file exists and indicates acknowledgment, False otherwise.
    """
    config_path = _get_config_path()

    if not config_path.exists():
        return False

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        
        # Check for the specific key indicating TOS acknowledgment
        tos_acknowledged = data.get("tos_acknowledged", False)
        
        # Ensure it's strictly boolean true or string "true"/"1" for robustness
        if isinstance(tos_acknowledged, bool):
            return tos_acknowledged
        
        if isinstance(tos_acknowledged, str):
            return tos_acknowledged.strip().lower() in ("true", "1")
            
        return False

    except (json.JSONDecodeError, IOError, OSError):
        # If the file is malformed or cannot be read, treat as not acknowledged
        return False


def check_tos_acknowledgment() -> None:
    """
    Verifies that the user has acknowledged the GitHub Terms of Service.

    This function checks two sources for acknowledgment:
    1. The environment variable `AJA_COPILOT_TOS_ACKNOWLEDGED` being set to '1' or 'true'.
    2. The local configuration file `~/.aja/copilot.json` having `"tos_acknowledged": true`.

    If neither source confirms acknowledgment, a `TOSAcknowledgmentRequiredError` is raised.

    Raises:
        TOSAcknowledgmentRequiredError: If the TOS has not been acknowledged.
    """
    if _check_env_var():
        return
    
    if _check_config_file():
        return

    raise TOSAcknowledgmentRequiredError(
        "GitHub Terms of Service acknowledgment is required to use AJA Copilot. "
        "Please set the environment variable AJA_COPILOT_TOS_ACKNOWLEDGED=1 or add "
        '"tos_acknowledged": true to your ~/.aja/copilot.json configuration file.'
    )
