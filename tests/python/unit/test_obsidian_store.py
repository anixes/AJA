"""
Unit tests for ObsidianVaultStore and MemoryNote.

Tests cover:
- MemoryNote serialization/deserialization
- ObsidianVaultStore initialization, CRUD operations, search, health checks, and cleanup
"""

import os
import re
import yaml
import pytest
from pathlib import Path
from datetime import datetime, timedelta
from unittest.mock import patch, MagicMock

# Import the modules under test
from aja.memory.obsidian_store import MemoryNote, ObsidianVaultStore


class TestMemoryNote:
    """Tests for the MemoryNote dataclass."""

    def test_to_yaml_frontmatter_basic(self):
        """Test basic YAML frontmatter generation."""
        note = MemoryNote(
            id="test_note_1",
            content="Hello World",
            tags=["tag1", "tag2"],
            created_at=datetime(2023, 1, 1, 12, 0, 0),
            updated_at=datetime(2023, 1, 2, 12, 0, 0),
            metadata={"source": "unit_test"}
        )
        
        yaml_str = note.to_yaml_frontmatter()
        
        # Verify it's valid YAML
        parsed = yaml.safe_load(yaml_str)
        assert parsed["id"] == "test_note_1"
        assert parsed["tags"] == ["tag1", "tag2"]
        assert parsed["created_at"] == "2023-01-01T12:00:00"
        assert parsed["updated_at"] == "2023-01-02T12:00:00"
        assert parsed["source"] == "unit_test"

    def test_to_yaml_frontmatter_empty_tags_and_metadata(self):
        """Test YAML frontmatter with empty tags and metadata."""
        note = MemoryNote(
            id="empty_meta",
            content="Content only",
            tags=[],
            created_at=datetime.now(),
            updated_at=datetime.now(),
            metadata={}
        )
        
        yaml_str = note.to_yaml_frontmatter()
        parsed = yaml.safe_load(yaml_str)
        
        assert parsed["id"] == "empty_meta"
        assert parsed["tags"] == []
        assert "source" not in parsed  # No extra metadata keys

    def test_from_file_valid(self, tmp_path: Path):
        """Test loading a valid memory note from file."""
        note_id = "valid_note"
        content = "This is the body content."
        tags = ["important", "memory"]
        created = datetime(2023, 5, 1, 10, 0, 0)
        updated = datetime(2023, 5, 2, 11, 0, 0)
        metadata = {"category": "facts", "priority": "high"}
        
        frontmatter_data = {
            "id": note_id,
            "tags": tags,
            "created_at": created.isoformat(),
            "updated_at": updated.isoformat(),
            **metadata
        }
        
        yaml_str = yaml.dump(frontmatter_data, default_flow_style=False, sort_keys=False)
        full_content = f"---\n{yaml_str}---\n\n{content}\n"
        
        file_path = tmp_path / "note.md"
        file_path.write_text(full_content, encoding="utf-8")
        
        loaded_note = MemoryNote.from_file(file_path)
        
        assert loaded_note.id == note_id
        assert loaded_note.content == content
        assert loaded_note.tags == tags
        assert loaded_note.created_at == created
        assert loaded_note.updated_at == updated
        assert loaded_note.metadata.get("category") == "facts"
        assert loaded_note.metadata.get("priority") == "high"

    def test_from_file_missing_frontmatter(self, tmp_path: Path):
        """Test that missing YAML frontmatter raises ValueError."""
        file_path = tmp_path / "no_frontmatter.md"
        file_path.write_text("Just some text without frontmatter.", encoding="utf-8")
        
        with pytest.raises(ValueError, match="missing YAML frontmatter"):
            MemoryNote.from_file(file_path)

    def test_from_file_invalid_yaml(self, tmp_path: Path):
        """Test that invalid YAML in frontmatter raises ValueError."""
        file_path = tmp_path / "invalid_yaml.md"
        # Create malformed YAML (e.g., unclosed quote or bad structure)
        content = "---\nid: \"unclosed\n---\nBody"
        file_path.write_text(content, encoding="utf-8")
        
        with pytest.raises(ValueError, match="Invalid YAML frontmatter"):
            MemoryNote.from_file(file_path)

    def test_from_file_nonexistent(self, tmp_path: Path):
        """Test FileNotFoundError when path doesn't exist."""
        file_path = tmp_path / "does_not_exist.md"
        
        with pytest.raises(FileNotFoundError):
            MemoryNote.from_file(file_path)

    def test_from_file_defaults_for_missing_fields(self, tmp_path: Path):
        """Test that missing fields in frontmatter get sensible defaults."""
        # Minimal frontmatter with just ID
        frontmatter_data = {"id": "minimal"}
        yaml_str = yaml.dump(frontmatter_data, default_flow_style=False)
        full_content = f"---\n{yaml_str}---\n\nBody content"
        
        file_path = tmp_path / "minimal.md"
        file_path.write_text(full_content, encoding="utf-8")
        
        note = MemoryNote.from_file(file_path)
        
        assert note.id == "minimal"
        assert note.content == "Body content"
        assert isinstance(note.tags, list)
        assert len(note.tags) == 0
        assert isinstance(note.created_at, datetime)
        assert isinstance(note.updated_at, datetime)
        assert isinstance(note.metadata, dict)


