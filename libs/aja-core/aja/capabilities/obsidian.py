import os
import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional
from .base import Capability, CapabilityResult

class ObsidianCapability(Capability):
    """
    Capability to interact with a local Obsidian Vault for long-term knowledge storage.
    Supports YAML frontmatter and structured mission archiving.
    """
    def __init__(self, vault_path: Optional[str] = None):
        super().__init__()
        self.name = "obsidian"
        self.description = "Read, write, and search notes in a local Obsidian Vault with graph metadata."
        self.vault_path = vault_path or os.environ.get("AJA_VAULT_PATH") or os.environ.get("OBSIDIAN_VAULT_PATH")

    def _is_excluded_path(self, path: Path) -> bool:
        if path.name.endswith(".lock"):
            return True
        from aja.memory.vault_indexer import _EXCLUDED_DIRS_LOWER
        vault_root = Path(self.vault_path).resolve()
        try:
            rel_parts = path.resolve().relative_to(vault_root).parts
        except (OSError, ValueError):
            rel_parts = path.parts
        return any(part.startswith(".") or part.lower() in _EXCLUDED_DIRS_LOWER for part in rel_parts)

    def _get_note_path(self, note_name: str) -> Path:
        if not self.vault_path:
            raise ValueError("AJA_VAULT_PATH / OBSIDIAN_VAULT_PATH not set.")
        # Ensure name doesn't have .md twice and stays within vault_path
        clean_name = note_name.replace(".md", "")
        vault_root = Path(self.vault_path).resolve()
        candidate = (vault_root / f"{clean_name}.md").resolve()
        if not candidate.is_relative_to(vault_root):
            raise ValueError(f"Note path escapes Obsidian vault: {note_name!r}")
        if self._is_excluded_path(candidate):
            raise ValueError(f"Note path is inside an excluded/secret directory: {note_name!r}")
        return candidate

    def _apply_template(self, content: str, tags: List[str] = None) -> str:
        """Adds YAML frontmatter for Obsidian Graph View."""
        from aja.utils.redact import redact_secrets

        default_tags = ["agent", "long-term-memory"]
        if tags:
            default_tags.extend(redact_secrets(str(t)) for t in tags)
        
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        header = "---\n"
        header += f"created: {now}\n"
        header += f"tags: [{', '.join(default_tags)}]\n"
        header += "source: agent-orchestrator\n"
        header += "---\n\n"
        return header + redact_secrets(content)

    async def execute(self, action: str, **kwargs) -> CapabilityResult:
        if not self.vault_path:
            return CapabilityResult(success=False, output="Error: Obsidian Vault path not configured. Set AJA_VAULT_PATH or OBSIDIAN_VAULT_PATH.")

        from aja.utils.redact import redact_secrets

        try:
            if action == "write_note":
                name = kwargs.get("name")
                content = kwargs.get("content", "")
                tags = kwargs.get("tags", [])
                
                formatted_content = self._apply_template(content, tags)
                path = self._get_note_path(name)
                path.parent.mkdir(parents=True, exist_ok=True)
                
                with open(path, "w", encoding="utf-8") as f:
                    f.write(formatted_content)
                return CapabilityResult(success=True, output=f"Agent: Note '{name}' archived to vault.")

            elif action == "append_to_note":
                name = kwargs.get("name")
                content = redact_secrets(kwargs.get("content", ""))
                path = self._get_note_path(name)
                
                if not path.exists():
                    # Create with template if new
                    return await self.execute("write_note", name=name, content=content)
                
                with open(path, "a", encoding="utf-8") as f:
                    timestamp = datetime.datetime.now().strftime("%H:%M:%S")
                    f.write(f"\n\n### [{timestamp}] Log Entry\n{content}")
                return CapabilityResult(success=True, output=f"Agent: Appended entry to '{name}'.")

            elif action == "list_notes":
                notes = [
                    n for n in Path(self.vault_path).rglob("*.md")
                    if not self._is_excluded_path(n)
                ]
                note_names = sorted(n.stem for n in notes)
                return CapabilityResult(success=True, output=note_names)

            elif action == "read_note":
                name = kwargs.get("name")
                path = self._get_note_path(name)
                if not path.exists():
                    return CapabilityResult(success=False, output=f"Note '{name}' not found.")
                with open(path, "r", encoding="utf-8") as f:
                    return CapabilityResult(success=True, output=redact_secrets(f.read()))

            return CapabilityResult(success=False, output=f"Unknown action: {action}")
        except Exception as e:
            return CapabilityResult(success=False, output=f"Obsidian Error: {str(e)}")

    def get_description(self) -> str:
        return "Manage long-term readable knowledge in Obsidian."
