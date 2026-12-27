"""Token management with multi-tier caching strategy.

Implements a three-tier token manager:
1. Tier 1: Lock-free in-memory cache check (fast path)
2. Tier 2: Async single-flight refresh with double-check locking
3. Tier 3: Atomic disk cache publication with Windows NTFS retry support

The TokenManager class provides get_token(), invalidate(), and status properties.
"""

import asyncio
import contextlib
import json
import logging
import os
import tempfile
import threading
import time
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)


@dataclass
class TokenData:
    """Represents a cached token with expiration information."""

    access_token: str
    expires_at: float  # Unix timestamp when the token expires
    token_type: str = "Bearer"
    metadata: Dict[str, Any] = field(default_factory=dict)

    def is_valid(self, buffer_seconds: int = 300) -> bool:
        """Check if the token is still valid with a safety buffer.

        Args:
            buffer_seconds: Number of seconds before actual expiry to consider invalid.

        Returns:
            True if the token has not expired (with buffer), False otherwise.
        """
        return self.expires_at - time.time() > buffer_seconds

    def to_dict(self) -> Dict[str, Any]:
        """Serialize token data to a dictionary for disk storage."""
        return {
            "access_token": self.access_token,
            "expires_at": self.expires_at,
            "token_type": self.token_type,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TokenData":
        """Deserialize token data from a dictionary loaded from disk."""
        return cls(
            access_token=data["access_token"],
            expires_at=float(data["expires_at"]),
            token_type=data.get("token_type", "Bearer"),
            metadata=data.get("metadata", {}),
        )


class TokenManager:
    """Multi-tier token manager with lock-free fast path, async single-flight refresh,
    and atomic disk cache publication.

    This class implements a three-tier caching strategy:
    - Tier 1: Check in-memory cached token without any locks (fast path).
      If the token exists and expires_at - now > 300s, return it immediately.
    - Tier 2: Use an asyncio.Lock per event loop to ensure only one refresh
      operation runs concurrently (single-flight pattern with double-check locking).
    - Tier 3: Persist tokens to disk using atomic file operations (write to temp
      file then os.replace) with retry logic for PermissionError on Windows NTFS.

    Attributes:
        _cache_dir: Directory where disk-cached tokens are stored.
        _refresh_func: Async callable that fetches a new token.
        _in_memory_cache: The current in-memory token (Tier 1).
        _lock: asyncio.Lock for coordinating refresh operations (Tier 2).
        _disk_path: Path to the disk cache file.
    """

    def __init__(
        self,
        cache_dir: Optional[str] = None,
        refresh_func: Optional[Any] = None,
        disk_filename: str = "token_cache.json",
    ):
        """Initialize the TokenManager.

        Args:
            cache_dir: Directory for disk-based token cache. Defaults to ~/.aja_copilot/tokens.
            refresh_func: An async function that returns a TokenData instance when called.
                          Must be provided for Tier 2/3 functionality.
            disk_filename: Name of the file used for disk caching within cache_dir.
        """
        if cache_dir is None:
            home = Path.home()
            cache_dir = str(home / ".aja_copilot" / "tokens")

        self._cache_dir = Path(cache_dir)
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._disk_path = self._cache_dir / disk_filename

        self._refresh_func = refresh_func
        self._in_memory_cache: Optional[TokenData] = None
        self._generation: int = 0
        self._state_lock = threading.Lock()
        self._loop_locks: Dict[int, Tuple[weakref.ref, asyncio.Lock]] = {}

        # Attempt to load from disk on initialization (read-through cache)
        self._load_from_disk()

    def _get_lock(self) -> asyncio.Lock:
        """Get or create an asyncio.Lock bound to the current running event loop.

        Stores per-loop locks in a dict guarded by ``_state_lock`` and prunes
        dead/closed loops so concurrent threads using separate loops never
        overwrite each other's lock slot.

        Returns:
            An asyncio.Lock instance associated with the current event loop.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError as exc:
            # No running loop; this should not happen in async context but handle gracefully
            raise RuntimeError("No running event loop. Call get_token() from an async context.") from exc

        loop_id = id(loop)
        with self._state_lock:
            for existing_id, (loop_ref, _lock) in list(self._loop_locks.items()):
                owner = loop_ref()
                if owner is None or owner.is_closed():
                    self._loop_locks.pop(existing_id, None)

            entry = self._loop_locks.get(loop_id)
            if entry is not None:
                loop_ref, lock = entry
                if loop_ref() is loop and not loop.is_closed():
                    return lock

            lock = asyncio.Lock()
            self._loop_locks[loop_id] = (weakref.ref(loop), lock)
            return lock

    @property
    def _lock(self) -> Optional[asyncio.Lock]:
        """Read-only view of the lock for the current running event loop, if created."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        with self._state_lock:
            entry = self._loop_locks.get(id(loop))
            if entry is not None and entry[0]() is loop and not loop.is_closed():
                return entry[1]
            return None

    def _load_from_disk(self) -> Optional[TokenData]:
        """Attempt to read a token from the disk cache.

        Returns:
            TokenData if successfully loaded and valid, None otherwise.
        """
        if not self._disk_path.exists():
            return None

        try:
            with open(self._disk_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            token_data = TokenData.from_dict(data)

            # Only use disk cache if it's still valid (with buffer)
            if token_data.is_valid(buffer_seconds=300):
                self._in_memory_cache = token_data
                logger.debug("Loaded valid token from disk cache.")
                return token_data
            else:
                logger.debug("Disk cache token expired; ignoring.")
                return None

        except (json.JSONDecodeError, KeyError, ValueError, OSError) as e:
            logger.warning(f"Failed to load token from disk: {e}")
            return None

    def _save_to_disk(
        self,
        token_data: TokenData,
        expected_generation: Optional[int] = None,
    ) -> bool:
        """Atomically save token data to disk using temp file + os.replace.

        Implements Tier 3: atomic disk cache publication with retry on PermissionError
        for Windows NTFS compatibility. When ``expected_generation`` is provided,
        the final replace is guarded by ``_state_lock`` so a concurrent
        ``invalidate()`` can never be resurrected by a finishing write.

        Args:
            token_data: The TokenData instance to persist.
            expected_generation: Optional generation counter captured before refresh.

        Returns:
            True if saved successfully, False otherwise.
        """
        max_retries = 5
        retry_delay = 0.1  # seconds

        for attempt in range(max_retries):
            try:
                # Write to a temporary file in the same directory
                fd, tmp_path = tempfile.mkstemp(
                    dir=str(self._cache_dir),
                    prefix=".token_tmp_",
                    suffix=".json",
                )
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                        json.dump(token_data.to_dict(), tmp_file, indent=2)
                        tmp_file.flush()
                        os.fsync(tmp_file.fileno())

                    try:
                        from aja_copilot.auth import _restrict_file_acl

                        _restrict_file_acl(tmp_path)
                    except ImportError:
                        pass

                    # Guard final publication against concurrent invalidate()
                    with self._state_lock:
                        if (
                            expected_generation is not None
                            and self._generation != expected_generation
                        ):
                            with contextlib.suppress(OSError):
                                os.unlink(tmp_path)
                            logger.info("Discarded stale disk token save after invalidation.")
                            return False
                        os.replace(tmp_path, str(self._disk_path))
                    logger.debug("Token saved to disk atomically.")
                    return True

                except Exception:
                    # Clean up temp file if something went wrong during write/replace
                    if os.path.exists(tmp_path):
                        with contextlib.suppress(OSError):
                            os.unlink(tmp_path)
                    raise

            except PermissionError as e:
                # Windows NTFS may temporarily lock files; retry with backoff
                if attempt < max_retries - 1:
                    logger.warning(
                        f"PermissionError saving token (attempt {attempt + 1}/{max_retries}): {e}. Retrying..."
                    )
                    time.sleep(retry_delay * (2 ** attempt))
                else:
                    logger.error(f"Failed to save token after {max_retries} attempts: {e}")
                    return False

            except OSError as e:
                logger.error(f"OS error while saving token to disk: {e}")
                return False

        return False

    async def get_token(self) -> TokenData:
        """Retrieve a valid token using the three-tier caching strategy.

        Tier 1: Check in-memory cache without locks. If valid (expires_at - now > 300s),
                return immediately.
        Tier 2: Acquire an asyncio.Lock and perform double-check. If another coroutine
                already refreshed the token, use it. Otherwise, call the refresh function.
        Tier 3: After obtaining a fresh token, save it atomically to disk.

        Returns:
            A valid TokenData instance.

        Raises:
            RuntimeError: If no refresh function is configured and no valid cached token exists.
        """
        # --- Tier 1: Lock-free fast path ---
        if self._in_memory_cache is not None and self._in_memory_cache.is_valid(buffer_seconds=300):
            logger.debug("Returning token from Tier 1 (in-memory cache).")
            return self._in_memory_cache

        # --- Tier 2: Single-flight refresh with double-check locking ---
        lock = self._get_lock()

        async with lock:
            # Double-check: another coroutine may have refreshed while we waited
            if self._in_memory_cache is not None and self._in_memory_cache.is_valid(buffer_seconds=300):
                logger.debug("Returning token from Tier 2 (double-check hit).")
                return self._in_memory_cache

            # Also check disk again in case another process updated it
            disk_token = self._load_from_disk()
            if disk_token is not None and disk_token.is_valid(buffer_seconds=300):
                logger.debug("Returning token from Tier 2 (disk re-read).")
                return disk_token

            # Need to refresh
            if self._refresh_func is None:
                raise RuntimeError(
                    "No valid token available and no refresh function configured. "
                    "Provide a refresh_func to TokenManager to enable automatic token renewal."
                )

            logger.debug("Refreshing token via Tier 2 (single-flight).")
            gen_before = self._generation
            try:
                new_token = await self._refresh_func()
            except Exception as e:
                logger.error(f"Token refresh failed: {e}")
                raise

            # If invalidate() ran while _refresh_func() was in flight, do not
            # resurrect the pre-invalidation token into memory or onto disk.
            with self._state_lock:
                if self._generation != gen_before:
                    logger.info("Token refresh discarded due to concurrent invalidation.")
                    return new_token
                # Update in-memory cache
                self._in_memory_cache = new_token

            # --- Tier 3: Atomic disk cache publication (off the event loop) ---
            await asyncio.to_thread(self._save_to_disk, new_token, gen_before)

            logger.debug("New token obtained and cached.")
            return new_token

    def invalidate(self) -> None:
        """Invalidate the current cached token.

        Clears both the in-memory cache and removes the disk cache file.
        Subsequent calls to get_token() will trigger a refresh.
        """
        logger.info("Invalidating token cache.")
        with self._state_lock:
            self._generation += 1
            self._in_memory_cache = None

            # Remove disk cache file
            if self._disk_path.exists():
                try:
                    os.unlink(str(self._disk_path))
                    logger.debug("Disk cache file removed.")
                except OSError as e:
                    logger.warning(f"Failed to remove disk cache file: {e}")

    @property
    def status(self) -> Dict[str, Any]:
        """Return the current status of the token manager.

        Returns:
            A dictionary containing:
            - has_in_memory_token: Whether an in-memory token is present.
            - in_memory_token_valid: Whether the in-memory token is currently valid.
            - in_memory_expires_at: Expiration timestamp of in-memory token (if present).
            - disk_cache_exists: Whether a disk cache file exists.
            - disk_cache_valid: Whether the disk cache contains a valid token.
            - disk_cache_expires_at: Expiration timestamp from disk cache (if readable).
            - cache_dir: The directory used for disk caching.
            - refresh_configured: Whether a refresh function is set.
        """
        result: Dict[str, Any] = {
            "has_in_memory_token": self._in_memory_cache is not None,
            "in_memory_token_valid": False,
            "in_memory_expires_at": None,
            "disk_cache_exists": self._disk_path.exists(),
            "disk_cache_valid": False,
            "disk_cache_expires_at": None,
            "cache_dir": str(self._cache_dir),
            "refresh_configured": self._refresh_func is not None,
        }

        if self._in_memory_cache is not None:
            result["in_memory_token_valid"] = self._in_memory_cache.is_valid(buffer_seconds=300)
            result["in_memory_expires_at"] = self._in_memory_cache.expires_at

        if self._disk_path.exists():
            try:
                with open(self._disk_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                token_data = TokenData.from_dict(data)
                result["disk_cache_valid"] = token_data.is_valid(buffer_seconds=300)
                result["disk_cache_expires_at"] = token_data.expires_at
            except (json.JSONDecodeError, KeyError, ValueError, OSError):
                pass

        return result

    def __repr__(self) -> str:
        """String representation of the TokenManager."""
        status = self.status
        return (
            f"<TokenManager cache_dir='{status['cache_dir']}' "
            f"in_memory_valid={status['in_memory_token_valid']} "
            f"disk_valid={status['disk_cache_valid']} "
            f"refresh_configured={status['refresh_configured']}>"
        )