class TestObsidianVaultStoreInit:
    """Tests for ObsidianVaultStore initialization."""

    def test_init_creates_subdirectories(self, tmp_path: Path):
        """Test that all expected subcategory directories are created."""
        vault_path = tmp_path / "vault"
        ObsidianVaultStore(vault_path=vault_path)
        
        expected_dirs = ["episodes", "facts", "skills", "missions", "reflections"]
        for dir_name in expected_dirs:
            dir_path = vault_path / dir_name
            assert dir_path.exists(), f"Directory '{dir_name}' was not created"
            assert dir_path.is_dir(), f"'{dir_name}' is not a directory"

    def test_init_with_env_var(self, tmp_path: Path):
        """Test initialization using OBSIDIAN_VAULT_PATH environment variable."""
        env_vault = tmp_path / "env_vault"
        with patch.dict(os.environ, {"OBSIDIAN_VAULT_PATH": str(env_vault)}):
            store = ObsidianVaultStore()
            assert store.get_vault_path() == env_vault.resolve()
            assert env_vault.exists()

    def test_get_vault_path(self, tmp_path: Path):
        """Test get_vault_path returns resolved absolute path."""
        vault_path = tmp_path / "my_vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        result = store.get_vault_path()
        assert result.is_absolute()
        assert result == vault_path.resolve()


class TestRecordMemory:
    """Tests for record_memory method."""

    def test_record_memory_creates_note(self, tmp_path: Path):
        """Test that record_memory creates a file with correct structure."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        content = "Remember to buy milk"
        tags = ["shopping", "daily"]
        metadata = {"context": "grocery_list"}
        
        note_id = store.record_memory(
            content=content,
            tags=tags,
            metadata=metadata
        )
        
        assert note_id is not None
        assert isinstance(note_id, str)
        
        # Find the created file
        files = list(vault_path.rglob(f"{note_id}.md"))
        assert len(files) == 1
        
        file_path = files[0]
        raw_content = file_path.read_text(encoding="utf-8")
        
        # Verify frontmatter exists
        assert raw_content.startswith("---\n")
        assert "\n---\n" in raw_content
        
        # Parse and verify
        note = MemoryNote.from_file(file_path)
        assert note.id == note_id
        assert note.content == content
        assert note.tags == tags
        assert note.metadata.get("context") == "grocery_list"

    def test_record_memory_redacts_secrets(self, tmp_path: Path):
        """Test that secrets are redacted before storage."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        secret_content = "My API key is sk-1234567890abcdef1234567890 and token ghp_123456789012345678901234567890"
        
        note_id = store.record_memory(content=secret_content)
        
        files = list(vault_path.rglob(f"{note_id}.md"))
        assert len(files) == 1
        
        note = MemoryNote.from_file(files[0])
        
        # The original secrets should NOT be present
        assert "sk-1234567890abcdef1234567890" not in note.content
        assert "ghp_123456789012345678901234567890" not in note.content
        assert "***REDACTED***" in note.content

    def test_record_memory_respects_category(self, tmp_path: Path):
        """Test that category parameter places note in correct subdirectory."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        # Note: The current implementation of _get_note_path doesn't explicitly use 
        # a 'category' param in record_memory signature, but we can test default behavior
        # and verify notes land in 'facts' by default if no existing location found.
        
        note_id = store.record_memory(content="Default category test")
        
        files = list(vault_path.rglob(f"{note_id}.md"))
        assert len(files) == 1
        
        # Should be in facts directory by default
        assert "facts" in str(files[0].parent)

    def test_record_memory_unique_ids(self, tmp_path: Path):
        """Test that multiple records generate unique IDs."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        ids = set()
        for i in range(5):
            note_id = store.record_memory(content=f"Note number {i}")
            ids.add(note_id)
        
        assert len(ids) == 5, "All generated IDs should be unique"


