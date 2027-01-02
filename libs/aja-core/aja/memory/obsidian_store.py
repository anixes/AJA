"""
Obsidian VaultStore for long-term memory in AJA.

This module provides a persistent, file-based memory store compatible with Obsidian vaults.
It supports atomic writes via file locking, YAML frontmatter for metadata, secret redaction,
and efficient search capabilities over markdown notes.
"""

import logging
import os
import re
import yaml
import hashlib
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple, Union
from datetime import datetime
from dataclasses import dataclass, field
from filelock import FileLock, Timeout as FileLockTimeout

from aja.paths import AJAPaths
from aja.utils.redact import redact_secrets
import contextlib

logger = logging.getLogger(__name__)

_STOP_WORDS = frozenset({
    "a", "an", "the", "and", "or", "but", "if", "is", "are", "was", "were",
    "be", "been", "being", "have", "has", "had", "do", "does", "did",
    "to", "of", "in", "for", "on", "with", "at", "by", "from", "up", "about",
    "into", "over", "after", "who", "what", "where", "when", "why", "how",
    "all", "any", "both", "each", "few", "more", "most", "other", "some", "such",
    "no", "nor", "not", "only", "own", "same", "so", "than", "too", "very",
    "can", "will", "just", "should", "now", "me", "my", "myself", "we", "our",
    "ours", "ourselves", "you", "your", "yours", "yourself", "yourselves",
    "he", "him", "his", "himself", "she", "her", "hers", "herself", "it",
    "its", "itself", "they", "them", "their", "theirs", "themselves", "this", "that"
})


@dataclass
class MemoryNote:
    """Represents a single memory note in the Obsidian vault."""
    
    id: str
    content: str
    tags: List[str] = field(default_factory=list)
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)
    metadata: Dict[str, Any] = field(default_factory=dict)
    
    def to_yaml_frontmatter(self) -> str:
        """Convert the note's metadata to YAML frontmatter string."""
        frontmatter_data = {
            "id": self.id,
            "tags": self.tags,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            **self.metadata
        }
        return yaml.dump(frontmatter_data, default_flow_style=False, sort_keys=False)
    
    @classmethod
    def from_file(cls, file_path: Path, strict: bool = True) -> "MemoryNote":
        """Load a MemoryNote from a markdown file with YAML frontmatter."""
        if not file_path.exists():
            raise FileNotFoundError(f"Memory note not found: {file_path}")
        
        content = file_path.read_text(encoding="utf-8")
        
        # Parse YAML frontmatter
        frontmatter_match = re.match(r'^---\r?\n(.*?)\r?\n---\r?\n(.*)$', content, re.DOTALL)
        if not frontmatter_match:
            if strict:
                raise ValueError(f"Invalid markdown format: missing YAML frontmatter in {file_path}")
            mtime = datetime.fromtimestamp(file_path.stat().st_mtime)
            return cls(
                id=file_path.stem,
                content=content.strip(),
                tags=[],
                created_at=mtime,
                updated_at=mtime,
                metadata={"file_name": file_path.name, "user_note": True}
            )
        
        frontmatter_str = frontmatter_match.group(1)
        body_content = frontmatter_match.group(2).strip()
        
        try:
            frontmatter_data = yaml.safe_load(frontmatter_str) or {}
        except yaml.YAMLError as e:
            raise ValueError(f"Invalid YAML frontmatter in {file_path}: {e}") from e
        
        # Extract fields with defaults
        note_id = frontmatter_data.get("id", "")
        tags = frontmatter_data.get("tags", [])
        created_at_str = frontmatter_data.get("created_at", datetime.now().isoformat())
        updated_at_str = frontmatter_data.get("updated_at", datetime.now().isoformat())
        
        # Separate known fields from additional metadata
        known_fields = {"id", "tags", "created_at", "updated_at"}
        metadata = {k: v for k, v in frontmatter_data.items() if k not in known_fields}
        
        try:
            created_at = datetime.fromisoformat(created_at_str)
            updated_at = datetime.fromisoformat(updated_at_str)
            if created_at.tzinfo is not None:
                created_at = created_at.astimezone().replace(tzinfo=None)
            if updated_at.tzinfo is not None:
                updated_at = updated_at.astimezone().replace(tzinfo=None)
        except (ValueError, TypeError):
            created_at = datetime.now()
            updated_at = datetime.now()
        
        return cls(
            id=note_id,
            content=body_content,
            tags=tags if isinstance(tags, list) else [],
            created_at=created_at,
            updated_at=updated_at,
            metadata=metadata
        )


