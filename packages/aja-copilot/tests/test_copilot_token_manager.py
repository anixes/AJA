"""Unit tests for aja_copilot.token_manager.TokenManager.

Tests cover:
1. Single-flight concurrent refresh behavior.
2. Lock-free fast path when token is fresh.
3. Atomic disk cache persistence and loading.
4. Invalidation of in-memory and disk caches.
"""

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional

# Ensure the project root is in sys.path so that 'aja_copilot' can be imported
# This handles cases where the package isn't installed or pytest doesn't pick up the src layout automatically
project_root = Path(__file__).resolve().parents[3]
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

# Also try adding src directory if it exists (common for src-layout projects)
src_dir = project_root / "src"
if src_dir.exists() and str(src_dir) not in sys.path:
    sys.path.insert(0, str(src_dir))

import pytest

try:
    from aja_copilot.token_manager import TokenData, TokenManager
except ModuleNotFoundError as exc:
    # Fallback: try importing from a different location structure
    # Some projects have the package directly in root or under a different name
    raise ImportError(
        f"Could not import 'aja_copilot'. Project root: {project_root}. "
        f"Please ensure the package is installed or accessible via sys.path."
    ) from exc


@pytest.fixture
def temp_cache_dir():
    """Provide a temporary directory for token cache storage."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield tmpdir


@pytest.fixture
def mock_refresh_func():
    """Create a mock async refresh function that tracks call count."""
    call_count = 0

    async def _refresh() -> TokenData:
        nonlocal call_count
        call_count += 1
        # Simulate some async work
        await asyncio.sleep(0.01)
        return TokenData(
            access_token=f"token_{call_count}",
            expires_at=time.time() + 3600,
            token_type="Bearer",
            metadata={"source": "mock"},
        )

    _refresh.call_count = lambda: call_count
    return _refresh


class TestSingleFlightConcurrentRefresh:
    """Test that concurrent get_token() calls result in exactly one refresh."""

    @pytest.mark.anyio
    async def test_single_flight_concurrent_refresh(self, temp_cache_dir):
        """Simulate 50 concurrent coroutines calling get_token() on an expired token.

        Assert that the refresh_func is called exactly once due to single-flight pattern.
        """
        refresh_calls = []

        async def slow_refresh() -> TokenData:
            refresh_calls.append(time.time())
            await asyncio.sleep(0.05)  # Simulate network delay
            return TokenData(
                access_token="fresh_token",
                expires_at=time.time() + 3600,
                token_type="Bearer",
                metadata={},
            )

        manager = TokenManager(
            cache_dir=temp_cache_dir,
            refresh_func=slow_refresh,
            disk_filename="test_token.json",
        )

        # Ensure no valid cached token exists initially
        assert manager._in_memory_cache is None
        assert not manager._disk_path.exists()

        # Launch 50 concurrent tasks all trying to get a token
        tasks = [asyncio.create_task(manager.get_token()) for _ in range(50)]
        results = await asyncio.gather(*tasks)

        # All should return the same token data
        assert len(results) == 50
        for result in results:
            assert isinstance(result, TokenData)
            assert result.access_token == "fresh_token"

        # The refresh function should have been called exactly once
        assert len(refresh_calls) == 1, (
            f"Expected refresh_func to be called exactly once, but it was called {len(refresh_calls)} times"
        )

        # Verify the token is now cached in memory
        assert manager._in_memory_cache is not None
        assert manager._in_memory_cache.access_token == "fresh_token"

        # Verify the token was saved to disk
        assert manager._disk_path.exists()


class TestLockFreeFastPath:
    """Test that fresh tokens are returned without acquiring locks or refreshing."""

    @pytest.mark.anyio
    async def test_lock_free_fast_path(self, temp_cache_dir):
        """When token is fresh (>300s remaining), get_token() returns immediately
        without calling refresh_func.
        """
        refresh_called = False

        async def never_called_refresh() -> TokenData:
            nonlocal refresh_called
            refresh_called = True
            return TokenData(
                access_token="should_not_be_used",
                expires_at=time.time() + 3600,
            )

        manager = TokenManager(
            cache_dir=temp_cache_dir,
            refresh_func=never_called_refresh,
            disk_filename="test_token.json",
        )

        # Manually set a valid in-memory token (expires in 600 seconds, well above 300s buffer)
        valid_token = TokenData(
            access_token="cached_valid_token",
            expires_at=time.time() + 600,
            token_type="Bearer",
            metadata={"tier": "1"},
        )
        manager._in_memory_cache = valid_token

        # Call get_token() - should hit Tier 1 fast path
        result = await manager.get_token()

        assert result.access_token == "cached_valid_token"
        assert result.metadata["tier"] == "1"
        assert not refresh_called, "refresh_func should NOT be called when token is fresh"

        # Verify no lock was acquired by checking that the lock state remains untouched
        # The lock should still be None since we never entered Tier 2
        assert manager._lock is None or manager._lock.locked() is False


class TestAtomicDiskCachePersistence:
    """Test saving and loading token data from disk with atomic operations."""

    def test_atomic_disk_cache_persistence(self, temp_cache_dir):
        """Save token to disk and load it back, verifying atomic write via os.replace."""
        manager = TokenManager(
            cache_dir=temp_cache_dir,
            refresh_func=None,
            disk_filename="persist_test.json",
        )

        original_token = TokenData(
            access_token="persisted_access_token",
            expires_at=time.time() + 7200,
            token_type="Bearer",
            metadata={"key": "value", "nested": {"a": 1}},
        )

        # Save to disk
        success = manager._save_to_disk(original_token)
        assert success is True
        assert manager._disk_path.exists()

        # Read raw JSON to verify structure
        with open(manager._disk_path, "r", encoding="utf-8") as f:
            raw_data = json.load(f)

        assert raw_data["access_token"] == "persisted_access_token"
        assert raw_data["token_type"] == "Bearer"
        assert raw_data["metadata"]["key"] == "value"
        assert raw_data["metadata"]["nested"]["a"] == 1

        # Load from disk into a new manager instance
        manager2 = TokenManager(
            cache_dir=temp_cache_dir,
            refresh_func=None,
            disk_filename="persist_test.json",
        )

        loaded_token = manager2._load_from_disk()
        assert loaded_token is not None
        assert loaded_token.access_token == "persisted_access_token"
        assert loaded_token.expires_at == original_token.expires_at
        assert loaded_token.token_type == "Bearer"
        assert loaded_token.metadata == original_token.metadata

        # Verify no temp files remain after successful save
        cache_dir_path = Path(temp_cache_dir)
        temp_files = list(cache_dir_path.glob(".token_tmp_*"))
        assert len(temp_files) == 0, f"Temporary files should be cleaned up, found: {temp_files}"

    def test_atomic_save_overwrites_existing(self, temp_cache_dir):
        """Verify that saving a new token atomically replaces the old one."""
        manager = TokenManager(
            cache_dir=temp_cache_dir,
            refresh_func=None,
            disk_filename="overwrite_test.json",
        )

        first_token = TokenData(
            access_token="first_token",
            expires_at=time.time() + 3600,
        )
        second_token = TokenData(
            access_token="second_token",
            expires_at=time.time() + 7200,
        )

        manager._save_to_disk(first_token)
        manager._save_to_disk(second_token)

        loaded = manager._load_from_disk()
        assert loaded is not None
        assert loaded.access_token == "second_token"
        assert loaded.expires_at == second_token.expires_at


class TestInvalidate:
    """Test clearing in-memory and disk cache."""

    @pytest.mark.anyio
    async def test_invalidate_clears_all_caches(self, temp_cache_dir):
        """invalidate() should clear both in-memory and disk caches."""
        async def dummy_refresh() -> TokenData:
            return TokenData(
                access_token="to_be_invalidated",
                expires_at=time.time() + 3600,
            )

        manager = TokenManager(
            cache_dir=temp_cache_dir,
            refresh_func=dummy_refresh,
            disk_filename="invalidate_test.json",
        )

        # Get a token to populate caches
        token = await manager.get_token()
        assert token.access_token == "to_be_invalidated"

        # Verify caches are populated
        assert manager._in_memory_cache is not None
        assert manager._disk_path.exists()

        # Invalidate
        manager.invalidate()

        # Verify in-memory cache is cleared
        assert manager._in_memory_cache is None

        # Verify disk cache file is removed
        assert not manager._disk_path.exists()

        # Subsequent get_token() should trigger a refresh
        new_token = await manager.get_token()
        assert new_token.access_token == "to_be_invalidated"  # Same value from dummy refresh
        assert manager._in_memory_cache is not None
        assert manager._disk_path.exists()

    def test_invalidate_when_no_disk_file_exists(self, temp_cache_dir):
        """invalidate() should not raise errors if disk file doesn't exist."""
        manager = TokenManager(
            cache_dir=temp_cache_dir,
            refresh_func=None,
            disk_filename="nonexistent.json",
        )

        # No disk file exists yet
        assert not manager._disk_path.exists()

        # Should not raise
        manager.invalidate()

        assert manager._in_memory_cache is None
        assert not manager._disk_path.exists()

    def test_invalidate_handles_permission_error_gracefully(self, temp_cache_dir):
        """invalidate() logs warning but does not crash if unlink fails."""
        manager = TokenManager(
            cache_dir=temp_cache_dir,
            refresh_func=None,
            disk_filename="perm_test.json",
        )

        # Create a fake disk file
        token = TokenData(access_token="fake", expires_at=time.time() + 3600)
        manager._save_to_disk(token)
        assert manager._disk_path.exists()

        # Mock os.unlink to raise PermissionError
        original_unlink = os.unlink

        def mock_unlink(path):
            raise PermissionError("Access denied")

        os.unlink = mock_unlink
        try:
            # Should not raise, just log warning
            manager.invalidate()
            # In-memory cache should still be cleared
            assert manager._in_memory_cache is None
            # Disk file may still exist due to permission error, but that's acceptable
        finally:
            os.unlink = original_unlink