class TestReadMemoryNote:
    """Tests for read_memory_note method."""

    def test_read_existing_note(self, tmp_path: Path):
        """Test reading an existing note returns MemoryNote object."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        content = "Original content"
        tags = ["test"]
        note_id = store.record_memory(content=content, tags=tags)
        
        retrieved = store.read_memory_note(note_id)
        
        assert retrieved is not None
        assert isinstance(retrieved, MemoryNote)
        assert retrieved.id == note_id
        assert retrieved.content == content
        assert retrieved.tags == tags

    def test_read_nonexistent_note(self, tmp_path: Path):
        """Test reading a nonexistent note returns None."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        result = store.read_memory_note("nonexistent_id_12345")
        assert result is None

    def test_read_corrupted_note(self, tmp_path: Path):
        """Test reading a corrupted note returns None."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        # Manually create a corrupted file
        fake_id = "corrupt_note"
        safe_id = re.sub(r'[^\w\-]', '_', fake_id)
        file_path = vault_path / "facts" / f"{safe_id}.md"
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text("No frontmatter here", encoding="utf-8")
        
        result = store.read_memory_note(fake_id)
        assert result is None


class TestUpdateMemoryNote:
    """Tests for update_memory_note method."""

    def test_update_content(self, tmp_path: Path):
        """Test updating note content."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        note_id = store.record_memory(content="Old content")
        
        success = store.update_memory_note(note_id, content="New content")
        assert success is True
        
        updated_note = store.read_memory_note(note_id)
        assert updated_note.content == "New content"

    def test_update_tags(self, tmp_path: Path):
        """Test updating note tags."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        note_id = store.record_memory(content="Content", tags=["old_tag"])
        
        success = store.update_memory_note(note_id, tags=["new_tag1", "new_tag2"])
        assert success is True
        
        updated_note = store.read_memory_note(note_id)
        assert updated_note.tags == ["new_tag1", "new_tag2"]

    def test_update_metadata_merge(self, tmp_path: Path):
        """Test that metadata updates merge rather than replace."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        initial_metadata = {"key1": "value1"}
        note_id = store.record_memory(content="Content", metadata=initial_metadata)
        
        new_metadata = {"key2": "value2"}
        success = store.update_memory_note(note_id, metadata=new_metadata)
        assert success is True
        
        updated_note = store.read_memory_note(note_id)
        assert updated_note.metadata.get("key1") == "value1"
        assert updated_note.metadata.get("key2") == "value2"

    def test_update_nonexistent_note(self, tmp_path: Path):
        """Test updating a nonexistent note returns False."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        success = store.update_memory_note("nonexistent_id", content="New")
        assert success is False

    def test_update_redacts_secrets(self, tmp_path: Path):
        """Test that secrets in updated content are redacted."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        note_id = store.record_memory(content="Safe content")
        
        secret_content = "Now contains sk-proj-secret123456"
        success = store.update_memory_note(note_id, content=secret_content)
        assert success is True
        
        updated_note = store.read_memory_note(note_id)
        assert "sk-proj-secret123456" not in updated_note.content


class TestDeleteMemoryNote:
    """Tests for delete_memory_note method."""

    def test_delete_existing_note(self, tmp_path: Path):
        """Test deleting an existing note removes the file."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        note_id = store.record_memory(content="To be deleted")
        
        # Verify it exists
        assert store.read_memory_note(note_id) is not None
        
        success = store.delete_memory_note(note_id)
        assert success is True
        
        # Verify it's gone
        assert store.read_memory_note(note_id) is None

    def test_delete_nonexistent_note(self, tmp_path: Path):
        """Test deleting a nonexistent note returns False."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        success = store.delete_memory_note("nonexistent_id")
        assert success is False

    def test_delete_removes_lock_file(self, tmp_path: Path):
        """Test that deletion also removes associated hashed lock file under .locks/."""
        import hashlib
        import os

        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)

        note_id = store.record_memory(content="With lock")

        # Locate the hashed lock file created by ObsidianVaultStore._acquire_lock
        safe_id = re.sub(r'[^\w\-]', '_', note_id)
        md_file = vault_path / "facts" / f"{safe_id}.md"
        path_digest = hashlib.sha256(
            os.path.normcase(str(md_file.resolve())).encode("utf-8")
        ).hexdigest()[:24]
        lock_file = vault_path / ".locks" / f"{path_digest}.lock"
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        lock_file.touch()
        legacy_lock_file = md_file.with_suffix(md_file.suffix + ".lock")
        legacy_lock_file.touch()

        assert lock_file.exists()
        assert legacy_lock_file.exists()

        success = store.delete_memory_note(note_id)
        assert success is True

        assert not md_file.exists()
        assert not lock_file.exists()
        assert not legacy_lock_file.exists()


