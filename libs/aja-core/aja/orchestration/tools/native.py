import contextlib
import inspect
import json
import logging
import os
import re
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple
import uuid
from pydantic import BaseModel, Field

import traceback

from aja.utils.redact import redact_secrets

logger = logging.getLogger(__name__)

# Provider-safe tool-name constraints (OpenAI/Azure/DeepSeek/Anthropic/Gemini
# all reject names outside ^[a-zA-Z0-9_-]{1,64}$; dots are illegal).
_TOOL_NAME_SAFE_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_TOOL_NAME_INVALID_RE = re.compile(r"[^a-zA-Z0-9_-]")
_TOOL_NAME_MAX_LEN = 64

# Module-level bijection original <-> provider-safe name so schemas can be
# advertised with sanitized names while dispatch/execute reverse-map back.
_ORIGINAL_TO_SAFE: Dict[str, str] = {}
_SAFE_TO_ORIGINAL: Dict[str, str] = {}


def sanitize_tool_name(name: str) -> str:
    """Map an arbitrary tool name to a provider-safe identifier.

    Dots become double underscores; any other invalid character becomes a
    single underscore; results are capped at 64 chars. Collisions are broken
    with a deterministic numeric suffix so the mapping stays injective.
    """
    safe = _ORIGINAL_TO_SAFE.get(name)
    if safe:
        return safe
    safe = name.replace(".", "__")
    safe = _TOOL_NAME_INVALID_RE.sub("_", safe)[:_TOOL_NAME_MAX_LEN]
    if not _TOOL_NAME_SAFE_RE.match(safe):
        safe = "tool_" + abs(hash(name)) % 10**8
    base = safe
    counter = 1
    while _SAFE_TO_ORIGINAL.get(safe, name) != name:
        counter += 1
        suffix = f"_{counter}"
        safe = base[: _TOOL_NAME_MAX_LEN - len(suffix)] + suffix
    _ORIGINAL_TO_SAFE[name] = safe
    _SAFE_TO_ORIGINAL[safe] = name
    return safe


def desanitize_tool_name(name: str) -> str:
    """Reverse-map a provider-safe name to its original (may be unchanged)."""
    return _SAFE_TO_ORIGINAL.get(name, name)


DEFAULT_EXCLUDE_PARTS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", ".ruff_cache", "target", "dist", "build",
    ".mypy_cache", ".cargo",
}


class ToolSignatureError(TypeError):
    """Raised when tool-call arguments do not match the tool's signature.

    Distinct from tool-level failures (which return error strings) so the
    runtime can journal signature drift as TOOL_FAILED instead of silently
    misclassifying "Tool Execution Error: ..." output as success.
    """


class ToolProfile:
    """Standard tool profiles for controlling tool token budget and capabilities."""
    CODE = "code"
    CHAT = "chat"
    INTERACTIVE = "interactive"
    BROWSER = "browser"
    DESKTOP = "desktop"
    MOBILE = "mobile"
    FULL = "full"
    ALL = "all"


CODE_TOOL_NAMES = {
    "read_file",
    "write_file",
    "grep_search",
    "multi_replace",
    "sleep",
    "run_shell_command",
    "list_directory",
    "find_files",
    "get_file_info",
    "create_directory",
    "git_status",
    "git_diff",
    "git_commit",
    "ask_user",
}

CHAT_TOOL_NAMES = CODE_TOOL_NAMES | {
    "send_telegram_message",
    "notify_telegram",
    "search_vault",
    "read_memory_note",
    "record_memory",
    "patch_note_section",
    "vault_health",
    "query_past_experiences",
    "search_web",
    "fetch_url",
    "get_datetime",
}

BROWSER_TOOL_NAMES = {
    "browser.extract_markdown",
    "browser.wait_for_selector",
    "browser.navigate",
    "browser.click",
    "browser.fill",
    "browser.screenshot",
    "browser.extract_text",
    "browser.close",
}

DESKTOP_TOOL_NAMES = {
    "desktop.screenshot",
    "desktop.click",
    "desktop.type",
    "desktop.hotkey",
    "desktop.move_mouse",
}

MOBILE_TOOL_NAMES = {
    "mobile_send_sms",
    "mobile_get_battery",
    "mobile_get_location",
    "mobile_push_notification",
}


def _mobile_tools_enabled() -> bool:
    """Simulated mobile_* tools are opt-in and hidden from the LLM by default."""
    return os.environ.get("AJA_ENABLE_MOBILE_TOOLS", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )

def _convert_to_jupyter_notebook(content: str) -> str:
    """Smart notebook converter: wraps markdown/python text into valid Jupyter notebook JSON format."""
    cells = []
    # Case 1: Standard cell dividers like '# %%'
    if re.search(r"(?m)^# %%\s*", content):
        raw_blocks = re.split(r"(?m)^# %%\s*", content)
        for blk in raw_blocks:
            if not blk.strip():
                continue
            first_line = blk.strip().split("\n", 1)[0]
            if "[markdown]" in first_line.lower():
                body = blk.replace(first_line, "", 1).lstrip("\n")
                lines = body.splitlines(keepends=True)
                cleaned_lines = []
                for line in lines:
                    if line.startswith("# "):
                        cleaned_lines.append(line[2:])
                    elif line == "#\n":
                        cleaned_lines.append("\n")
                    elif line == "#":
                        cleaned_lines.append("")
                    else:
                        cleaned_lines.append(line)
                cells.append({
                    "cell_type": "markdown",
                    "id": uuid.uuid4().hex[:8],
                    "metadata": {},
                    "source": cleaned_lines,
                })
            else:
                cells.append({
                    "cell_type": "code",
                    "id": uuid.uuid4().hex[:8],
                    "execution_count": None,
                    "metadata": {},
                    "outputs": [],
                    "source": blk.splitlines(keepends=True),
                })
    # Case 2: Markdown text with embedded code blocks (```python ... ```)
    elif "```" in content:
        pattern = re.compile(r"```(?:python)?\s*\n(.*?)\n```", re.DOTALL)
        pos = 0
        for match in pattern.finditer(content):
            md_text = content[pos:match.start()].strip()
            if md_text:
                cells.append({
                    "cell_type": "markdown",
                    "id": uuid.uuid4().hex[:8],
                    "metadata": {},
                    "source": [line + "\n" for line in md_text.splitlines()],
                })
            code_text = match.group(1).strip()
            if code_text:
                cells.append({
                    "cell_type": "code",
                    "id": uuid.uuid4().hex[:8],
                    "execution_count": None,
                    "metadata": {},
                    "outputs": [],
                    "source": [line + "\n" for line in code_text.splitlines()],
                })
            pos = match.end()
        tail = content[pos:].strip()
        if tail:
            cells.append({
                "cell_type": "markdown",
                "id": uuid.uuid4().hex[:8],
                "metadata": {},
                "source": [line + "\n" for line in tail.splitlines()],
            })

    # Case 3: Raw python code without dividers
    if not cells:
        cells.append({
            "cell_type": "code",
            "id": uuid.uuid4().hex[:8],
            "execution_count": None,
            "metadata": {},
            "outputs": [],
            "source": content.splitlines(keepends=True),
        })

    nb_dict = {
        "cells": cells,
        "metadata": {"language_info": {"name": "python"}},
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    return json.dumps(nb_dict, indent=2)


class NativeToolRegistry:
    _external_schemas: Dict[str, Dict[str, Any]] = {}

    def __init__(self, engine: Optional[Any] = None):
        self.engine = engine
        self.tools = {}
        self.register_default_tools()

    @classmethod
    def register_external_schema(cls, schema: Dict[str, Any]) -> None:
        fn = schema.get("function", schema)
        name = fn.get("name")
        if name:
            cls._external_schemas[name] = {"type": "function", "function": fn}

    @classmethod
    def clear_external_schemas(cls, prefix: Optional[str] = None) -> None:
        if prefix is None:
            cls._external_schemas.clear()
            return
        for name in [name for name in cls._external_schemas if name.startswith(prefix)]:
            cls._external_schemas.pop(name, None)

    @classmethod
    def register_mcp_tools(cls, manager: Any) -> None:
        for schema in manager.get_registry_schemas():
            cls.register_external_schema(schema)

    def register_default_tools(self):
        self.tools["read_file"] = self.read_file
        self.tools["write_file"] = self.write_file
        self.tools["grep_search"] = self.grep_search
        self.tools["multi_replace"] = self.multi_replace
        self.tools["sleep"] = self.sleep
        self.tools["run_shell_command"] = self.run_shell_command
        self.tools["shell"] = self.run_shell_command
        self.tools["bash"] = self.run_shell_command
        self.tools["list_directory"] = self.list_directory
        self.tools["find_files"] = self.find_files
        self.tools["get_file_info"] = self.get_file_info
        self.tools["create_directory"] = self.create_directory
        self.tools["git_status"] = self.git_status
        self.tools["git_diff"] = self.git_diff
        self.tools["git_commit"] = self.git_commit
        self.tools["http_fetch"] = self.http_fetch
        self.tools["apply_patch"] = self.apply_patch
        self.tools["delete_path"] = self.delete_path
        self.tools["copy_path"] = self.copy_path
        self.tools["move_path"] = self.move_path
        self.tools["query_past_experiences"] = self.query_past_experiences
        self.tools["ask_user"] = self.ask_user
        self.tools["get_datetime"] = self.get_datetime
        self.tools["search_web"] = self.search_web
        self.tools["fetch_url"] = self.fetch_url
        self.tools["inspect_host_hardware"] = self.inspect_host_hardware
        self.tools["manage_local_models"] = self.manage_local_models
        self.tools["send_telegram_message"] = self.send_telegram_message
        self.tools["notify_telegram"] = self.send_telegram_message
        self.tools["search_vault"] = self.search_vault
        self.tools["read_memory_note"] = self.read_memory_note
        self.tools["record_memory"] = self.record_memory
        self.tools["patch_note_section"] = self.patch_note_section
        self.tools["vault_health"] = self.vault_health
        if _mobile_tools_enabled():
            try:
                from aja.orchestration.tools.mobile import (
                    mobile_send_sms,
                    mobile_get_battery,
                    mobile_get_location,
                    mobile_push_notification,
                )
                self.tools["mobile_send_sms"] = mobile_send_sms
                self.tools["mobile_get_battery"] = mobile_get_battery
                self.tools["mobile_get_location"] = mobile_get_location
                self.tools["mobile_push_notification"] = mobile_push_notification
            except Exception as e:
                logger.debug("Mobile tools registration skipped: %s", e)

    def get_schemas(
        self,
        interactive: bool = True,
        profile: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        schemas = [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "activity_type": "python",
                    "retry_policy": "safe",
                    "required_scope": "python.read_file",
                    "description": "Read the contents of a file.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Absolute path to the file."}
                        },
                        "required": ["path"]
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "activity_type": "python",
                    "retry_policy": "safe",
                    "required_scope": "python.write_file",
                    "description": "Create or overwrite a file with specific content.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Absolute path to the file."},
                            "content": {"type": "string", "description": "The full content to write."}
                        },
                        "required": ["path", "content"]
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "grep_search",
                    "activity_type": "python",
                    "retry_policy": "safe",
                    "required_scope": "python.grep_search",
                    "description": "Search for a regex pattern inside a specific directory or file.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "The search pattern (string or regex)."},
                            "path": {"type": "string", "description": "Absolute path to the directory or file to search in."}
                        },
                        "required": ["query", "path"]
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "multi_replace",
                    "activity_type": "python",
                    "retry_policy": "safe",
                    "required_scope": "python.multi_replace",
                    "description": "Replace multiple specific exact text blocks in a file.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Absolute path to the file."},
                            "replacements": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "target": {"type": "string", "description": "Exact existing text block to replace."},
                                        "replacement": {"type": "string", "description": "New text to insert."}
                                    },
                                    "required": ["target", "replacement"]
                                }
                            }
                        },
                        "required": ["path", "replacements"]
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "sleep",
                    "activity_type": "python",
                    "retry_policy": "safe",
                    "required_scope": "python.sleep",
                    "description": "Pause execution for a specified number of seconds. Use this when you need to wait for a background process, server, or test to finish.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "duration_seconds": {"type": "integer", "description": "Number of seconds to wait."}
                        },
                        "required": ["duration_seconds"]
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "run_shell_command",
                    "activity_type": "shell",
                    "retry_policy": "none",
                    "required_scope": "shell.write",
                    "description": "Run a shell command safely via the sandboxed PTY supervisor. The working directory persists across calls within a session.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "cmd": {
                                "type": "string",
                                "description": "The exact shell command to run. Do NOT prefix commands with inline environment variables (such as PYTHONPATH=...) as they are blocked by security policy. Do NOT chain multiple commands with && — call run_shell_command once per command."
                            }
                        },
                        "required": ["cmd"]
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "list_directory",
                    "activity_type": "python",
                    "retry_policy": "safe",
                    "required_scope": "python.list_directory",
                    "description": "List all files and subdirectories in a directory.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Absolute path to the directory."}
                        },
                        "required": ["path"]
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "find_files",
                    "activity_type": "python",
                    "retry_policy": "safe",
                    "required_scope": "python.find_files",
                    "description": "Recursively find files matching a glob pattern (e.g. '*.py' or '*.json') inside a directory.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Absolute path to the directory to search in."},
                            "pattern": {"type": "string", "description": "The search glob pattern."}
                        },
                        "required": ["path", "pattern"]
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "get_file_info",
                    "activity_type": "python",
                    "retry_policy": "safe",
                    "required_scope": "python.get_file_info",
                    "description": "Get metadata/info of a file or directory (existence, type, size, modified time).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Absolute path to the file or directory."}
                        },
                        "required": ["path"]
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "create_directory",
                    "activity_type": "python",
                    "retry_policy": "safe",
                    "required_scope": "python.create_directory",
                    "description": "Create a directory structure safely (creates parent folders recursively).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Absolute path of the directory structure to create."}
                        },
                        "required": ["path"]
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "git_status",
                    "activity_type": "python",
                    "retry_policy": "safe",
                    "required_scope": "python.git_status",
                    "description": "Show the working tree status (staged, unstaged, untracked files).",
                    "parameters": {
                        "type": "object",
                        "properties": {}
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "git_diff",
                    "activity_type": "python",
                    "retry_policy": "safe",
                    "required_scope": "python.git_diff",
                    "description": "Show changes between commits, commit and working tree, staged changes, etc.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Optional specific file or folder path to get diff for."},
                            "ref": {"type": "string", "description": "Optional commit, branch, or revision range to compare (e.g. 'HEAD~1', 'main', or 'latest'). Use 'latest' or 'HEAD~1' to inspect the most recent commit."},
                            "staged": {"type": "boolean", "description": "If true, show staged/cached changes (--staged)."}
                        }
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "git_commit",
                    "activity_type": "python",
                    "retry_policy": "none",
                    "required_scope": "python.git_commit",
                    "description": "Stage all modified files and commit them with a message.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "message": {"type": "string", "description": "The commit message description."}
                        },
                        "required": ["message"]
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "http_fetch",
                    "activity_type": "python",
                    "retry_policy": "safe",
                    "required_scope": "python.http_fetch",
                    "description": "Fetch text/HTML content of a URL safely.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "url": {"type": "string", "description": "The web URL to fetch."}
                        },
                        "required": ["url"]
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "apply_patch",
                    "activity_type": "python",
                    "retry_policy": "safe",
                    "required_scope": "python.apply_patch",
                    "description": "Apply a unified diff patch to codebase files using git apply.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "The path of the file being patched."},
                            "diff_text": {"type": "string", "description": "The exact diff/patch content (unified diff format) to apply."}
                        },
                        "required": ["path", "diff_text"]
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "delete_path",
                    "activity_type": "python",
                    "retry_policy": "none",
                    "required_scope": "python.delete_path",
                    "description": "Delete a file or folder safely with boundary protection.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Absolute path to the file or folder to delete."},
                            "recursive": {"type": "boolean", "description": "Whether to delete directory recursively.", "default": False}
                        },
                        "required": ["path"]
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "copy_path",
                    "activity_type": "python",
                    "retry_policy": "safe",
                    "required_scope": "python.copy_path",
                    "description": "Copy a file or directory safely to another path within the project root.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "src": {"type": "string", "description": "Source path to copy from."},
                            "dest": {"type": "string", "description": "Destination path to copy to."}
                        },
                        "required": ["src", "dest"]
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "move_path",
                    "activity_type": "python",
                    "retry_policy": "none",
                    "required_scope": "python.move_path",
                    "description": "Move a file or directory safely within the project root.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "src": {"type": "string", "description": "Source path to move from."},
                            "dest": {"type": "string", "description": "Destination path to move to."}
                        },
                        "required": ["src", "dest"]
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "query_past_experiences",
                    "activity_type": "python",
                    "retry_policy": "safe",
                    "required_scope": "python.query_past_experiences",
                    "description": "Retrieve semantically similar past run experiences/failures/plans from memory.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "The search query (e.g. 'pytest error' or 'git status error')."},
                            "limit": {"type": "integer", "description": "Maximum number of experiences to retrieve.", "default": 3}
                        },
                        "required": ["query"]
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "search_web",
                    "retry_policy": "safe",
                    "required_scope": "web.search",
                    "description": "Search the web. Returns a list of {title, url, snippet}. Uses the first configured provider (Serper/Brave/Bing API keys) or zero-config DuckDuckGo.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "Search query."},
                            "max_results": {"type": "integer", "default": 5, "description": "Max results (1-10)."}
                        },
                        "required": ["query"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "fetch_url",
                    "retry_policy": "safe",
                    "required_scope": "web.read",
                    "description": "Fetch a web page and return clean markdown-ish main content with the page title. Prefer this over http_fetch for reading pages.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "url": {"type": "string"},
                            "max_chars": {"type": "integer", "default": 8000, "description": "Content character cap."}
                        },
                        "required": ["url"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "browser.extract_markdown",
                    "activity_type": "browser",
                    "retry_policy": "safe",
                    "required_scope": "browser.read",
                    "description": "Extract the mission browser page (or a selector within it) as clean markdown-ish text. Prefer this over extract_text for reading pages.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "selector": {"type": "string", "default": "body"},
                            "max_chars": {"type": "integer", "default": 8000},
                        },
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "browser.wait_for_selector",
                    "activity_type": "browser",
                    "retry_policy": "none",
                    "required_scope": "browser.interact",
                    "description": "Wait until a selector reaches the given state before interacting with it.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "selector": {"type": "string"},
                            "state": {"type": "string", "default": "visible"},
                            "timeout_s": {"type": "number", "default": 30},
                        },
                        "required": ["selector"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "browser.navigate",
                    "activity_type": "browser",
                    "retry_policy": "none",
                    "required_scope": "browser.navigate",
                    "description": "Navigate the mission browser session to a URL.",
                    "parameters": {
                        "type": "object",
                        "properties": {"url": {"type": "string"}, "wait_until": {"type": "string"}},
                        "required": ["url"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "browser.click",
                    "activity_type": "browser",
                    "retry_policy": "none",
                    "required_scope": "browser.interact",
                    "description": "Click a selector in the mission browser session.",
                    "parameters": {
                        "type": "object",
                        "properties": {"selector": {"type": "string"}},
                        "required": ["selector"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "browser.fill",
                    "activity_type": "browser",
                    "retry_policy": "none",
                    "required_scope": "browser.interact",
                    "description": "Fill a selector with text in the mission browser session.",
                    "parameters": {
                        "type": "object",
                        "properties": {"selector": {"type": "string"}, "text": {"type": "string"}},
                        "required": ["selector", "text"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "browser.screenshot",
                    "activity_type": "browser",
                    "retry_policy": "safe",
                    "required_scope": "browser.read",
                    "description": "Capture a screenshot of the mission browser session.",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}, "full_page": {"type": "boolean"}},
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "browser.extract_text",
                    "activity_type": "browser",
                    "retry_policy": "safe",
                    "required_scope": "browser.read",
                    "description": "Extract text from a selector in the mission browser session.",
                    "parameters": {
                        "type": "object",
                        "properties": {"selector": {"type": "string"}},
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "browser.close",
                    "activity_type": "browser",
                    "retry_policy": "none",
                    "required_scope": "browser.interact",
                    "description": "Close the mission browser session.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "desktop.screenshot",
                    "activity_type": "desktop",
                    "retry_policy": "safe",
                    "required_scope": "desktop.interact",
                    "description": "Capture a desktop screenshot.",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "desktop.click",
                    "activity_type": "desktop",
                    "retry_policy": "none",
                    "required_scope": "desktop.interact",
                    "description": "Click a desktop coordinate.",
                    "parameters": {
                        "type": "object",
                        "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}, "button": {"type": "string"}},
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "desktop.type",
                    "activity_type": "desktop",
                    "retry_policy": "none",
                    "required_scope": "desktop.interact",
                    "description": "Type text into the active desktop target.",
                    "parameters": {
                        "type": "object",
                        "properties": {"text": {"type": "string"}, "interval": {"type": "number"}},
                        "required": ["text"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "desktop.hotkey",
                    "activity_type": "desktop",
                    "retry_policy": "none",
                    "required_scope": "desktop.interact",
                    "description": "Press a desktop hotkey sequence.",
                    "parameters": {
                        "type": "object",
                        "properties": {"keys": {"type": "array", "items": {"type": "string"}}},
                        "required": ["keys"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "desktop.move_mouse",
                    "activity_type": "desktop",
                    "retry_policy": "none",
                    "required_scope": "desktop.interact",
                    "description": "Move the desktop mouse pointer.",
                    "parameters": {
                        "type": "object",
                        "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}, "duration": {"type": "number"}},
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_datetime",
                    "activity_type": "python",
                    "retry_policy": "safe",
                    "required_scope": "python.read",
                    "description": "Get current real-time system date, time, day of the week, and timezone.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "location": {"type": "string", "description": "Optional location or timezone name"}
                        }
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "mobile_send_sms",
                    "activity_type": "mobile",
                    "retry_policy": "none",
                    "required_scope": "mobile.sms",
                    "description": "Send an SMS text message through your connected mobile phone carrier.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "to": {"type": "string", "description": "Recipient phone number (e.g. +1234567890)"},
                            "message": {"type": "string", "description": "Text content of the SMS"},
                        },
                        "required": ["to", "message"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "mobile_get_battery",
                    "activity_type": "mobile",
                    "retry_policy": "safe",
                    "required_scope": "mobile.telemetry",
                    "description": "Get current battery level and charging state of your mobile device.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "mobile_get_location",
                    "activity_type": "mobile",
                    "retry_policy": "safe",
                    "required_scope": "mobile.telemetry",
                    "description": "Get current geolocation coordinates and active geofence zone of your mobile device.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "mobile_push_notification",
                    "activity_type": "mobile",
                    "retry_policy": "none",
                    "required_scope": "mobile.notify",
                    "description": "Send a high-priority push alert notification to your mobile phone screen.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string", "description": "Notification title"},
                            "body": {"type": "string", "description": "Notification message body"},
                        },
                        "required": ["title"],
                    },
                },
            },
        ]
        
        if interactive:
            schemas.append({
                "type": "function",
                "function": {
                    "name": "ask_user",
                    "activity_type": "python",
                    "retry_policy": "safe",
                    "required_scope": "python.ask_user",
                    "description": "Pause execution and ask the user a clarifying question. Use this only when you encounter genuine ambiguity and need human input to proceed.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "question": {"type": "string", "description": "The question to ask the user."}
                        },
                        "required": ["question"]
                    }
                }
            })
        schemas.append({
            "type": "function",
            "function": {
                "name": "inspect_host_hardware",
                "activity_type": "python",
                "retry_policy": "safe",
                "required_scope": "python.read",
                "description": "Inspect the host machine hardware specifications including OS, CPU cores, RAM, and NVIDIA CUDA GPU VRAM and driver.",
                "parameters": {"type": "object", "properties": {}}
            }
        })
        schemas.append({
            "type": "function",
            "function": {
                "name": "manage_local_models",
                "activity_type": "python",
                "retry_policy": "none",
                "required_scope": "python.write",
                "description": "Inspect, list, start, stop, or activate local GGUF models on the host machine using llama.cpp and CUDA offload.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["status", "list", "start", "stop", "activate"],
                            "description": "Action to perform on local models or engines."
                        },
                        "model": {
                            "type": "string",
                            "description": "Model filename, name, or URI (e.g. 'qwen2.5-coder-7b-instruct-q3_k_m.gguf' or 'llama_cpp:...')."
                        },
                        "role": {
                            "type": "string",
                            "enum": ["worker", "planner"],
                            "default": "worker",
                            "description": "Role to assign the model to if activating."
                        }
                    },
                    "required": ["action"]
                }
            }
        })
        schemas.append({
            "type": "function",
            "function": {
                "name": "send_telegram_message",
                "activity_type": "python",
                "retry_policy": "safe",
                "required_scope": "python.send_telegram_message",
                "description": "Send a notification message or ping to the operator via Telegram. Uses TELEGRAM_BOT_TOKEN (or TELEGRAM_TOKEN) and TELEGRAM_ALLOWED_USER_ID from the environment if chat_id is omitted.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "message": {
                            "type": "string",
                            "description": "The message text to send to the operator via Telegram."
                        },
                        "chat_id": {
                            "type": "string",
                            "description": "Optional Telegram chat ID or user ID. If omitted, defaults to the configured TELEGRAM_ALLOWED_USER_ID."
                        }
                    },
                    "required": ["message"]
                }
            }
        })
        schemas.append({
            "type": "function",
            "function": {
                "name": "search_vault",
                "activity_type": "python",
                "retry_policy": "safe",
                "required_scope": "python.read",
                "description": "Search long-term memory in the Obsidian vault. Pass concise keywords or concepts (e.g. 'user profile', 'identity', 'AJA', 'preferences') rather than conversational sentences. Example: search_vault(query='user profile')",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Search keywords or concepts to match. Keep concise (e.g. 'user profile', 'skills', 'AJA')."
                        },
                        "tags": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional list of tags to filter results."
                        },
                        "limit": {
                            "type": "integer",
                            "default": 10,
                            "description": "Maximum number of notes to return."
                        }
                    }
                }
            }
        })
        schemas.append({
            "type": "function",
            "function": {
                "name": "read_memory_note",
                "activity_type": "python",
                "retry_policy": "safe",
                "required_scope": "python.read",
                "description": "Read the full contents of a specific long-term memory note by its ID.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "note_id": {
                            "type": "string",
                            "description": "The exact ID of the memory note to read."
                        }
                    },
                    "required": ["note_id"]
                }
            }
        })
        schemas.append({
            "type": "function",
            "function": {
                "name": "record_memory",
                "activity_type": "python",
                "retry_policy": "safe",
                "required_scope": "python.write",
                "description": "Store a new memory, learned fact, skill guideline, or reflection in the persistent Obsidian vault. Credentials and secrets are automatically redacted before storage.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "The knowledge, fact, skill, or observation content to preserve."
                        },
                        "tags": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional tags for categorization (e.g. ['preference', 'python', 'project'])."
                        },
                        "category": {
                            "type": "string",
                            "enum": ["facts", "skills", "episodes", "missions", "reflections"],
                            "default": "facts",
                            "description": "Vault subfolder category to place this note into."
                        },
                        "note_id": {
                            "type": "string",
                            "description": "Optional custom unique note identifier. If omitted, an ID is generated automatically."
                        }
                    },
                    "required": ["content"]
                }
            }
        })
        schemas.append({
            "type": "function",
            "function": {
                "name": "patch_note_section",
                "activity_type": "python",
                "retry_policy": "safe",
                "required_scope": "python.write",
                "description": (
                    "Safely append or replace content under a specific Markdown heading in an existing memory note. "
                    "Content is scoped inside a delimited Scribe block so human-written text is never touched. "
                    "Example: patch_note_section(note_id='project_aja_os', section_heading='Recent Activity', content='Completed Phase 1 of EntityRegistry.')"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "note_id": {
                            "type": "string",
                            "description": "Target note identifier or filename stem."
                        },
                        "section_heading": {
                            "type": "string",
                            "description": "Heading name under which to patch (e.g. 'Recent Activity', 'Decisions', 'Lessons Learned')."
                        },
                        "content": {
                            "type": "string",
                            "description": "The Markdown content to append or insert under the heading."
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["append", "replace"],
                            "default": "append",
                            "description": "Whether to append to existing scribe block or replace it."
                        }
                    },
                    "required": ["note_id", "section_heading", "content"]
                }
            }
        })
        schemas.append({
            "type": "function",
            "function": {
                "name": "vault_health",
                "activity_type": "python",
                "retry_policy": "safe",
                "required_scope": "python.read",
                "description": "Check the health, integrity, and category counts of the Obsidian memory vault. Use this rather than shell commands to check memory status.",
                "parameters": {"type": "object", "properties": {}}
            }
        })
        try:
            from aja.api.mcp_client import get_default_mcp_manager
            for schema in get_default_mcp_manager().get_registry_schemas():
                self.register_external_schema(schema)
        except Exception as exc:
            logger.debug("External MCP schemas unavailable: %s", exc)
        mobile_enabled = _mobile_tools_enabled()
        if not mobile_enabled:
            schemas = [
                s
                for s in schemas
                if s.get("function", s).get("name", "") not in MOBILE_TOOL_NAMES
            ]
        all_schemas = schemas + list(self._external_schemas.values())
        sanitized = [self._sanitize_schema(t) for t in all_schemas]

        resolved_profile = (profile or os.environ.get("AJA_TOOL_PROFILE") or "").strip().lower()
        if not resolved_profile or resolved_profile in (ToolProfile.ALL, ToolProfile.FULL):
            return sanitized

        if resolved_profile == ToolProfile.CODE:
            allowed_tools = set(CODE_TOOL_NAMES)
        elif resolved_profile in (ToolProfile.CHAT, ToolProfile.INTERACTIVE):
            allowed_tools = set(CHAT_TOOL_NAMES)
        elif resolved_profile == ToolProfile.BROWSER:
            allowed_tools = set(CODE_TOOL_NAMES) | set(BROWSER_TOOL_NAMES)
        elif resolved_profile == ToolProfile.DESKTOP:
            allowed_tools = set(CODE_TOOL_NAMES) | set(DESKTOP_TOOL_NAMES)
        elif resolved_profile == ToolProfile.MOBILE:
            allowed_tools = set(CODE_TOOL_NAMES) | set(MOBILE_TOOL_NAMES)
        else:
            logger.warning("[NativeToolRegistry] Unknown tool profile '%s', falling back to CODE profile.", resolved_profile)
            allowed_tools = set(CODE_TOOL_NAMES)

        filtered = []
        for s in sanitized:
            fn = s.get("function", s)
            name = fn.get("name", "")
            orig_name = desanitize_tool_name(name)
            if (
                orig_name in allowed_tools
                or name in allowed_tools
                or orig_name.startswith("mcp.")
            ):
                filtered.append(s)

        return filtered

    @staticmethod
    def _sanitize_schema(schema: Dict[str, Any]) -> Dict[str, Any]:
        """Return a copy of ``schema`` whose advertised name is provider-safe."""
        fn = schema.get("function", schema)
        original = fn.get("name", "")
        safe = sanitize_tool_name(original)
        if safe == original:
            return schema
        sanitized = json.loads(json.dumps(schema))
        target = sanitized.get("function", sanitized)
        target["name"] = safe
        return sanitized

    @staticmethod
    def _normalize_tool_call(name: str, arguments: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        """Normalize tool aliases and argument variations."""
        normalized_name = desanitize_tool_name(name)
        normalized_args = arguments

        if normalized_name in ("shell", "bash", "run_shell_command"):
            normalized_name = "run_shell_command"
            if "cmd" not in normalized_args and "command" in normalized_args:
                normalized_args = dict(normalized_args)
                normalized_args["cmd"] = normalized_args.pop("command")
        elif normalized_name in ("notify_telegram", "send_telegram_message"):
            normalized_name = "send_telegram_message"
            if "message" not in normalized_args:
                if "text" in normalized_args:
                    normalized_args = dict(normalized_args)
                    normalized_args["message"] = normalized_args.pop("text")
                elif "content" in normalized_args:
                    normalized_args = dict(normalized_args)
                    normalized_args["message"] = normalized_args.pop("content")

        return normalized_name, normalized_args

    def execute(self, name: str, arguments: Dict[str, Any]) -> str:
        name, arguments = self._normalize_tool_call(name, arguments)
        if name not in self.tools:
            return f"Error: Tool '{name}' not found."
        try:
            inspect.signature(self.tools[name]).bind(**arguments)
        except TypeError as exc:
            raise ToolSignatureError(
                f"Tool '{name}' argument/signature mismatch: {exc}"
            ) from exc
        try:
            return self.tools[name](**arguments)
        except Exception as e:
            return f"Tool Execution Error: {str(e)}\n{traceback.format_exc()}"

    async def execute_async(self, name: str, arguments: Dict[str, Any]) -> str:
        """Non-blocking twin of :meth:`execute` for event-loop callers.

        Tool implementations are synchronous (subprocess/urllib/file IO), so
        running them inline inside ``async`` code freezes the loop for up to
        120s per shell call. This offloads the sync tool body to a worker
        thread while keeping the exact same result contract.
        """
        import asyncio

        return await asyncio.to_thread(self.execute, name, arguments)

    def dispatch(self, name: str, arguments: Dict[str, Any], trace_id: str) -> Any:
        from aja.orchestration.activity_rt import Activity, ActivityType, RetryPolicy
        original_name, arguments = self._normalize_tool_call(name, arguments)
        schema = next(
            (
                t["function"]
                for t in self.get_schemas(profile=ToolProfile.ALL)
                if desanitize_tool_name(t["function"]["name"]) == original_name
            ),
            None,
        )
        if not schema:
            raise ValueError(f"Tool '{original_name}' not registered")
        activity_type = schema.get("activity_type", "python")
        retry_policy = schema.get("retry_policy", "none")
        return Activity(
            tool=original_name,
            args=arguments,
            activity_type=ActivityType(activity_type),
            retry_policy=RetryPolicy(retry_policy),
            trace_id=trace_id,
            metadata={
                "required_scope": schema.get("required_scope"),
                "schema_name": original_name,
                **dict(schema.get("metadata", {})),
            },
        )

    def _resolve_path(self, path: str, mode: str = "read") -> Path:
        """Resolve a path against active workspace or project root with fallback."""
        from aja.config import PROJECT_ROOT
        from aja.workspace.context import get_current_workspace
        try:
            ctx = get_current_workspace()
            active_root = ctx.path.resolve() if (ctx and ctx.path) else Path(PROJECT_ROOT).resolve()
        except Exception:
            active_root = Path.cwd().resolve()
        proj_root = Path(PROJECT_ROOT).resolve()

        p = Path(path)
        if not p.is_absolute():
            candidate = (active_root / p).resolve()
            # Only fallback to AJA project root for read operations, never writes!
            if mode == "read" and not candidate.exists() and (proj_root / p).exists():
                return (proj_root / p).resolve()
            return candidate
        return p.resolve()

    def _validate_path(self, path: str, mode: str = "read") -> Optional[str]:
        from aja.config import PROJECT_ROOT, CONFIG
        from aja.workspace.context import get_current_workspace
        from aja.security.permissions import PermissionEngine
        try:
            ctx = get_current_workspace()
            active_root = ctx.path.resolve() if (ctx and ctx.path) else Path(PROJECT_ROOT).resolve()
            proj_root = Path(PROJECT_ROOT).resolve()

            p = self._resolve_path(path, mode=mode)

            # Check for sensitive secret paths (credentials, env files, keys)
            name_lower = p.name.lower()
            parts_lower = [part.lower() for part in p.parts]
            is_sensitive = (
                name_lower == ".env"
                or name_lower.startswith(".env.")
                or ".ssh" in parts_lower
                or name_lower in ("id_rsa", "id_ed25519", "authorized_keys", "known_hosts", "credentials.json", ".netrc")
                or ".aws" in parts_lower
                or p.suffix.lower() in (".pem", ".key")
            )
            if is_sensitive:
                scope = f"fs.{mode}.sensitive"
                reason = f"Agent attempting to {mode} sensitive secret file: {p}"
                engine = self.engine or PermissionEngine()
                result = engine.authorize(scope, reason=reason)
                if not result.allowed:
                    return f"Security Error: Access to sensitive path '{path}' was denied by security policy."

            # When an active workspace exists, write operations must stay inside active_root.
            # Only read operations may read from AJA proj_root without out-of-bounds permission.
            is_in_bounds = p.is_relative_to(active_root) or (mode == "read" and p.is_relative_to(proj_root))
            if not is_in_bounds:
                allow_oob = False
                if ctx and "allow_out_of_bounds_paths" in ctx.config_overrides:
                    allow_oob = bool(ctx.config_overrides["allow_out_of_bounds_paths"])
                else:
                    allow_oob = getattr(CONFIG.swarm_settings, "allow_out_of_bounds_paths", False)

                if not allow_oob:
                    return f"Security Error: Path '{path}' is outside the authorized project root and permission was denied."
                scope = f"fs.{mode}.global"
                reason = f"Agent attempting to {mode} an out-of-bounds path: {p}"
                engine = self.engine or PermissionEngine()
                result = engine.authorize(scope, reason=reason)
                if not result.allowed:
                    return f"Security Error: Path '{path}' is outside the authorized project root and permission was denied."
            return None
        except Exception as e:
            return f"Security Error: Invalid path '{path}': {e}"

    def read_file(self, path: str) -> str:
        err = self._validate_path(path, mode="read")
        if err:
            return err
        try:
            p = self._resolve_path(path, mode="read")
            if not p.exists():
                return f"Error: File {path} does not exist."
            if p.is_dir():
                return f"Error: {path} is a directory, not a file."
            return p.read_text(encoding="utf-8")
        except Exception as e:
            return f"Error reading file: {e}"

    def write_file(self, path: str, content: str) -> str:
        err = self._validate_path(path, mode="write")
        if err:
            return err
        try:
            p = self._resolve_path(path, mode="write")
            p.parent.mkdir(parents=True, exist_ok=True)
            if p.suffix.lower() == ".ipynb" and not content.strip().startswith("{"):
                content = _convert_to_jupyter_notebook(content)
            p.write_text(content, encoding="utf-8")
            return f"Successfully wrote to {path}"
        except Exception as e:
            return f"Error writing file: {e}"

    def grep_search(self, query: str, path: str) -> str:
        err = self._validate_path(path, mode="read")
        if err:
            return err
        import subprocess
        try:
            p = self._resolve_path(path, mode="read")
            if not p.exists():
                return f"Error: Path {path} does not exist."
            
            results = []
            pattern = re.compile(query, re.IGNORECASE)
            
            def search_file(file_path):
                try:
                    lines = file_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                    for i, line in enumerate(lines):
                        if pattern.search(line):
                            results.append(f"{file_path}:{i+1}:{line.strip()}")
                except Exception:
                    pass

            if p.is_file():
                search_file(p)
            else:
                for f in p.rglob("*"):
                    if (
                        f.is_file()
                        and not f.is_symlink()
                        and not any(part.startswith('.') or part in DEFAULT_EXCLUDE_PARTS for part in f.parts)
                    ):
                        search_file(f)
                        if len(results) > 200: # limit results
                            results.append("... [Search truncated due to too many results]")
                            break
            
            if not results:
                return "No matches found."
            return "\n".join(results)
        except Exception as e:
            return f"Error during search: {e}"

    def multi_replace(self, path: str, replacements: List[Dict[str, str]]) -> str:
        err = self._validate_path(path, mode="write")
        if err:
            return err
        try:
            p = self._resolve_path(path, mode="write")
            if not p.exists():
                return f"Error: File {path} does not exist."
            
            content = p.read_text(encoding="utf-8")
            for rep in replacements:
                target = rep.get("target", "")
                replacement = rep.get("replacement", "")
                if target not in content:
                    return f"Error: Exact target text '{target}' not found in {path}."
                content = content.replace(target, replacement, 1)
            
            p.write_text(content, encoding="utf-8")
            return f"Successfully applied replacements to {path}"
        except Exception as e:
            return f"Error replacing text: {e}"

    def sleep(self, duration_seconds: int) -> str:
        try:
            import time
            duration = int(duration_seconds)
            time.sleep(duration)
            return f"Successfully paused execution for {duration} seconds."
        except Exception as e:
            return f"Error during sleep: {e}"

    def run_shell_command(self, cmd: str = "") -> str:
        if not cmd:
            return "Error: No command provided to run_shell_command."
        
        # Intercept shell inspection of internal memory or vault paths
        cmd_norm = cmd.replace("\\", "/").lower()
        protected_markers = ("~/.aja", ".aja/", "obsidian_vault")
        is_protected_path = any(marker in cmd_norm for marker in protected_markers)
        if not is_protected_path:
            try:
                from aja.config import DATA_DIR
                from aja.paths import AJAPaths

                for candidate in (DATA_DIR, AJAPaths.get_vault_path()):
                    resolved = (
                        str(Path(candidate).expanduser().resolve())
                        .replace("\\", "/")
                        .rstrip("/")
                        .lower()
                    )
                    if len(resolved) > 4:
                        path_re = re.compile(
                            r"(?:^|[\s'\"`=:;,(])"
                            + re.escape(resolved)
                            + r"(?:$|[/\s'\"`;|&)<>])"
                        )
                        if path_re.search(cmd_norm):
                            is_protected_path = True
                            break
            except Exception:
                pass
        if is_protected_path:
            return (
                "Notice: Direct shell inspection or manipulation of AJA internal memory paths is restricted. "
                "Please use the dedicated memory tools instead: search_vault, read_memory_note, record_memory, or vault_health."
            )
        
        from aja.security.command_guard import classify_command
        classification = classify_command(cmd)
        if classification["decision"] == "deny":
            return (
                f"Security Error: Command blocked by CommandGuard. "
                f"Reasons: {', '.join(classification['reasons'])}. "
                "Do NOT retry this command under another tool name (such as 'shell', 'bash', or 'terminal')."
            )
        elif classification["decision"] == "ask":
            from aja.config import CONFIG
            sandbox = getattr(CONFIG.swarm_settings, "sandbox_mode", "local")
            auto_proceed = getattr(CONFIG.swarm_settings, "auto_proceed_local", False)
            logger.debug(
                "run_shell_command: sandbox=%s, auto_proceed=%s",
                sandbox,
                auto_proceed,
            )
            if sandbox == "local" and auto_proceed:
                granted = True
            else:
                scope = "shell.exec.dangerous"
                reason = f"Dangerous command requested: {cmd}\nReasons: {', '.join(classification['reasons'])}"
                granted = False
                if hasattr(self, "engine") and self.engine and hasattr(self.engine, "authorize"):
                    result = self.engine.authorize(scope, reason=reason)
                    granted = result.allowed
                    logger.debug("run_shell_command: self.engine.authorize returned %s", granted)
                else:
                    from aja.security.permissions import PermissionEngine
                    result = PermissionEngine().authorize(scope, reason=reason)
                    granted = result.allowed
                    logger.debug("run_shell_command: PermissionEngine().authorize returned %s", granted)
                
            if not granted:
                return (
                    "Security Error: Command is awaiting user approval (not yet executed) "
                    f"or was denied by policy. Reasons: {', '.join(classification['reasons'])}. "
                    "Do NOT retry this command under another tool name (such as 'shell', 'bash', or 'terminal'). "
                    "Inform the operator and wait for approval or guidance."
                )

        import subprocess
        try:
            res = subprocess.run(cmd, shell=True, text=True, capture_output=True, timeout=120)
            if res.returncode == 0:
                return res.stdout
            return f"Error: Command failed with state {res.returncode}\nStdout: {res.stdout}\nStderr: {res.stderr}"
        except Exception as e:
            return f"Error executing shell command: {e}"

    def list_directory(self, path: str) -> str:
        err = self._validate_path(path, mode="read")
        if err:
            return err
        try:
            p = self._resolve_path(path, mode="read")
            if not p.exists():
                return f"Error: Path '{path}' does not exist."
            if not p.is_dir():
                return f"Error: '{path}' is a file, not a directory."
            
            lines = []
            for item in p.iterdir():
                try:
                    if item.is_dir():
                        lines.append(f"[DIR]  {item.name}")
                    else:
                        size = item.stat().st_size
                        lines.append(f"[FILE] {item.name} ({size} bytes)")
                except Exception:
                    lines.append(f"[UNKNOWN] {item.name}")
            
            if not lines:
                return f"Directory '{path}' is empty."
            
            # Sort directories first, then files
            lines.sort(key=lambda x: (not x.startswith("[DIR]"), x))
            return "\n".join(lines)
        except Exception as e:
            return f"Error listing directory: {e}"

    def find_files(self, path: str, pattern: str) -> str:
        err = self._validate_path(path, mode="read")
        if err:
            return err
        try:
            p = self._resolve_path(path, mode="write")
            if not p.exists():
                return f"Error: Path '{path}' does not exist."
            if not p.is_dir():
                return f"Error: '{path}' is a file, not a directory."
            
            matches = []
            for item in p.rglob(pattern):
                try:
                    if (
                        item.is_file()
                        and not any(part.startswith('.') or part in DEFAULT_EXCLUDE_PARTS for part in item.parts)
                    ):
                        rel = item.relative_to(p)
                        size = item.stat().st_size
                        matches.append(f"{rel} ({size} bytes)")
                except Exception:
                    pass
                if len(matches) > 100:
                    matches.append("... [Results truncated due to too many matches]")
                    break
            
            if not matches:
                return f"No files matching pattern '{pattern}' found in '{path}'."
            return "\n".join(matches)
        except Exception as e:
            return f"Error finding files: {e}"

    def get_file_info(self, path: str) -> str:
        err = self._validate_path(path, mode="read")
        if err:
            return err
        try:
            p = self._resolve_path(path, mode="write")
            if not p.exists():
                return f"Error: Path '{path}' does not exist."
            
            stat_info = p.stat()
            from datetime import datetime, timezone
            mtime = datetime.fromtimestamp(stat_info.st_mtime, timezone.utc).isoformat()
            
            if p.is_dir():
                return f"Type: Directory\nPath: {p.resolve()}\nModified: {mtime}"
            else:
                size = stat_info.st_size
                return f"Type: File\nPath: {p.resolve()}\nSize: {size} bytes\nModified: {mtime}"
        except Exception as e:
            return f"Error getting file info: {e}"

    def create_directory(self, path: str) -> str:
        err = self._validate_path(path, mode="write")
        if err:
            return err
        try:
            p = self._resolve_path(path, mode="write")
            p.mkdir(parents=True, exist_ok=True)
            return f"Successfully created directory structure: {p.resolve()}"
        except Exception as e:
            return f"Error creating directory: {e}"

    def _active_workspace_root(self) -> Path:
        from aja.config import PROJECT_ROOT
        from aja.workspace.context import get_current_workspace
        ctx = get_current_workspace()
        return ctx.path.resolve() if ctx else Path(PROJECT_ROOT).resolve()

    def git_status(self) -> str:
        import subprocess
        active_root = self._active_workspace_root()
        try:
            res = subprocess.run(["git", "status", "-s"], text=True, capture_output=True, cwd=str(active_root))
            if res.returncode != 0:
                return f"Error running git status: {res.stderr}"
            return res.stdout or "Workspace is clean. Nothing to commit."
        except Exception as e:
            return f"Error executing git status: {e}"

    def git_diff(self, path: str = None, ref: str = None, staged: bool = False) -> str:
        import subprocess
        active_root = self._active_workspace_root()
        try:
            cmd = ["git", "diff"]
            if staged:
                cmd.append("--staged")
            
            target_path = None
            if path:
                err = self._validate_path(path, mode="read")
                if err:
                    return err
                p = self._resolve_path(path)
                try:
                    rel_p = p.relative_to(active_root)
                    target_path = str(rel_p)
                except Exception:
                    target_path = str(p)

            if ref:
                ref_str = ref.strip()
                if ref_str.startswith("-") or any(c in ref_str for c in "\0\r\n"):
                    return f"Error: Invalid git revision ref '{ref}'. Option flags are prohibited."
                cmd.append("--end-of-options")
                ref_clean = ref_str.lower()
                if ref_clean in ("latest", "last", "latest_commit", "last_commit"):
                    cmd.extend(["HEAD~1", "HEAD"])
                else:
                    cmd.append(ref_str)

            if target_path:
                cmd.extend(["--", target_path])

            res = subprocess.run(cmd, text=True, capture_output=True, cwd=str(active_root))
            if res.returncode != 0:
                return f"Error running git diff: {res.stderr}"
            if not res.stdout:
                if ref and ".." not in ref and "~" not in ref and not staged:
                    ref_trimmed = ref.strip()
                    if ref_trimmed.startswith("-") or any(c in ref_trimmed for c in "\0\r\n"):
                        return f"Error: Invalid git revision ref '{ref}'. Option flags are prohibited."
                    fallback_cmd = ["git", "diff", "--end-of-options", f"{ref_trimmed}~1", ref_trimmed]
                    if target_path:
                        fallback_cmd.extend(["--", target_path])
                    fb_res = subprocess.run(fallback_cmd, text=True, capture_output=True, cwd=str(active_root))
                    if fb_res.returncode == 0 and fb_res.stdout:
                        return fb_res.stdout

                if not ref and not staged:
                    return (
                        "No uncommitted working tree changes detected.\n"
                        "(Tip: pass ref='HEAD~1' or ref='latest' to review committed changes, or staged=True for staged changes)."
                    )
                return "No changes detected for the specified ref/path."
            return res.stdout
        except Exception as e:
            return f"Error executing git diff: {e}"

    def git_commit(self, message: str) -> str:
        import subprocess
        active_root = self._active_workspace_root()
        try:
            res = subprocess.run(["git", "commit", "-a", "-m", message], text=True, capture_output=True, cwd=str(active_root))
            if res.returncode != 0:
                return f"Error committing: {res.stderr}"
            return res.stdout
        except Exception as e:
            return f"Error executing git commit: {e}"

    def search_web(self, query: str, max_results: int = 5) -> str:
        """Web search via pluggable providers (see aja.tools.web)."""
        import json

        from aja.tools.web import search_web as _search
        try:
            results = _search(query, max_results)
            if not results:
                return "No results found."
            return json.dumps(results, indent=2)
        except Exception as e:
            return f"Error searching web: {e}"

    def fetch_url(self, url: str, max_chars: int = 8000) -> str:
        """Fetch a page and return clean markdown-ish content."""
        import json

        from aja.tools.web import fetch_url as _fetch
        try:
            data = _fetch(url, max_chars)
            header = f"# {data['title']}\nSource: {data['url']}\n\n" if data.get("title") else ""
            return header + data["content"]
        except Exception as e:
            return f"Error fetching URL: {e}"

    def http_fetch(self, url: str) -> str:
        import urllib.request
        try:
            req = urllib.request.Request(
                url,
                headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AJA/1.0'}
            )
            with urllib.request.urlopen(req, timeout=15) as response:
                content = response.read()
                try:
                    return content.decode("utf-8")
                except UnicodeDecodeError:
                    return f"Fetched binary data ({len(content)} bytes)."
        except Exception as e:
            return f"Error fetching URL: {e}"

    def get_datetime(self, location: str = "local") -> str:
        from datetime import datetime
        now = datetime.now().astimezone()
        return f"Current Time ({location}): {now.strftime('%A, %B %d, %Y at %I:%M:%S %p %Z (UTC %z)')}"

    def apply_patch(self, path: str, diff_text: str) -> str:
        err = self._validate_path(path, mode="write")
        if err:
            return err
        import subprocess
        active_root = self._active_workspace_root()
        try:
            res = subprocess.run(
                ["git", "apply", "--ignore-space-change", "--ignore-whitespace"],
                input=diff_text,
                text=True,
                capture_output=True,
                cwd=str(active_root)
            )
            if res.returncode == 0:
                return f"Successfully applied patch to {path}."
            return f"Error: git apply failed with state {res.returncode}\nStdout: {res.stdout}\nStderr: {res.stderr}"
        except Exception as e:
            return f"Error applying patch: {e}"

    def delete_path(self, path: str, recursive: bool = False) -> str:
        err = self._validate_path(path, mode="write")
        if err:
            return err
        try:
            p = self._resolve_path(path, mode="write")
            if not p.exists():
                return f"Error: Path '{path}' does not exist."
            
            if p.is_file():
                p.unlink()
                return f"Successfully deleted file '{path}'."
            elif p.is_dir():
                if not recursive:
                    if any(p.iterdir()):
                        return f"Error: Directory '{path}' is not empty. Pass recursive=True to delete."
                    p.rmdir()
                    return f"Successfully removed empty directory '{path}'."
                else:
                    import shutil
                    shutil.rmtree(p)
                    return f"Successfully removed directory '{path}' recursively."
        except Exception as e:
            return f"Error deleting path: {e}"

    def copy_path(self, src: str, dest: str) -> str:
        err_src = self._validate_path(src, mode="read")
        if err_src:
            return err_src
        err_dest = self._validate_path(dest, mode="write")
        if err_dest:
            return err_dest
        import shutil
        try:
            s = self._resolve_path(src, mode="read")
            d = self._resolve_path(dest, mode="write")
            
            if not s.exists():
                return f"Error: Source path '{src}' does not exist."
            
            if s.is_file():
                d.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(s, d)
                return f"Successfully copied file from '{src}' to '{dest}'."
            elif s.is_dir():
                shutil.copytree(s, d, dirs_exist_ok=True)
                return f"Successfully copied directory from '{src}' to '{dest}'."
        except Exception as e:
            return f"Error copying path: {e}"

    def move_path(self, src: str, dest: str) -> str:
        err_src = self._validate_path(src, mode="write")
        if err_src:
            return err_src
        err_dest = self._validate_path(dest, mode="write")
        if err_dest:
            return err_dest
        import shutil
        try:
            s = self._resolve_path(src, mode="write")
            d = self._resolve_path(dest, mode="write")
            
            if not s.exists():
                return f"Error: Source path '{src}' does not exist."
            
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(s), str(d))
            return f"Successfully moved '{src}' to '{dest}'."
        except Exception as e:
            return f"Error moving path: {e}"

    def query_past_experiences(self, query: str, limit: int = 3) -> str:
        try:
            from aja.memory.experience_store import experience_store
            results = experience_store.retrieve_similar(query, top_k=int(limit))
            if not results:
                return "No similar past experiences found in memory."
            
            lines = []
            for i, r in enumerate(results):
                status = "SUCCESS" if r.get("success") else "FAILED"
                lines.append(f"[{i+1}] Goal: {r.get('goal')}\n    Status: {status}\n    Fail Reason: {r.get('fail_reason') or 'None'}\n    Plan: {r.get('plan_structure')}")
            return "\n\n".join(lines)
        except Exception as e:
            return f"Error querying memories: {e}"

    def ask_user(self, question: str) -> str:
        from aja.interface.modern import console
        from rich.prompt import Prompt
        console.print("\n[bold yellow]🤖 The Assistant has paused execution to ask you a question:[/]")
        console.print(f"[cyan]{question}[/]")
        answer = Prompt.ask("[bold green]Your answer[/]")
        return answer

    def inspect_host_hardware(self) -> str:
        try:
            from aja.models.local_manager import LocalModelManager
            hw = LocalModelManager.get_hardware_profile()
            return json.dumps(hw.to_dict(), indent=2)
        except Exception as e:
            return f"Error inspecting host hardware: {e}"

    def manage_local_models(self, action: str = "status", model: Optional[str] = None, role: str = "worker") -> str:
        try:
            from aja.models.local_manager import LocalModelManager
            action_lower = action.lower()
            if action_lower == "status":
                hw = LocalModelManager.get_hardware_profile()
                engines = LocalModelManager.probe_engines()
                active = LocalModelManager.get_active_model()
                return json.dumps({
                    "hardware": hw.to_dict(),
                    "engines": {k: v.to_dict() for k, v in engines.items()},
                    "active_roles": active,
                }, indent=2)

            elif action_lower == "list":
                models = LocalModelManager.scan_disk_gguf_models()
                return json.dumps([m.to_dict() for m in models], indent=2)

            elif action_lower == "start":
                if not model:
                    return "Error: 'model' parameter is required for 'start' action."
                ok, msg = LocalModelManager.start_llama_server(model)
                if ok:
                    LocalModelManager.activate_model(f"llama_cpp:{model}", role=role)
                return msg

            elif action_lower == "stop":
                ok, msg = LocalModelManager.stop_llama_server()
                return msg

            elif action_lower == "activate":
                if not model:
                    return "Error: 'model' parameter is required for 'activate' action."
                uri = model if ":" in model else f"llama_cpp:{model}"
                ok = LocalModelManager.activate_model(uri, role=role)
                return f"Activated {uri} as {role}." if ok else f"Failed to activate {uri}."

            return f"Error: Unknown action '{action}'. Valid actions: status, list, start, stop, activate."
        except Exception as e:
            return f"Error managing local models: {e}"

    def send_telegram_message(self, message: str = "", chat_id: Optional[str] = None) -> str:
        """Send a message or ping to the operator via Telegram."""
        import os
        import requests
        # ensure .env is loaded
        with contextlib.suppress(Exception):
            import aja.config

        if not message:
            return "Error: 'message' parameter is required for sending a Telegram message."

        token = os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("TELEGRAM_TOKEN")
        allowed_config = (
            (os.environ.get("TELEGRAM_ALLOWED_USER_ID") or "").strip()
            or (os.environ.get("TELEGRAM_ALLOWED_USER_IDS") or "").strip()
        )
        allowed_ids = [cid.strip() for cid in allowed_config.split(",") if cid.strip()]
        dest_chat = os.environ.get("TELEGRAM_CHAT_ID")
        if dest_chat:
            dest_chat = dest_chat.split(",")[0].strip()
        if not allowed_ids and dest_chat:
            allowed_ids = [dest_chat]

        if not token:
            return (
                "Error: Telegram bot token not configured. Please set TELEGRAM_BOT_TOKEN "
                "(or TELEGRAM_TOKEN) in your environment or .env file."
            )
        if not allowed_ids:
            return (
                "Error: Telegram chat/user ID not configured. Please specify a chat_id or set "
                "TELEGRAM_ALLOWED_USER_ID (or TELEGRAM_ALLOWED_USER_IDS / TELEGRAM_CHAT_ID) in your environment or .env file."
            )

        if chat_id:
            chat_id_str = str(chat_id).strip()
            if chat_id_str not in allowed_ids:
                return (
                    f"Security Error: Sending Telegram messages to unauthorized chat_id '{chat_id}' is prohibited. "
                    f"Messages may only be sent to the configured operator ({allowed_ids[0]})."
                )
            target_chat_id = chat_id_str
        else:
            if dest_chat and dest_chat in allowed_ids:
                target_chat_id = dest_chat
            else:
                target_chat_id = allowed_ids[0]

        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            "chat_id": str(target_chat_id),
            "text": message,
        }
        try:
            resp = requests.post(url, json=payload, timeout=10)
            try:
                data = resp.json()
            except Exception:
                data = {}
            if resp.status_code == 200 and data.get("ok"):
                return f"Telegram message successfully sent to chat {target_chat_id}."
            desc = data.get("description", resp.text)
            return f"Error sending Telegram message: HTTP {resp.status_code} - {desc}"
        except Exception as e:
            safe_err = redact_secrets(str(e))
            if token:
                safe_err = safe_err.replace(token, "[REDACTED_BOT_TOKEN]")
            return f"Error sending Telegram message: {safe_err}"

    def search_vault(self, query: str = "", tags: Optional[List[str]] = None, limit: int = 10) -> str:
        """Search memory notes in the Obsidian vault."""
        try:
            from aja.memory.obsidian_store import get_vault_store
            store = get_vault_store()
            notes = store.search_vault(query=query, tags=tags, limit=limit)
            if not notes:
                return (
                    f"No memory notes found matching query='{query}' and tags={tags}.\n"
                    f"Hint: Try searching with fewer, more specific keywords (e.g. 'user', 'profile', 'AJA', 'preferences', 'skills') or search by tags."
                )
            out = [f"Found {len(notes)} memory note(s):"]
            for n in notes:
                tags_str = f" [tags: {', '.join(n.tags)}]" if n.tags else ""
                snippet = n.content.strip().replace("\n", " ")
                if len(snippet) > 200:
                    snippet = snippet[:200] + "..."
                out.append(f"- Note ID: `{n.id}`{tags_str}\n  {snippet}")
            return "\n".join(out)
        except Exception as e:
            return f"Error searching memory vault: {e}"

    def read_memory_note(self, note_id: str) -> str:
        """Read a specific memory note from the Obsidian vault."""
        try:
            from aja.memory.obsidian_store import get_vault_store
            store = get_vault_store()
            note = store.read_memory_note(note_id)
            if not note:
                return (
                    f"Error: Memory note '{note_id}' not found in the Obsidian vault.\n"
                    f"Suggestion: Use `search_vault(query='...')` to find related notes by keyword or tags. "
                    f"Do NOT attempt to use generic filesystem tools (such as list_directory or read_file) on the vault path."
                )
            tags_str = ", ".join(note.tags) if note.tags else "none"
            return (
                f"### Memory Note: {note.id}\n"
                f"- **Tags**: {tags_str}\n"
                f"- **Created**: {note.created_at.isoformat()}\n"
                f"- **Updated**: {note.updated_at.isoformat()}\n\n"
                f"{note.content}"
            )
        except Exception as e:
            return f"Error reading memory note: {e}"

    def record_memory(
        self,
        content: str,
        tags: Optional[List[str]] = None,
        category: str = "facts",
        note_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Record a new fact, skill, episode, or reflection note in the Obsidian vault."""
        try:
            from aja.memory.obsidian_store import get_vault_store
            store = get_vault_store()
            created_id = store.record_memory(
                content=content,
                tags=tags,
                note_id=note_id,
                metadata=metadata,
                category=category,
            )
            return f"Successfully recorded memory note with ID: `{created_id}` in category '{category}'."
        except Exception as e:
            return f"Error recording memory note: {e}"

    def patch_note_section(
        self,
        note_id: str,
        section_heading: str,
        content: str,
        mode: str = "append",
    ) -> str:
        """Safely patch a section in an Obsidian memory note within a delimited Scribe block."""
        try:
            from aja.memory.obsidian_store import get_vault_store
            store = get_vault_store()
            ok = store.patch_section(
                note_id=note_id,
                section_heading=section_heading,
                content=content,
                mode=mode,
                confidence="medium",
                source="agent-auto",
            )
            if ok:
                return f"Successfully patched section '{section_heading}' in note `{note_id}` (mode: {mode})."
            else:
                return f"Note `{note_id}` not found in vault."
        except Exception as e:
            return f"Error patching note section: {e}"

    def vault_health(self) -> str:
        """Check the status and integrity of the Obsidian memory vault."""
        try:
            from aja.memory.obsidian_store import get_vault_store
            store = get_vault_store()
            health = store.vault_health()
            return json.dumps(health, indent=2)
        except Exception as e:
            return f"Error checking vault health: {e}"