def _redact_value(value: Any) -> Any:
    """Recursively redact secrets in strings inside metadata/tags structures."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {k: _redact_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)
    return value


def _redact_note(note: MemoryNote) -> MemoryNote:
    """Return a copy of MemoryNote with secrets redacted at read/export boundaries."""
    return MemoryNote(
        id=note.id,
        content=redact_secrets(note.content),
        tags=[str(_redact_value(t)) for t in note.tags],
        created_at=note.created_at,
        updated_at=note.updated_at,
        metadata=_redact_value(note.metadata),
    )


class ObsidianVaultStore:
    """
    A production-grade Obsidian-compatible vault store for long-term memory.
    
    Features:
    - Atomic file writes using file locks
    - YAML frontmatter for structured metadata
    - Secret redaction before storage
    - Efficient search across all notes
    - Health checks and maintenance utilities
    """
    
    VAULT_SUBDIR = "obsidian_vault"
    LOCK_TIMEOUT = 5.0  # seconds
    
    def __init__(
        self,
        vault_path: Optional[Union[str, Path]] = None,
        namespace: Optional[str] = None,
        default_author: str = "aja",
    ):
        """
        Initialize the Obsidian VaultStore.
        
        Args:
            vault_path: Optional custom path for the vault. If None, delegates to
                        AJAPaths.get_vault_path() (AJA_VAULT_PATH > OBSIDIAN_VAULT_PATH > config > default).
            namespace: Optional subfolder namespace for AJA memories (e.g. 'AJA').
            default_author: Default author identity for written notes (e.g. 'aja', 'antigravity').
        """
        self._default_author = default_author
        if vault_path is not None:
            self._vault_path = Path(vault_path)
            self._namespace = namespace
        else:
            self._vault_path = AJAPaths.get_vault_path().expanduser()
            self._namespace = namespace or os.environ.get("AJA_VAULT_NAMESPACE")
        
        self._vault_path.mkdir(parents=True, exist_ok=True)

        # Base directory for AJA memory subcategories
        base_dir = (self._vault_path / self._namespace) if self._namespace else self._vault_path
        base_dir.mkdir(parents=True, exist_ok=True)
        for subcat in ["episodes", "facts", "skills", "missions", "reflections"]:
            (base_dir / subcat).mkdir(parents=True, exist_ok=True)
            
        # In-memory index cache for fast O(1) ID-to-Path lookups
        self._id_to_path_cache: Dict[str, Path] = {}
        self._entity_registry = None

    @property
    def entity_registry(self):
        """Return canonical EntityRegistry instance for the vault (lazily initialized)."""
        if self._entity_registry is None:
            from aja.memory.entity_registry import EntityRegistry
            self._entity_registry = EntityRegistry(self._vault_path)
        return self._entity_registry

    def _is_excluded_path(self, md_file: Path) -> bool:
        """Return True if md_file is a lock file or lives under a dot/excluded dir inside the vault."""
        if md_file.name.endswith(".lock"):
            return True
        from aja.memory.vault_indexer import _EXCLUDED_DIRS_LOWER
        try:
            rel_parts = md_file.resolve().relative_to(self._vault_path.resolve()).parts
        except (OSError, ValueError):
            rel_parts = md_file.parts
        return any(part.startswith(".") or part.lower() in _EXCLUDED_DIRS_LOWER for part in rel_parts)

    def _rebuild_index_cache(self) -> None:
        """Scan all markdown files in the vault to populate note ID-to-Path and stem-to-Path cache."""
        cache: Dict[str, Path] = {}
        for md_file in self._vault_path.rglob("*.md"):
            if self._is_excluded_path(md_file):
                continue
            # Map file stem (original and normalized)
            cache[md_file.stem] = md_file
            safe_stem = re.sub(r'[^\w\-]', '_', md_file.stem)
            cache[safe_stem] = md_file
            # Read frontmatter ID if present
            try:
                content = md_file.read_text(encoding="utf-8", errors="ignore")
                fm_match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", content, re.DOTALL)
                if fm_match:
                    try:
                        fm_data = yaml.safe_load(fm_match.group(1)) or {}
                        if isinstance(fm_data, dict) and "id" in fm_data:
                            note_id_val = str(fm_data["id"])
                            cache[note_id_val] = md_file
                            cache[re.sub(r'[^\w\-]', '_', note_id_val)] = md_file
                    except Exception:
                        pass
            except Exception:
                pass
        self._id_to_path_cache = cache
    
    def get_vault_path(self) -> Path:
        """
        Get the absolute path to the Obsidian vault directory.
        
        Returns:
            Path object pointing to the vault root directory.
        """
        return self._vault_path.resolve()
    
    def get_memory_root(self) -> Path:
        """Get the base path where AJA writes its memory notes."""
        if self._namespace:
            return (self._vault_path / self._namespace).resolve()
        return self._vault_path.resolve()
    
    def _get_note_path(
        self,
        note_id: str,
        category: Optional[str] = None,
        target_folder: Optional[Union[str, Path]] = None,
    ) -> Path:
        """
        Convert a note ID to its corresponding file path within the vault.
        
        Supports two-tier resolution:
        1. Fast cache lookup (maps frontmatter 'id' and file stem)
        2. Direct filename search
        3. Index rebuild on miss (handles notes with distinct YAML IDs or renames)
        """
        safe_id = re.sub(r'[^\w\-]', '_', note_id)

        # 1. Check cache first (re-validate containment and exclusion)
        vault_root = self._vault_path.resolve()
        for key in (note_id, safe_id):
            if key in self._id_to_path_cache:
                p = self._id_to_path_cache[key]
                try:
                    resolved = p.resolve()
                except OSError:
                    self._id_to_path_cache.pop(key, None)
                    continue
                if p.exists() and resolved.is_relative_to(vault_root) and not self._is_excluded_path(resolved):
                    return p
                self._id_to_path_cache.pop(key, None)

        # 2. Check if already exists in any subfolder by direct filename
        for existing in self._vault_path.rglob(f"{safe_id}.md"):
            if self._is_excluded_path(existing):
                continue
            try:
                if not existing.resolve().is_relative_to(vault_root):
                    continue
            except OSError:
                continue
            self._id_to_path_cache[note_id] = existing
            self._id_to_path_cache[safe_id] = existing
            return existing

        # 3. Cache miss: scan/rebuild index to resolve YAML frontmatter ID
        self._rebuild_index_cache()
        for key in (note_id, safe_id):
            if key in self._id_to_path_cache:
                p = self._id_to_path_cache[key]
                try:
                    resolved = p.resolve()
                except OSError:
                    continue
                if p.exists() and resolved.is_relative_to(vault_root) and not self._is_excluded_path(resolved):
                    return p

        # 4. Target creation path for new notes (containment-checked)
        vault_root = self._vault_path.resolve()
        if target_folder:
            target_dir = (vault_root / target_folder).resolve()
        elif category and any(category.startswith(prefix) for prefix in ("Inbox", "Knowledge", "Agents", "Projects")):
            target_dir = (vault_root / category).resolve()
        else:
            base_dir = (vault_root / self._namespace) if self._namespace else vault_root
            target_dir = (base_dir / (category if category else "facts")).resolve()

        if not target_dir.is_relative_to(vault_root):
            raise ValueError(f"Path escapes Obsidian vault root: {target_dir}")
        from aja.memory.vault_indexer import _EXCLUDED_DIRS_LOWER
        rel_target_parts = target_dir.relative_to(vault_root).parts
        if any(
            part.startswith(".") or part.lower() in _EXCLUDED_DIRS_LOWER
            for part in rel_target_parts
        ):
            raise ValueError(
                f"Cannot create note inside excluded/secret directory: {target_dir}"
            )

        target_dir.mkdir(parents=True, exist_ok=True)
        return target_dir / f"{safe_id}.md"
    
    def _acquire_lock(self, file_path: Path) -> FileLock:
        """
        Acquire an exclusive lock on a file for atomic operations.
        
        Args:
            file_path: Path to the file being locked.
            
        Returns:
            FileLock instance that has been acquired.
            
        Raises:
            FileLockTimeout: If the lock cannot be acquired within timeout period.
        """
        locks_dir = self._vault_path / ".locks"
        locks_dir.mkdir(parents=True, exist_ok=True)
        path_digest = hashlib.sha256(
            os.path.normcase(str(file_path.resolve())).encode("utf-8")
        ).hexdigest()[:24]
        lock_path = locks_dir / f"{path_digest}.lock"
        lock = FileLock(str(lock_path), timeout=self.LOCK_TIMEOUT)
        lock.acquire()
        return lock
    
    @staticmethod
    def _atomic_write_text(file_path: Path, content: str) -> None:
        import tempfile

        file_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".note.", suffix=".tmp", dir=str(file_path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
            os.replace(tmp_name, file_path)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise

    def _release_lock(self, lock: FileLock) -> None:
        """
        Release a previously acquired file lock.
        
        Args:
            lock: The FileLock instance to release.
        """
        # Lock may already be released
        with contextlib.suppress(Exception):
            lock.release()
    
    def record_memory(
        self,
        content: str,
        tags: Optional[List[str]] = None,
        note_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        category: str = "facts",
        author: Optional[str] = None,
        status: str = "draft",
        confidence: Optional[float] = None,
        target_folder: Optional[Union[str, Path]] = None,
    ) -> str:
        """
        Record a new memory note in the vault adhering to the Universal Multi-Agent PKB schema.
        
        Secrets are automatically redacted before storage.
        
        Args:
            content: The main text content of the memory note.
            tags: Optional list of tags for categorization.
            note_id: Optional specific ID for the note. If None, generates one.
            metadata: Optional additional metadata dictionary.
            category: Subfolder category (default: 'facts').
            author: Author identifier ('aja', 'antigravity', 'triad', 'human').
            status: Knowledge lifecycle status ('draft', 'verified', 'deprecated').
            confidence: Optional agent confidence score (0.0 to 1.0).
            target_folder: Optional explicit directory under vault root for the note.
            
        Returns:
            The unique ID of the created note.
            
        Raises:
            OSError: If unable to write to the vault directory.
            FileLockTimeout: If unable to acquire file lock.
        """
        if tags is None:
            tags = []
        if metadata is None:
            metadata = {}
        
        # Apply Multi-Agent PKB schema metadata defaults
        actual_author = author or metadata.get("author") or getattr(self, "_default_author", "aja")
        metadata.setdefault("author", actual_author)
        metadata.setdefault("status", status)
        metadata.setdefault("type", category)
        if confidence is not None:
            metadata.setdefault("confidence", confidence)
        
        # Generate ID if not provided
        if note_id is None:
            timestamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
            hash_input = f"{content}{timestamp}".encode('utf-8')
            note_hash = hashlib.sha256(hash_input).hexdigest()[:12]
            note_id = f"mem_{timestamp}_{note_hash}"
        
        # Redact secrets from content, tags, and metadata
        redacted_content = redact_secrets(content)
        redacted_tags = [str(_redact_value(t)) for t in tags]
        redacted_metadata = _redact_value(metadata)
        
        # Create the note object
        now = datetime.now()
        note = MemoryNote(
            id=note_id,
            content=redacted_content,
            tags=redacted_tags,
            created_at=now,
            updated_at=now,
            metadata=redacted_metadata
        )
        
        # Write atomically with file lock
        file_path = self._get_note_path(note_id, category=category, target_folder=target_folder)
        lock = None
        
        try:
            lock = self._acquire_lock(file_path)
            
            # Build full markdown content
            frontmatter = note.to_yaml_frontmatter()
            full_content = f"---\n{frontmatter}---\n\n{note.content}\n"
            
            # Write atomically via temp file + replace
            self._atomic_write_text(file_path, full_content)
            
            # Keep index cache in sync
            self._id_to_path_cache[note_id] = file_path
            self._id_to_path_cache[re.sub(r'[^\w\-]', '_', note_id)] = file_path
            self._id_to_path_cache[file_path.stem] = file_path
            
        finally:
            if lock is not None:
                self._release_lock(lock)
        
        return note_id

    def promote_draft(
        self,
        note_id: str,
        target_category: str = "Facts",
        verified_by: str = "human",
    ) -> Optional[Path]:
        """
        Promote a staged draft note into the canonical Knowledge layer.
        
        Updates frontmatter status to 'verified', stamps verified_by and updated_at,
        and moves the file into Knowledge/<target_category>/.
        """
        existing_path = self._get_note_path(note_id)
        if not existing_path.exists():
            return None
            
        note = self.read_memory_note(note_id)
        if not note:
            return None
            
        # Update metadata
        note.metadata["status"] = "verified"
        note.metadata["verified_by"] = verified_by
        note.updated_at = datetime.now()
        
        # New target location in Knowledge/
        target_dir = self._vault_path / "Knowledge" / target_category
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = target_dir / existing_path.name
        
        lock_src = None
        lock_dst = None
        try:
            lock_src = self._acquire_lock(existing_path)
            lock_dst = self._acquire_lock(target_path) if target_path != existing_path else None
            
            frontmatter = note.to_yaml_frontmatter()
            full_content = f"---\n{frontmatter}---\n\n{note.content}\n"
            target_path.write_text(full_content, encoding="utf-8")
            
            if target_path != existing_path:
                with contextlib.suppress(Exception):
                    existing_path.unlink()

            # Update cache with new location
            self._id_to_path_cache[note_id] = target_path
            self._id_to_path_cache[re.sub(r'[^\w\-]', '_', note_id)] = target_path
            self._id_to_path_cache[target_path.stem] = target_path
        finally:
            if lock_dst:
                self._release_lock(lock_dst)
            if lock_src:
                self._release_lock(lock_src)
                
        return target_path
    
    def _read_memory_note_raw(self, note_id: str) -> Optional[MemoryNote]:
        """Internal unredacted read used by update_memory_note to avoid mutating benign text."""
        file_path = self._get_note_path(note_id)
        if not file_path.exists():
            return None
        try:
            return MemoryNote.from_file(file_path)
        except (FileNotFoundError, ValueError):
            return None

    def read_memory_note(self, note_id: str) -> Optional[MemoryNote]:
        """
        Read a specific memory note by its ID with boundary secret redaction.
        
        Args:
            note_id: The unique identifier of the note to read.
            
        Returns:
            MemoryNote object if found, None otherwise.
        """
        raw_note = self._read_memory_note_raw(note_id)
        if raw_note is None:
            return None
        return _redact_note(raw_note)
    
    def update_memory_note(
        self,
        note_id: str,
        content: Optional[str] = None,
        tags: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None
    ) -> bool:
        """
        Update an existing memory note.
        
        Args:
            note_id: The ID of the note to update.
            content: New content (if None, keeps existing).
            tags: New tags (if None, keeps existing).
            metadata: Additional metadata to merge (if None, keeps existing).
            
        Returns:
            True if update succeeded, False if note not found.
        """
        existing_note = self._read_memory_note_raw(note_id)
        if existing_note is None:
            return False
        
        # Apply updates (redact secrets across content, tags, and metadata)
        if content is not None:
            existing_note.content = redact_secrets(content)
        if tags is not None:
            existing_note.tags = [str(_redact_value(t)) for t in tags]
        if metadata is not None:
            existing_note.metadata.update(_redact_value(metadata))
        
        existing_note.updated_at = datetime.now()
        
        # Write atomically
        file_path = self._get_note_path(note_id)
        lock = None
        
        try:
            lock = self._acquire_lock(file_path)
            
            frontmatter = existing_note.to_yaml_frontmatter()
            full_content = f"---\n{frontmatter}---\n\n{existing_note.content}\n"
            
            self._atomic_write_text(file_path, full_content)
            
        finally:
            if lock is not None:
                self._release_lock(lock)
        
        return True

    def patch_section(
        self,
        note_id: str,
        section_heading: str,
        content: str,
        mode: str = "append",
        confidence: str = "medium",
        source: str = "agent-auto",
    ) -> bool:
        """
        Safely patch a designated section within a memory note using delimited Scribe blocks.
        
        Guarantees (Triad Architecture Mandate):
        - Human-authored text outside the scribe block is never modified or reverted.
        - Agent additions live strictly within %% scribe:begin ... %% and %% scribe:end %%.
        - Writes are atomic via temp-file + replace.
        - Cache is kept in sync.
        
        Args:
            note_id: Target note ID or filename stem.
            section_heading: Markdown header under which to patch (e.g. 'Recent Activity', 'Decisions').
            content: Markdown content to write.
            mode: 'append' to add to existing block, 'replace' to replace existing block.
            confidence: Confidence rating ('low', 'medium', 'high'). Defaults to 'medium'.
            source: Source identifier (e.g. 'agent-auto', 'human').
            
        Returns:
            True if patch succeeded, False if note does not exist.
        """
        file_path = self._get_note_path(note_id)
        if not file_path.exists():
            return False

        lock = None
        try:
            lock = self._acquire_lock(file_path)
            raw_text = file_path.read_text(encoding="utf-8")
            
            now_iso = datetime.now().isoformat()
            header_clean = section_heading.lstrip("#").strip()
            block_content = redact_secrets(content.strip())
            
            scribe_block = (
                f"%% scribe:begin {{\"source\": \"{source}\", \"confidence\": \"{confidence}\", \"updated_at\": \"{now_iso}\"}} %%\n"
                f"{block_content}\n"
                f"%% scribe:end %%"
            )
            
            # Match heading e.g. ## Recent Activity
            heading_pattern = re.compile(rf'^(#+\s+{re.escape(header_clean)})\s*$', re.MULTILINE | re.IGNORECASE)
            heading_match = heading_pattern.search(raw_text)
            
            if not heading_match:
                # Append heading and block at end of note
                new_text = raw_text.rstrip() + f"\n\n## {header_clean}\n\n{scribe_block}\n"
            else:
                h_end = heading_match.end()
                
                # Find end of this section (start of next heading or EOF)
                next_heading = re.search(r'^#+\s+', raw_text[h_end:], re.MULTILINE)
                section_end = h_end + next_heading.start() if next_heading else len(raw_text)
                section_body = raw_text[h_end:section_end]
                
                # Look for existing scribe block within this section
                block_regex = re.compile(r'%% scribe:begin.*?%%(.*?)%% scribe:end %%', re.DOTALL)
                existing_block = block_regex.search(section_body)
                
                if existing_block:
                    if mode == "append":
                        existing_inner = existing_block.group(1).rstrip()
                        updated_inner = existing_inner + "\n" + block_content
                        updated_block = (
                            f"%% scribe:begin {{\"source\": \"{source}\", \"confidence\": \"{confidence}\", \"updated_at\": \"{now_iso}\"}} %%\n"
                            f"{updated_inner.strip()}\n"
                            f"%% scribe:end %%"
                        )
                        new_body = section_body[:existing_block.start()] + updated_block + section_body[existing_block.end():]
                    else: # replace
                        new_body = section_body[:existing_block.start()] + scribe_block + section_body[existing_block.end():]
                else:
                    new_body = section_body.rstrip() + f"\n\n{scribe_block}\n\n"
                    
                new_text = raw_text[:h_end] + new_body + raw_text[section_end:]
            
            # Atomic write
            tmp_path = file_path.with_suffix(f".tmp_{os.getpid()}")
            tmp_path.write_text(new_text, encoding="utf-8")
            os.replace(tmp_path, file_path)
            
            # Update cache
            self._id_to_path_cache[note_id] = file_path
            self._id_to_path_cache[file_path.stem] = file_path
            return True
        finally:
            if lock is not None:
                self._release_lock(lock)
    
    def delete_memory_note(self, note_id: str) -> bool:
        """
        Delete a memory note from the vault.
        
        Args:
            note_id: The ID of the note to delete.
            
        Returns:
            True if deletion succeeded, False if note not found.
        """
        file_path = self._get_note_path(note_id)
        
        if not file_path.exists():
            return False
        
        lock = None
        try:
            lock = self._acquire_lock(file_path)
            file_path.unlink(missing_ok=True)
        finally:
            if lock is not None:
                self._release_lock(lock)
        
        # Evict from index cache
        self._id_to_path_cache.pop(note_id, None)
        self._id_to_path_cache.pop(re.sub(r'[^\w\-]', '_', note_id), None)
        self._id_to_path_cache.pop(file_path.stem, None)

        # Remove hashed lock file under .locks/ and any legacy sidecar .md.lock
        path_digest = hashlib.sha256(
            os.path.normcase(str(file_path.resolve())).encode("utf-8")
        ).hexdigest()[:24]
        lock_path = self._vault_path / ".locks" / f"{path_digest}.lock"
        legacy_lock_path = file_path.with_suffix(file_path.suffix + ".lock")
        for candidate_lock in (lock_path, legacy_lock_path):
            try:
                if candidate_lock.exists():
                    candidate_lock.unlink(missing_ok=True)
            except OSError:
                pass
        
        return True
    
    def search_vault(
        self,
        query: str,
        tags: Optional[List[str]] = None,
        limit: int = 50,
        semantic: bool = True,
    ) -> List[MemoryNote]:
        """
        Search through all memory notes in the vault using multi-tier relevance scoring.
        
        Performs token matching and field expansion across content, tags, note ID,
        title metadata, and filename stems.
        
        Args:
            query: Search term or keywords to look for.
            tags: Optional list of tags to filter results.
            limit: Maximum number of results to return.
            
        Returns:
            List of matching MemoryNote objects, sorted by relevance score descending,
            then updated_at descending.
        """
        if not query and not tags:
            return []
        
        query_clean = query.strip() if query else ""
        query_lower = query_clean.lower()
        tag_set = {t.lower() for t in tags} if tags else set()
        
        raw_tokens = re.findall(r'[\w\-]+', query_lower)
        sig_tokens = [t for t in raw_tokens if len(t) >= 2 and t not in _STOP_WORDS][:10]
        if not sig_tokens and raw_tokens:
            sig_tokens = [t for t in raw_tokens if len(t) >= 2][:10]
        
        # Hybrid Semantic Enhancement via BGE-M3 (Triad 0.7/0.2/0.1 weighting)
        vector_hits: Dict[str, float] = {}
        if query_clean and semantic:
            try:
                from aja.embeddings.service import get_embedding_service
                from aja.memory.vector import MultimodalVectorMemory
                from aja.memory.manager import get_memory_manager, list_tables_defensive

                mgr = get_memory_manager()
                if "vault_multimodal_memory" in list_tables_defensive(mgr.db):
                    mm = MultimodalVectorMemory(db=mgr.db)
                    tbl = mm.db.open_table(mm.table_name)
                    row_count = tbl.count_rows() if hasattr(tbl, "count_rows") else len(tbl)
                    if row_count > 0:
                        emb_svc = get_embedding_service(model_name="bge-m3")
                        q_vec = emb_svc.embed_query(query_clean)
                        # Search up to limit * 3 candidates
                        v_results = mm.search_column(
                            query_vector=q_vec,
                            vector_column_name="bge_vector",
                            limit=min(limit * 3, 100),
                        )
                        for v in v_results:
                            p = v.get("file_path", "")
                            if p:
                                # Distance to similarity (0 to 1)
                                dist = v.get("score", 1.0)
                                sim = max(0.0, 1.0 - (dist / 2.0))
                                stem_key = Path(p).stem.lower()
                                vector_hits[stem_key] = max(vector_hits.get(stem_key, 0.0), sim)
                                vector_hits[p.lower()] = max(vector_hits.get(p.lower(), 0.0), sim)
            except Exception as exc:
                logger.warning("Vault semantic vector search failed; falling back to lexical: %s", exc)

        scored_results: List[Tuple[float, datetime, MemoryNote]] = []

        # Iterate through all markdown files in vault (including subcategories)
        for md_file in self._vault_path.rglob("*.md"):
            if self._is_excluded_path(md_file):
                continue
            try:
                try:
                    rel_parts = md_file.resolve().relative_to(self._vault_path.resolve()).parts
                except (OSError, ValueError):
                    rel_parts = md_file.parts
                is_cat = any(sub in rel_parts for sub in ("episodes", "facts", "skills", "missions", "reflections"))
                note = MemoryNote.from_file(md_file, strict=is_cat)
                
                # Check tag filter if explicitly supplied
                if tag_set:
                    note_tags_lower = {t.lower() for t in note.tags}
                    if not tag_set.intersection(note_tags_lower):
                        continue
                
                if not query_clean:
                    # Tag-only search: baseline score 1
                    scored_results.append((1.0, note.updated_at, note))
                    continue
                
                lexical_score = 0
                stem = md_file.stem.lower()
                title = str(note.metadata.get("title", "")).lower()
                tags_str = " ".join(t.lower() for t in note.tags)
                content_lower = note.content.lower()
                id_lower = note.id.lower()
                rel_path_str = str(md_file.relative_to(self._vault_path)).replace("\\", "/").lower()
                
                # Tier 1: Exact full-phrase match
                if query_lower in tags_str or query_lower in id_lower or query_lower in title or query_lower in stem:
                    lexical_score += 60
                elif query_lower in content_lower:
                    lexical_score += 35
                
                # Tier 2: Token match across fields
                matches_all = True
                for t in sig_tokens:
                    token_hit = False
                    if t in tags_str:
                        lexical_score += 15
                        token_hit = True
                    if t in id_lower or t in title or t in stem:
                        lexical_score += 12
                        token_hit = True
                    if t in content_lower:
                        lexical_score += 3
                        token_hit = True
                        
                    if not token_hit:
                        matches_all = False
                
                # AND boost: bonus if all significant tokens match somewhere in the note
                if sig_tokens and matches_all and len(sig_tokens) > 1:
                    lexical_score += 25
                
                # Vector component:
                v_sim = vector_hits.get(stem, vector_hits.get(rel_path_str, 0.0))
                # Normalize lexical monotonically to (0, 1) without early clipping
                # so strong title/tag/id matches never tie with casual body hits.
                norm_lex = (lexical_score / (lexical_score + 40.0)) if lexical_score > 0 else 0.0
                tag_match = 1.0 if (tag_set and tag_set.intersection({t.lower() for t in note.tags})) else 0.0

                # Triad Hybrid Formula: 0.7 * Vector + 0.2 * Lexical + 0.1 * Tag
                hybrid_score = (0.7 * v_sim * 100.0) + (0.2 * norm_lex * 100.0) + (0.1 * tag_match * 100.0)
                
                # If neither vector nor lexical matched, skip
                if lexical_score == 0 and v_sim < 0.25:
                    continue

                scored_results.append((hybrid_score, note.updated_at, note))
                    
            except (ValueError, FileNotFoundError):
                # Skip malformed notes
                continue
        
        # Sort by relevance score descending, then updated_at descending
        scored_results.sort(key=lambda x: (x[0], x[1]), reverse=True)
        
        return [_redact_note(note) for _, _, note in scored_results[:limit]]
    
    def list_all_notes(self, limit: int = 1000) -> List[MemoryNote]:
        """
        List all memory notes in the vault.
        
        Args:
            limit: Maximum number of notes to return.
            
        Returns:
            List of all MemoryNote objects, sorted by creation date descending.
        """
        results: List[MemoryNote] = []
        
        for md_file in self._vault_path.rglob("*.md"):
            if self._is_excluded_path(md_file):
                continue
            try:
                try:
                    rel_parts = md_file.resolve().relative_to(self._vault_path.resolve()).parts
                except (OSError, ValueError):
                    rel_parts = md_file.parts
                is_cat = any(sub in rel_parts for sub in ("episodes", "facts", "skills", "missions", "reflections"))
                note = MemoryNote.from_file(md_file, strict=is_cat)
                results.append(note)
            except (ValueError, FileNotFoundError):
                continue
        
        results.sort(key=lambda n: n.created_at, reverse=True)
        return [_redact_note(n) for n in results[:limit]]
    
    def vault_health(self) -> Dict[str, Any]:
        """
        Perform a health check on the vault.
        
        Checks for:
        - Directory existence and permissions
        - Number of valid notes
        - Number of corrupted/unreadable notes
        - Total size of vault
        - Presence of stale lock files
        
        Returns:
            Dictionary containing health metrics and status information.
        """
        health_report: Dict[str, Any] = {
            "status": "healthy",
            "vault_path": str(self._vault_path),
            "exists": self._vault_path.exists(),
            "total_notes": 0,
            "valid_notes": 0,
            "corrupted_notes": 0,
            "stale_lock_files": 0,
            "total_size_bytes": 0,
            "issues": []
        }
        
        if not self._vault_path.exists():
            health_report["status"] = "unhealthy"
            health_report["issues"].append("Vault directory does not exist")
            return health_report
        
        if not self._vault_path.is_dir():
            health_report["status"] = "unhealthy"
            health_report["issues"].append("Vault path is not a directory")
            return health_report
        
        # Count notes and check validity (ignore excluded/dot directories)
        md_files = [f for f in self._vault_path.rglob("*.md") if not self._is_excluded_path(f)]
        health_report["total_notes"] = len(md_files)
        category_counts: Dict[str, int] = {}
        base_dir = (self._vault_path / self._namespace) if self._namespace else self._vault_path
        for sub in ("episodes", "facts", "skills", "missions", "reflections"):
            cat_p = base_dir / sub
            category_counts[sub] = (
                len([f for f in cat_p.glob("*.md") if not self._is_excluded_path(f)])
                if cat_p.exists()
                else 0
            )
        health_report["categories"] = category_counts
        
        for md_file in md_files:
            try:
                try:
                    rel_parts = md_file.relative_to(self._vault_path).parts
                except ValueError:
                    rel_parts = md_file.parts
                is_cat = any(sub in rel_parts for sub in ("episodes", "facts", "skills", "missions", "reflections"))
                MemoryNote.from_file(md_file, strict=is_cat)
                health_report["valid_notes"] += 1
            except (ValueError, FileNotFoundError):
                health_report["corrupted_notes"] += 1
                health_report["issues"].append(f"Corrupted note: {md_file.name}")
        
        # Calculate total size
        for md_file in md_files:
            with contextlib.suppress(OSError):
                health_report["total_size_bytes"] += md_file.stat().st_size
        
        # Check for stale lock files (legacy *.md.lock outside dot dirs,
        # plus aged internal .locks/*.lock files exceeding stale threshold).
        legacy_lock_files = [
            f
            for f in self._vault_path.rglob("*.md.lock")
            if not any(part.startswith(".") for part in f.relative_to(self._vault_path).parts)
        ]
        stale_internal_locks: List[Path] = []
        locks_dir = self._vault_path / ".locks"
        if locks_dir.is_dir():
            stale_cutoff = datetime.now().timestamp() - 3600.0
            for lf in locks_dir.glob("*.lock"):
                with contextlib.suppress(OSError):
                    if lf.stat().st_mtime < stale_cutoff:
                        stale_internal_locks.append(lf)
        total_stale = len(legacy_lock_files) + len(stale_internal_locks)
        health_report["stale_lock_files"] = total_stale
        if total_stale:
            health_report["issues"].append(f"Found {total_stale} stale lock file(s)")
        
        # Determine overall status
        if health_report["corrupted_notes"] > 0 or health_report["stale_lock_files"] > 0:
            health_report["status"] = "degraded"
        
        return health_report
    
    def cleanup_stale_locks(self) -> int:
        """
        Remove stale lock files from the vault.
        
        Returns:
            Number of lock files removed.
        """
        removed_count = 0
        for lock_file in self._vault_path.rglob("*.md.lock"):
            try:
                lock_file.unlink(missing_ok=True)
                removed_count += 1
            except OSError:
                continue
        return removed_count
    
    def export_vault_summary(self) -> str:
        """
        Generate a human-readable summary of the vault contents.
        
        Returns:
            String containing formatted summary of all notes.
        """
        notes = self.list_all_notes(limit=100)
        lines = [f"Obsidian Vault Summary ({len(notes)} notes shown)", "=" * 40]
        
        for note in notes:
            safe_tags = [str(_redact_value(t)) for t in note.tags]
            tags_str = ", ".join(safe_tags) if safe_tags else "no tags"
            safe_content = redact_secrets(note.content)
            preview = safe_content[:100].replace("\n", " ")
            if len(safe_content) > 100:
                preview += "..."
            lines.append(f"\nID: {note.id}")
            lines.append(f"Tags: {tags_str}")
            lines.append(f"Created: {note.created_at.strftime('%Y-%m-%d %H:%M')}")
            lines.append(f"Updated: {note.updated_at.strftime('%Y-%m-%d %H:%M')}")
            lines.append(f"Preview: {preview}")
        
        return "\n".join(lines)

    def ensure_bridge_structure(self) -> None:
        """Create canonical hub notes and links in the Obsidian vault."""
        base_dir = (self._vault_path / self._namespace) if self._namespace else self._vault_path
        base_dir.mkdir(parents=True, exist_ok=True)
        hub_file = base_dir / "AJA_Memory_Vault.md"
        if not hub_file.exists():
            content = """---