class TestSearchVault:
    """Tests for search_vault method."""

    def test_search_by_content(self, tmp_path: Path):
        """Test searching by content substring."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        store.record_memory(content="The quick brown fox jumps over the lazy dog")
        store.record_memory(content="Python is a great programming language")
        store.record_memory(content="Foxes are clever animals")
        
        results = store.search_vault(query="fox")
        
        assert len(results) >= 2
        contents = [r.content.lower() for r in results]
        assert any("fox" in c for c in contents)

    def test_search_case_insensitive(self, tmp_path: Path):
        """Test that search is case-insensitive."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        store.record_memory(content="UPPERCASE TEXT")
        
        results_lower = store.search_vault(query="uppercase")
        results_upper = store.search_vault(query="UPPERCASE")
        
        assert len(results_lower) == 1
        assert len(results_upper) == 1

    def test_search_by_tags(self, tmp_path: Path):
        """Test filtering by tags."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        store.record_memory(content="Note 1", tags=["work", "urgent"])
        store.record_memory(content="Note 2", tags=["personal"])
        store.record_memory(content="Note 3", tags=["work", "low_priority"])
        
        results = store.search_vault(query="", tags=["work"])
        
        assert len(results) == 2
        for note in results:
            assert "work" in [t.lower() for t in note.tags]

    def test_search_combined_query_and_tags(self, tmp_path: Path):
        """Test search with both query and tag filter."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        store.record_memory(content="Project alpha details", tags=["project"])
        store.record_memory(content="Project beta details", tags=["project"])
        store.record_memory(content="Meeting notes", tags=["meeting"])
        
        results = store.search_vault(query="alpha", tags=["project"])
        
        assert len(results) == 1
        assert "alpha" in results[0].content.lower()

    def test_search_limit(self, tmp_path: Path):
        """Test that limit parameter restricts results."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        for i in range(10):
            store.record_memory(content=f"Common keyword item {i}", tags=["bulk"])
        
        results = store.search_vault(query="common", limit=3)
        
        assert len(results) <= 3

    def test_search_no_results(self, tmp_path: Path):
        """Test search returns empty list when nothing matches."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        store.record_memory(content="Specific content")
        
        results = store.search_vault(query="nonexistent_term_xyz")
        assert results == []

    def test_search_skips_malformed_notes(self, tmp_path: Path):
        """Test that search skips unreadable/corrupted notes gracefully."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        store.record_memory(content="Valid note")
        
        # Create a corrupted note manually
        corrupt_file = vault_path / "facts" / "corrupt.md"
        corrupt_file.write_text("Not valid markdown", encoding="utf-8")
        
        results = store.search_vault(query="valid")
        assert len(results) == 1
        assert results[0].content == "Valid note"

    def test_search_vault_token_matching(self, tmp_path: Path):
        """Test multi-word token matching with stop-word filtering."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        store.record_memory(
            content="Animesh Dwivedi works on Data Science and Machine Learning",
            tags=["profile", "fact/user"],
            note_id="kb-fact-user-profile",
            metadata={"title": "User Profile: Animesh Dwivedi"}
        )
        store.record_memory(content="Unrelated note about weather", tags=["general"])
        
        # Natural language query with stop words
        results = store.search_vault(query="who is user profile")
        assert len(results) >= 1
        assert results[0].id == "kb-fact-user-profile"

    def test_search_vault_field_expansion(self, tmp_path: Path):
        """Test matching against title and note ID even when body content does not have the query."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        store.record_memory(
            content="Summary of roles and system access boundaries",
            note_id="kb-agents-registry",
            metadata={"title": "Agents Registry"}
        )
        
        results = store.search_vault(query="agents registry")
        assert len(results) == 1
        assert results[0].id == "kb-agents-registry"

    def test_search_vault_scoring_ranks_metadata_higher(self, tmp_path: Path):
        """Test that notes matching in tags/title rank higher than incidental body mentions."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        # Note with casual body mention
        store.record_memory(content="We should consult the agents registry sometime", note_id="casual-note")
        # Note with title and tag match
        store.record_memory(
            content="Official table of AI models",
            note_id="kb-agents-registry",
            tags=["agent/registry"],
            metadata={"title": "Agents Registry"}
        )
        
        results = store.search_vault(query="agents registry")
        assert len(results) == 2
        assert results[0].id == "kb-agents-registry"

    def test_search_vault_scoring_ranks_metadata_higher_even_when_newer_casual(self, tmp_path: Path):
        """Regression: lexical scores >= 60 must not clamp to a tie resolved by timestamp."""
        import time

        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)

        store.record_memory(
            content="Official table of AI models",
            note_id="kb-agents-registry",
            tags=["agent/registry"],
            metadata={"title": "Agents Registry"},
        )
        time.sleep(0.01)
        store.record_memory(
            content="We should consult the agents registry sometime",
            note_id="casual-note",
        )

        results = store.search_vault(query="agents registry")
        assert len(results) == 2
        assert results[0].id == "kb-agents-registry"


