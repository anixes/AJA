"""
EntityRegistry for AJA's Obsidian memory vault.

This module provides a canonical entity model and registry for managing entities
within an Obsidian vault, including resolution, registration, validation of wikilinks,
and export capabilities.
"""

import json
import os
import re
import tempfile
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set


@dataclass
class Entity:
    """Canonical entity model for the AJA memory vault."""

    id: str
    name: str
    category: str
    aliases: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    confidence: str = "medium"
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Convert entity to dictionary for JSON serialization."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Entity":
        """Create an Entity instance from a dictionary."""
        return cls(
            id=data.get("id", ""),
            name=data.get("name", ""),
            category=data.get("category", ""),
            aliases=data.get("aliases", []),
            tags=data.get("tags", []),
            created_at=data.get("created_at", ""),
            updated_at=data.get("updated_at", ""),
            confidence=data.get("confidence", "medium"),
            metadata=data.get("metadata", {}),
        )


class EntityRegistry:
    """
    Registry for managing entities in an Obsidian vault.

    Entities are stored in 'Knowledge/Entities.json' within the vault path.
    The registry supports case-insensitive resolution by name or alias,
    atomic persistence, and wikilink validation.
    """

    _ENTITIES_FILENAME = "Entities.json"
    _KNOWLEDGE_DIR = "Knowledge"

    def __init__(self, vault_path: Path) -> None:
        """
        Initialize the EntityRegistry with a vault path.

        Args:
            vault_path: Root path of the Obsidian vault.

        Raises:
            ValueError: If vault_path is not a valid directory path.
        """
        if not isinstance(vault_path, Path):
            raise TypeError(f"vault_path must be a Path object, got {type(vault_path)}")

        self._vault_path = vault_path
        self._knowledge_dir = vault_path / self._KNOWLEDGE_DIR
        self._entities_file = self._knowledge_dir / self._ENTITIES_FILENAME

        # Ensure directory exists
        self._ensure_directory()

        # Load existing entities
        self._entities: Dict[str, Entity] = {}
        self._load_entities()

    def _ensure_directory(self) -> None:
        """Ensure the Knowledge directory exists."""
        try:
            self._knowledge_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise RuntimeError(f"Failed to create directory {self._knowledge_dir}: {e}") from e

    def _load_entities(self) -> None:
        """Load entities from the JSON file into memory."""
        if not self._entities_file.exists():
            self._entities = {}
            return

        try:
            with open(self._entities_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid JSON in entities file {self._entities_file}: {e}") from e
        except OSError as e:
            raise RuntimeError(f"Failed to read entities file {self._entities_file}: {e}") from e

        if not isinstance(data, list):
            raise ValueError(f"Expected a list of entities in {self._entities_file}, got {type(data)}")

        self._entities = {}
        for item in data:
            if not isinstance(item, dict):
                continue
            try:
                entity = Entity.from_dict(item)
                if entity.id:
                    self._entities[entity.id] = entity
            except Exception:
                # Skip malformed entries
                continue

    def _save_entities(self) -> None:
        """Persist entities to JSON using atomic temp-file write."""
        entities_list = [entity.to_dict() for entity in self._entities.values()]

        try:
            # Write to a temporary file first
            fd, tmp_path = tempfile.mkstemp(
                dir=str(self._knowledge_dir),
                prefix=".entities_",
                suffix=".json.tmp",
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(entities_list, f, indent=2, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
            except Exception:
                # Clean up temp file on error
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise

            # Atomic replace
            os.replace(tmp_path, str(self._entities_file))
        except OSError as e:
            raise RuntimeError(f"Failed to save entities to {self._entities_file}: {e}") from e

    def resolve_entity(self, name_or_alias: str) -> Optional[Entity]:
        """
        Resolve an entity by name or alias (case-insensitive exact match).

        Args:
            name_or_alias: The name or alias to search for.

        Returns:
            The matching Entity if found, otherwise None.
        """
        if not name_or_alias or not isinstance(name_or_alias, str):
            return None

        target_lower = name_or_alias.lower().strip()

        for entity in self._entities.values():
            # Check primary name
            if entity.name.lower().strip() == target_lower:
                return entity
            # Check aliases
            for alias in entity.aliases:
                if alias.lower().strip() == target_lower:
                    return entity

        return None

    def register_entity(
        self,
        name: str,
        category: str,
        aliases: Optional[List[str]] = None,
        tags: Optional[List[str]] = None,
        confidence: str = "medium",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Entity:
        """
        Create or update an entity and persist to JSON.

        If an entity with the same name (case-insensitive) already exists, it will be updated.
        Otherwise, a new entity is created with a generated ID.

        Args:
            name: The canonical name of the entity.
            category: The category/type of the entity.
            aliases: Optional list of alternative names.
            tags: Optional list of tags.
            confidence: Confidence level ('low', 'medium', 'high'). Defaults to 'medium'.
            metadata: Optional additional metadata dictionary.

        Returns:
            The registered or updated Entity.

        Raises:
            ValueError: If name or category is empty.
        """
        if not name or not isinstance(name, str) or not name.strip():
            raise ValueError("Entity name cannot be empty.")
        if not category or not isinstance(category, str) or not category.strip():
            raise ValueError("Entity category cannot be empty.")

        name = name.strip()
        category = category.strip()
        aliases = aliases or []
        tags = tags or []
        metadata = metadata or {}

        # Normalize aliases and tags
        normalized_aliases = [a.strip() for a in aliases if a and a.strip()]
        normalized_tags = [t.strip() for t in tags if t and t.strip()]

        # Try to find existing entity by name (case-insensitive)
        existing_entity = self.resolve_entity(name)

        now_iso = datetime.now(timezone.utc).isoformat()

        if existing_entity:
            # Update existing entity
            existing_entity.category = category
            existing_entity.aliases = normalized_aliases
            existing_entity.tags = normalized_tags
            existing_entity.confidence = confidence
            existing_entity.metadata = metadata
            existing_entity.updated_at = now_iso
            entity = existing_entity
        else:
            # Create new entity with a deterministic-ish ID based on name
            entity_id = self._generate_id(name)
            entity = Entity(
                id=entity_id,
                name=name,
                category=category,
                aliases=normalized_aliases,
                tags=normalized_tags,
                created_at=now_iso,
                updated_at=now_iso,
                confidence=confidence,
                metadata=metadata,
            )
            self._entities[entity_id] = entity

        # Persist changes
        self._save_entities()

        return entity

    def _generate_id(self, name: str) -> str:
        """
        Generate a unique ID for an entity based on its name.

        Uses a simple hash-like approach to create a stable ID.

        Args:
            name: The entity name.

        Returns:
            A string ID suitable for use as a key.
        """
        # Simple slug-based ID generation
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        if not slug:
            slug = "entity"

        # Add timestamp component to ensure uniqueness if collision occurs
        base_id = slug
        counter = 1
        while base_id in self._entities:
            base_id = f"{slug}-{counter}"
            counter += 1

        return base_id

    def validate_wikilinks(
        self,
        text: str,
        vault_existing_ids: Optional[Set[str]] = None,
    ) -> Dict[str, bool]:
        """
        Find all [[wikilinks]] in text and check if they exist in the registry or vault.

        Args:
            text: The markdown/text content containing wikilinks.
            vault_existing_ids: Optional set of existing note IDs/names in the vault.

        Returns:
            A dictionary mapping each wikilink target to a boolean indicating validity.
        """
        if not text or not isinstance(text, str):
            return {}

        # Regex to capture [[link]] and [[link|display]] forms
        pattern = r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]"
        matches = re.findall(pattern, text)

        result: Dict[str, bool] = {}
        vault_ids_lower = {v.lower().strip() for v in vault_existing_ids} if vault_existing_ids else set()

        for link_target in matches:
            clean_target = link_target.strip()
            if not clean_target:
                continue

            # Check if this link resolves via entity registry
            entity = self.resolve_entity(clean_target)
            if entity:
                result[clean_target] = True
                continue

            # Check against vault existing IDs
            if clean_target.lower() in vault_ids_lower:
                result[clean_target] = True
                continue

            # Also check if any entity's name or alias matches case-insensitively
            # (resolve_entity already does this, so if we're here, it didn't match)
            result[clean_target] = False

        return result

    def list_entities(
        self,
        category: Optional[str] = None,
        tag: Optional[str] = None,
    ) -> List[Entity]:
        """
        List entities, optionally filtered by category and/or tag.

        Args:
            category: If provided, only return entities with this category (case-insensitive).
            tag: If provided, only return entities that have this tag (case-insensitive).

        Returns:
            A list of matching Entity objects.
        """
        entities = list(self._entities.values())

        if category:
            category_lower = category.lower().strip()
            entities = [e for e in entities if e.category.lower().strip() == category_lower]

        if tag:
            tag_lower = tag.lower().strip()
            entities = [
                e for e in entities
                if any(t.lower().strip() == tag_lower for t in e.tags)
            ]

        return entities

    def export_summary(self) -> str:
        """
        Export a human-readable summary of all registered entities.

        Returns:
            A formatted string summarizing the entity registry contents.
        """
        if not self._entities:
            return "No entities registered."

        lines: List[str] = []
        lines.append(f"Entity Registry Summary ({len(self._entities)} entities)")
        lines.append("=" * 50)

        # Group by category
        categories: Dict[str, List[Entity]] = {}
        for entity in self._entities.values():
            cat = entity.category or "Uncategorized"
            categories.setdefault(cat, []).append(entity)

        for cat_name in sorted(categories.keys()):
            entities_in_cat = categories[cat_name]
            lines.append(f"\nCategory: {cat_name} ({len(entities_in_cat)} entities)")
            lines.append("-" * 30)
            for entity in sorted(entities_in_cat, key=lambda e: e.name.lower()):
                alias_str = ", ".join(entity.aliases) if entity.aliases else "none"
                tag_str = ", ".join(entity.tags) if entity.tags else "none"
                lines.append(f"  • {entity.name} (ID: {entity.id})")
                lines.append(f"    Aliases: {alias_str}")
                lines.append(f"    Tags: {tag_str}")
                lines.append(f"    Confidence: {entity.confidence}")
                lines.append(f"    Created: {entity.created_at}")
                lines.append(f"    Updated: {entity.updated_at}")

        return "\n".join(lines)

    @property
    def entity_count(self) -> int:
        """Return the total number of registered entities."""
        return len(self._entities)

    @property
    def vault_path(self) -> Path:
        """Return the vault path associated with this registry."""
        return self._vault_path

    @property
    def entities_file_path(self) -> Path:
        """Return the path to the entities JSON file."""
        return self._entities_file