id: aja_memory_vault
tags:
  - hub
  - index
  - aja
---

# 🧠 AJA Cognitive Memory Hub

Welcome to the long-term associative memory vault for **AJA**.

## 🗺️ Category Hubs (Maps of Content)
- [[facts]] — Persistent facts, user preferences, environment configurations.
- [[episodes]] — Execution history, past task outcomes, and logs.
- [[skills]] — Reusable procedural skills and verified workflows.
- [[missions]] — Current and historical mission objectives.
- [[reflections]] — Self-critiques, failure analyses, and learned principles.

---
*Open Graph View (Ctrl+G) to explore associative memory connections.*
"""
            hub_file.write_text(content, encoding="utf-8")

        for cat, desc in [
            ("facts", "Knowledge, environmental settings, and operator preferences."),
            ("episodes", "Past execution sessions and interaction history."),
            ("skills", "Procedural coding skills and step-by-step capabilities."),
            ("missions", "High-level objectives and tracking."),
            ("reflections", "Post-mortems, critique, and lessons learned."),
        ]:
            cat_dir = base_dir / cat
            cat_dir.mkdir(parents=True, exist_ok=True)
            cat_note = cat_dir / f"{cat}.md"
            if not cat_note.exists():
                cat_note.write_text(f"""---
id: {cat}
tags:
  - hub
  - {cat}
---

# 📂 {cat.capitalize()} Hub

{desc}

Back to: [[AJA_Memory_Vault]]
""", encoding="utf-8")



_default_vault_store: Optional[ObsidianVaultStore] = None


def get_vault_store() -> ObsidianVaultStore:
    """Return the global ObsidianVaultStore singleton."""
    global _default_vault_store
    if _default_vault_store is None:
        _default_vault_store = ObsidianVaultStore()
    return _default_vault_store