class TestListAllNotes:
    """Tests for list_all_notes method."""

    def test_list_all_notes_returns_all(self, tmp_path: Path):
        """Test listing all notes returns every valid note."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        ids = []
        for i in range(5):
            note_id = store.record_memory(content=f"Note {i}")
            ids.append(note_id)
        
        all_notes = store.list_all_notes()
        
        assert len(all_notes) == 5
        listed_ids = {n.id for n in all_notes}
        assert listed_ids == set(ids)

    def test_list_all_notes_sorted_by_created_desc(self, tmp_path: Path):
        """Test that notes are sorted by creation date descending."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        # Create notes with slight delays to ensure different timestamps
        note1_id = store.record_memory(content="First")
        import time
        time.sleep(0.01)
        note2_id = store.record_memory(content="Second")
        time.sleep(0.01)
        note3_id = store.record_memory(content="Third")
        
        notes = store.list_all_notes()
        
        assert len(notes) == 3
        # Most recent first
        assert notes[0].id == note3_id
        assert notes[1].id == note2_id
        assert notes[2].id == note1_id

    def test_list_all_notes_limit(self, tmp_path: Path):
        """Test limit parameter works correctly."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        for i in range(10):
            store.record_memory(content=f"Item {i}")
        
        limited = store.list_all_notes(limit=5)
        assert len(limited) == 5

    def test_list_all_notes_empty_vault(self, tmp_path: Path):
        """Test listing notes in empty vault returns empty list."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        notes = store.list_all_notes()
        assert notes == []