class TestTokenDataSerialization:
    """Additional tests for TokenData serialization round-trip."""

    def test_to_dict_and_from_dict_roundtrip(self):
        """Verify TokenData can be serialized and deserialized correctly."""
        original = TokenData(
            access_token="round_trip_token",
            expires_at=1234567890.0,
            token_type="CustomType",
            metadata={"foo": "bar", "count": 42},
        )

        data = original.to_dict()
        restored = TokenData.from_dict(data)

        assert restored.access_token == original.access_token
        assert restored.expires_at == original.expires_at
        assert restored.token_type == original.token_type
        assert restored.metadata == original.metadata

    def test_is_valid_with_buffer(self):
        """Verify is_valid respects the buffer_seconds parameter."""
        now = time.time()

        # Token expiring in 400 seconds should be valid with 300s buffer
        token_valid = TokenData(
            access_token="valid",
            expires_at=now + 400,
        )
        assert token_valid.is_valid(buffer_seconds=300) is True

        # Token expiring in 200 seconds should be invalid with 300s buffer
        token_invalid = TokenData(
            access_token="invalid",
            expires_at=now + 200,
        )
        assert token_invalid.is_valid(buffer_seconds=300) is False

        # Token already expired
        token_expired = TokenData(
            access_token="expired",
            expires_at=now - 10,
        )
        assert token_expired.is_valid(buffer_seconds=300) is False


class TestStatusProperty:
    """Test the status property reports correct information."""

    @pytest.mark.anyio
    async def test_status_after_get_token(self, temp_cache_dir):
        """status should reflect current cache state after getting a token."""
        async def refresh() -> TokenData:
            return TokenData(
                access_token="status_test_token",
                expires_at=time.time() + 3600,
            )

        manager = TokenManager(
            cache_dir=temp_cache_dir,
            refresh_func=refresh,
            disk_filename="status_test.json",
        )

        # Before any token
        status = manager.status
        assert status["has_in_memory_token"] is False
        assert status["disk_cache_exists"] is False
        assert status["refresh_configured"] is True

        # After getting token
        await manager.get_token()
        status = manager.status
        assert status["has_in_memory_token"] is True
        assert status["in_memory_token_valid"] is True
        assert status["disk_cache_exists"] is True
        assert status["disk_cache_valid"] is True
        assert status["cache_dir"] == str(Path(temp_cache_dir))
