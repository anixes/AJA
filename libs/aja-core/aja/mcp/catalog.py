import json
import shutil
from pathlib import Path
from typing import Any, Dict

MCP_CATALOG: Dict[str, Dict[str, Any]] = {
    "filesystem": {
        "description": "Official local filesystem access server",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem"],
        "notes": "Append one or more allowed directory paths to 'args' in aja.json.",
    },
    "fetch": {
        "description": "Official web page fetch server (HTML to Markdown)",
        "command": "uvx",
        "args": ["mcp-server-fetch"],
        "notes": "Requires uv/uvx installed (pip install uv or astral.sh/uv).",
    },
    "git": {
        "description": "Official Git repository inspection server",
        "command": "uvx",
        "args": ["mcp-server-git"],
        "notes": "Requires uv/uvx; optionally append ['--repository', '/path/to/repo'] to 'args'.",
    },
    "playwright": {
        "description": "Microsoft Playwright browser automation server",
        "command": "npx",
        "args": ["-y", "@playwright/mcp@latest"],
        "notes": "Requires Node.js/npx; runs headless browser automation tools.",
    },
    "memory": {
        "description": "Official knowledge-graph memory store server",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-memory"],
        "env": {
            "MEMORY_FILE_PATH": "${MEMORY_FILE_PATH}",
        },
        "notes": "Export MEMORY_FILE_PATH to an absolute path outside node_modules (e.g. ~/.aja/memory.jsonl); requires Node.js/npx.",
    },
    "sqlite": {
        "description": "SQLite database access server (legacy/archived npm package)",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-sqlite"],
        "notes": "Append your SQLite database file path to 'args' in aja.json before enabling. Note: upstream @modelcontextprotocol/server-sqlite is archived.",
    },
    "postgres": {
        "description": "Postgres database access server (legacy/archived npm package)",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-postgres"],
        "notes": "Append your PostgreSQL connection URI (preferably via ${POSTGRES_URL}) to 'args' in aja.json. Note: upstream @modelcontextprotocol/server-postgres is archived.",
    },
    "github": {
        "description": "GitHub API integration server (legacy/archived npm package)",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-github"],
        "env": {
            "GITHUB_PERSONAL_ACCESS_TOKEN": "${GITHUB_PERSONAL_ACCESS_TOKEN}",
        },
        "notes": "Export GITHUB_PERSONAL_ACCESS_TOKEN in your environment or .env before launching AJA. Note: upstream npm package is archived; prefer GitHub's official MCP server if needed.",
    },
    "gdrive": {
        "description": "Google Drive file access server (legacy/archived npm package)",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-gdrive"],
        "notes": "Configure Google OAuth credentials according to @modelcontextprotocol/server-gdrive docs. Note: upstream npm package is archived.",
    },
}


def get_catalog() -> Dict[str, Dict[str, Any]]:
    return MCP_CATALOG


def check_dependencies(command: str) -> bool:
    if command in ("npx", "node"):
        return shutil.which("node") is not None
    if command in ("pip", "python"):
        return shutil.which("python") is not None or shutil.which("python3") is not None
    return shutil.which(command) is not None


def _get_config_path() -> Path:
    import aja.config

    return Path(aja.config.CONFIG_PATH)


def _load_config_json(config_path: Path) -> Dict[str, Any]:
    if config_path.exists():
        with config_path.open("r", encoding="utf-8") as f:
            loaded = json.load(f)
        if not isinstance(loaded, dict):
            raise ValueError(f"Expected a JSON object in {config_path}, got {type(loaded).__name__}.")
        return loaded
    return {}


def _write_config_json(config_path: Path, data: Dict[str, Any]) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with config_path.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=4)


def install_mcp_server(server_name: str) -> bool:
    server_name = server_name.lower()
    if server_name not in MCP_CATALOG:
        raise ValueError(f"MCP server '{server_name}' not found in catalog.")

    config = MCP_CATALOG[server_name]
    cmd = config["command"]

    if not check_dependencies(cmd):
        dep = "Node.js (node/npm/npx)" if cmd == "npx" else cmd
        raise RuntimeError(f"Missing dependency for installing '{server_name}': {dep}")

    config_path = _get_config_path()
    data = _load_config_json(config_path)

    if "mcp_servers" not in data or not isinstance(data["mcp_servers"], list):
        data["mcp_servers"] = []

    existing = next((s for s in data["mcp_servers"] if s.get("server_id") == server_name), None)
    if existing:
        existing["command"] = cmd
        base_args = list(config["args"])
        existing_args = existing.get("args")
        if (
            isinstance(existing_args, list)
            and len(existing_args) >= len(base_args)
            and existing_args[: len(base_args)] == base_args
        ):
            # Preserve user-appended args (e.g., SQLite DB path or Postgres URI)
            pass
        else:
            existing["args"] = base_args
        existing["enabled"] = True
        existing.setdefault("permission_scope", f"mcp.{server_name}")
        if config.get("env") and not existing.get("env"):
            existing["env"] = dict(config["env"])
    else:
        entry: Dict[str, Any] = {
            "server_id": server_name,
            "transport": "stdio",
            "enabled": True,
            "command": cmd,
            "args": list(config["args"]),
            "permission_scope": f"mcp.{server_name}",
        }
        if config.get("env"):
            entry["env"] = dict(config["env"])
        data["mcp_servers"].append(entry)

    _write_config_json(config_path, data)
    return True


def remove_mcp_server(server_id: str) -> bool:
    """Remove an MCP server entry from the resolved ``CONFIG_PATH`` (``aja.json``)."""
    target = (server_id or "").strip().lower()
    if not target:
        return False

    config_path = _get_config_path()
    if not config_path.exists():
        return False

    data = _load_config_json(config_path)
    servers = data.get("mcp_servers")
    if not isinstance(servers, list):
        return False

    filtered = [s for s in servers if str(s.get("server_id", "")).lower() != target]
    if len(filtered) == len(servers):
        return False

    data["mcp_servers"] = filtered
    _write_config_json(config_path, data)
    return True