class TestVaultHealth:
    """Tests for vault_health method."""

    def test_healthy_vault(self, tmp_path: Path):
        """Test health check reports healthy status for clean vault."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        store.record_memory(content="Good note 1")
        store.record_memory(content="Good note 2")
        
        health = store.vault_health()
        
        assert health["status"] == "healthy"
        assert health["exists"] is True
        assert health["total_notes"] == 2
        assert health["valid_notes"] == 2
        assert health["corrupted_notes"] == 0
        assert health["stale_lock_files"] == 0
        assert len(health["issues"]) == 0

    def test_degraded_due_to_stale_locks(self, tmp_path: Path):
        """Test health check detects stale lock files."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        store.record_memory(content="Normal note")
        
        # Create a stale lock file
        lock_file = vault_path / "facts" / "orphan.md.lock"
        lock_file.touch()
        
        health = store.vault_health()
        
        assert health["status"] == "degraded"
        assert health["stale_lock_files"] == 1
        assert any("stale lock" in issue.lower() for issue in health["issues"])

    def test_degraded_due_to_corrupted_notes(self, tmp_path: Path):
        """Test health check detects corrupted notes."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        store.record_memory(content="Valid note")
        
        # Create a corrupted note
        corrupt_file = vault_path / "facts" / "corrupt.md"
        corrupt_file.write_text("No frontmatter", encoding="utf-8")
        
        health = store.vault_health()
        
        assert health["status"] == "degraded"
        assert health["corrupted_notes"] == 1
        assert any("corrupted" in issue.lower() for issue in health["issues"])

    def test_unhealthy_vault_missing_directory(self, tmp_path: Path):
        """Test health check reports unhealthy when vault dir missing."""
        vault_path = tmp_path / "nonexistent_vault"
        # Don't create the directory
        store = ObsidianVaultStore.__new__(ObsidianVaultStore)
        store._vault_path = vault_path
        
        health = store.vault_health()
        
        assert health["status"] == "unhealthy"
        assert health["exists"] is False
        assert any("does not exist" in issue.lower() for issue in health["issues"])

    def test_category_counts(self, tmp_path: Path):
        """Test that category counts are reported correctly."""
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        
        # Notes go to facts by default
        store.record_memory(content="Fact 1", note_id="fact_1")
        store.record_memory(content="Fact 2", note_id="fact_2")
        
        health = store.vault_health()
        assert health["status"] == "healthy"
        assert health["total_notes"] == 2
        assert health["categories"]["facts"] == 2
        assert health["categories"]["episodes"] == 0
        # Live FileLocks must live under .locks/ and never leave .md.lock litter anywhere in vault
        assert list(vault_path.rglob("*.md.lock")) == []


class TestMultiAgentPKB:
    """Tests for Universal Multi-Agent PKB schema, staging, and promotion."""

    def test_record_with_multi_agent_metadata(self, tmp_path: Path):
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path, default_author="antigravity")

        store.record_memory(
            content="Agent discovery regarding async event loops.",
            author="antigravity",
            status="draft",
            confidence=0.92,
            tags=["async", "architecture"],
            note_id="async_discovery",
        )

        note = store.read_memory_note("async_discovery")
        assert note is not None
        assert note.metadata["author"] == "antigravity"
        assert note.metadata["status"] == "draft"
        assert note.metadata["confidence"] == 0.92
        assert note.metadata["type"] == "facts"

    def test_stage_in_inbox_and_promote_to_knowledge(self, tmp_path: Path):
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)

        # Stage note in Inbox/antigravity
        store.record_memory(
            content="Use sliding window with two pointers for O(N) array problems.",
            author="antigravity",
            status="draft",
            category="Inbox/antigravity",
            note_id="sliding_window_proposal",
        )

        staged_note = store.read_memory_note("sliding_window_proposal")
        assert staged_note is not None
        assert staged_note.metadata["status"] == "draft"

        # Promote to Knowledge/Concepts
        promoted_path = store.promote_draft(
            note_id="sliding_window_proposal",
            target_category="Concepts",
            verified_by="human",
        )

        assert promoted_path is not None
        assert promoted_path.exists()
        assert "Knowledge" in str(promoted_path)
        assert "Concepts" in str(promoted_path)

        # Read after promotion
        promoted_note = store.read_memory_note("sliding_window_proposal")
        assert promoted_note is not None
        assert promoted_note.metadata["status"] == "verified"
        assert promoted_note.metadata["verified_by"] == "human"


class TestAutonomousScribe:
    """Tests for Scribe atomic section patching, delimited blocks, and entity validation."""

    def test_patch_section_creates_heading_and_scribe_block(self, tmp_path: Path):
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)

        store.record_memory(
            content="Project overview and initial goals.",
            note_id="proj_alpha",
            category="Projects",
        )

        ok = store.patch_section(
            note_id="proj_alpha",
            section_heading="Recent Activity",
            content="Configured Redis worker pool.",
            mode="append",
            confidence="high",
            source="agent-auto",
        )
        assert ok is True

        note = store.read_memory_note("proj_alpha")
        assert note is not None
        assert "## Recent Activity" in note.content
        assert "%% scribe:begin" in note.content
        assert "Configured Redis worker pool." in note.content
        assert "%% scribe:end %%" in note.content

    def test_patch_section_preserves_human_content_and_appends_cleanly(self, tmp_path: Path):
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)

        # Human note with manual text under heading
        initial_content = (
            "# Project Beta\n\n"
            "## Architecture\n"
            "This is human-written architecture text that must NEVER be modified.\n\n"
            "## Decisions\n"
            "Human decision: Use PostgreSQL.\n"
        )
        store.record_memory(content=initial_content, note_id="proj_beta")

        # Agent patches section
        ok = store.patch_section(
            note_id="proj_beta",
            section_heading="Decisions",
            content="ADR-002: Add connection pooling via PgBouncer.",
            mode="append",
        )
        assert ok is True

        note = store.read_memory_note("proj_beta")
        assert note is not None
        # Verify human text untouched
        assert "This is human-written architecture text that must NEVER be modified." in note.content
        assert "Human decision: Use PostgreSQL." in note.content
        # Verify agent block appended
        assert "ADR-002: Add connection pooling via PgBouncer." in note.content
        assert "%% scribe:begin" in note.content

    def test_patch_section_replace_mode(self, tmp_path: Path):
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)

        store.record_memory(content="# Service Delta", note_id="srv_delta")

        store.patch_section(
            note_id="srv_delta",
            section_heading="Status",
            content="Initial status: provisioning",
            mode="append",
        )

        store.patch_section(
            note_id="srv_delta",
            section_heading="Status",
            content="Updated status: operational",
            mode="replace",
        )

        note = store.read_memory_note("srv_delta")
        assert note is not None
        assert "Updated status: operational" in note.content
        assert "Initial status: provisioning" not in note.content

    def test_entity_registry_wikilink_validation(self, tmp_path: Path):
        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)

        # Register entity
        store.entity_registry.register_entity(
            name="AJA OS",
            category="project",
            aliases=["AJA", "Autonomous Journey Agent"],
            tags=["ai", "agent"],
        )

        text = "Working on [[AJA OS]] with [[NonExistentTool]]."
        results = store.entity_registry.validate_wikilinks(text)

        assert results["AJA OS"] is True
        assert results["NonExistentTool"] is False

    @pytest.mark.anyio
    async def test_secret_dirs_excluded_and_boundary_redaction_preserves_update(self, tmp_path: Path):
        """Secret dirs are excluded case-insensitively across store/indexer/capability/PWA;
        reads/serialization redact secrets while update_memory_note preserves raw text."""
        from aja.api.pwa_ops_routes import _serialize_vault_note, _validate_vault_category
        from aja.capabilities.obsidian import ObsidianCapability
        from aja.memory.vault_indexer import VaultIndexer
        from fastapi import HTTPException

        vault_path = tmp_path / "vault"
        store = ObsidianVaultStore(vault_path=vault_path)
        fake_key = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"

        # Seed secret folders in varied casings
        for folder in ("API KEYS", "api_keys", "secrets", "credentials", ".secrets"):
            d = vault_path / folder
            d.mkdir(parents=True, exist_ok=True)
            (d / f"{folder.replace(' ', '_')}_leak.md").write_text(
                f"---\nid: leak_{folder.replace(' ', '_')}\ntags: [key]\n---\n\nkey={fake_key}\n",
                encoding="utf-8",
            )

        # Seed legacy unredacted note in a normal folder (bypassing record_memory redaction)
        legacy_file = vault_path / "facts" / "legacy_secret.md"
        legacy_file.write_text(
            f"---\nid: legacy_secret\ntags: [notes, \"{fake_key}\"]\ntitle: \"Header {fake_key}\"\n---\n\n"
            f"Token is {fake_key}\n",
            encoding="utf-8",
        )

        # 1. Store exclusions & create rejection
        listed = store.list_all_notes()
        listed_ids = [n.id for n in listed]
        assert not any(i.startswith("leak_") for i in listed_ids)
        assert store.search_vault("key", semantic=False) == []
        for n in listed:
            if n.id == "legacy_secret":
                assert fake_key not in n.content
                assert fake_key not in " ".join(n.tags)
                assert fake_key not in str(n.metadata)
        for bad in ("API KEYS", "api_keys", "secrets", "Credentials", ".secrets"):
            with pytest.raises(ValueError):
                store._get_note_path("new_secret_note", target_folder=bad)

        # 2. Boundary redaction on read/search/export without corrupting raw update
        read_note = store.read_memory_note("legacy_secret")
        assert read_note is not None
        assert fake_key not in read_note.content
        assert fake_key not in " ".join(read_note.tags)
        assert fake_key not in str(read_note.metadata)

        summary = store.export_vault_summary()
        assert fake_key not in summary

        # update_memory_note uses _read_memory_note_raw (keeps untouched body unmutated on disk)
        raw_before = legacy_file.read_text(encoding="utf-8")
        assert store.update_memory_note("legacy_secret", tags=["updated"])
        raw_after = legacy_file.read_text(encoding="utf-8")
        assert "Token is " + fake_key in raw_after
        assert raw_before != raw_after
        assert fake_key not in store.read_memory_note("legacy_secret").content

        # 3. VaultIndexer skips secret dirs case-insensitively and redacts indexed chunks
        class FakeEmbed:
            def embed_many(self, texts):
                return [[0.0] * 1024 for _ in texts]

        from aja.memory.sqlite_store import SQLiteStore
        from aja.memory.vector import MultimodalVectorMemory

        mm = MultimodalVectorMemory(db=SQLiteStore(tmp_path / "vault.db"))
        indexer = VaultIndexer(vault_path=vault_path, multimodal_memory=mm, embedding_service=FakeEmbed())
        scanned = [p.name for p in indexer.scan_vault_files()]
        assert "legacy_secret.md" in scanned
        assert not any(n.endswith("_leak.md") for n in scanned)

        indexer.index_vault(force=True)
        tbl_rows = [dict(r) for r in mm.db.fetchall(f"SELECT content, metadata FROM {mm.table_name}")]
        assert tbl_rows
        assert all(fake_key not in (r["content"] or "") for r in tbl_rows)
        assert all(fake_key not in (r["metadata"] or "") for r in tbl_rows)
        mm.db.close()

        # 4. ObsidianCapability excludes secret dirs and redacts read/write
        cap = ObsidianCapability(vault_path=str(vault_path))
        res_list = await cap.execute("list_notes")
        assert res_list.success
        assert not any(n.endswith("_leak") for n in res_list.output)
        res_bad = await cap.execute("read_note", name="API KEYS/API_KEYS_leak")
        assert not res_bad.success
        res_read = await cap.execute("read_note", name="facts/legacy_secret")
        assert res_read.success
        assert fake_key not in res_read.output
        res_write = await cap.execute("write_note", name="facts/cap_write", content=f"secret {fake_key}")
        assert res_write.success
        assert fake_key not in (vault_path / "facts" / "cap_write.md").read_text(encoding="utf-8")

        # 5. pwa_ops_routes rejects excluded categories case-insensitively and redacts serialization
        for bad_cat in ("API_KEYS", "secrets", "CREDENTIALS"):
            with pytest.raises(HTTPException) as exc_info:
                _validate_vault_category(bad_cat)
            assert exc_info.value.status_code == 400

        raw_note = store._read_memory_note_raw("legacy_secret")
        serialized = _serialize_vault_note(store, legacy_file, raw_note, include_content=True)
        assert fake_key not in serialized["content"]
        assert fake_key not in serialized["preview"]
        assert fake_key not in serialized["title"]
        assert fake_key not in " ".join(serialized["tags"])
        assert fake_key not in str(serialized["metadata"])

        # Preview must redact underscore tokens (e.g. ghp_...) and tokens crossing char 220
        gh_tok = "ghp_" + "A1b2C3d4E5" * 4
        gh_file = vault_path / "facts" / "gh_boundary.md"
        gh_file.write_text(
            f"---\nid: gh_boundary\ntags: [test]\n---\n\n{gh_tok}\n",
            encoding="utf-8",
        )
        gh_raw = store._read_memory_note_raw("gh_boundary")
        gh_ser = _serialize_vault_note(store, gh_file, gh_raw, include_content=True)
        assert "ghp_" not in gh_ser["preview"]
        assert "ghp_" not in gh_ser["content"]
        assert "***REDACTED***" in gh_ser["preview"]
        assert "ghpA1b2" not in gh_ser["preview"]

        pad_file = vault_path / "facts" / "gh_slice.md"
        pad_file.write_text(
            f"---\nid: gh_slice\ntags: [test]\n---\n\n{'x' * 210} {gh_tok}\n",
            encoding="utf-8",
        )
        pad_raw = store._read_memory_note_raw("gh_slice")
        pad_ser = _serialize_vault_note(store, pad_file, pad_raw, include_content=True)
        assert "ghp" not in pad_ser["preview"]
        assert "A1b2" not in pad_ser["preview"]

        # 6. vault_health ignores excluded dirs in category counts and flags aged .locks/*.lock
        import os, time

        old_lock = vault_path / ".locks" / "stale_internal.lock"
        old_lock.parent.mkdir(parents=True, exist_ok=True)
        old_lock.touch()
        old_ts = time.time() - 7200
        os.utime(old_lock, (old_ts, old_ts))
        health = store.vault_health()
        assert health["stale_lock_files"] >= 1
        assert health["status"] == "degraded"



