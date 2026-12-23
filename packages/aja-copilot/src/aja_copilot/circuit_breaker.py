"""
Circuit breaker implementation for authentication failures in AJA Copilot.

This module provides a thread-safe circuit breaker that tracks consecutive
HTTP 401/403 authentication failures and prevents further requests when the
circuit is open, allowing time for recovery before attempting canary probes.
"""

import asyncio
import threading
import time
import weakref
from enum import Enum
from typing import Optional


class CircuitState(Enum):
    """Represents the possible states of the circuit breaker."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreakerOpenError(Exception):
    """Raised when an operation is attempted while the circuit breaker is open."""

    def __init__(self, message: str = "Circuit breaker is open"):
        super().__init__(message)


class AuthCircuitBreaker:
    """
    A thread-safe circuit breaker for tracking authentication failures.

    This circuit breaker monitors consecutive HTTP 401 (Unauthorized) and
    403 (Forbidden) responses. After reaching a configurable threshold of
    consecutive failures, it opens the circuit to prevent further requests
    for a specified recovery timeout period. Once the timeout expires, it
    transitions to a half-open state where a single canary probe is allowed.
    If the probe succeeds, the circuit closes; if it fails, the circuit
    re-opens with a fresh timeout.

    Attributes:
        failure_threshold (int): Number of consecutive failures before opening.
        recovery_timeout (float): Seconds to wait before transitioning to half-open.
        state (CircuitState): Current state of the circuit breaker.
    """

    def __init__(
        self,
        failure_threshold: int = 3,
        recovery_timeout: float = 300.0,
    ):
        """
        Initialize the AuthCircuitBreaker.

        Args:
            failure_threshold: Number of consecutive auth failures before tripping.
            recovery_timeout: Time in seconds to remain in OPEN state before trying again.

        Raises:
            ValueError: If failure_threshold or recovery_timeout are invalid.
        """
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be at least 1")
        if recovery_timeout <= 0:
            raise ValueError("recovery_timeout must be positive")

        self._failure_threshold = failure_threshold
        self._recovery_timeout = recovery_timeout
        self._state = CircuitState.CLOSED
        self._consecutive_failures = 0
        self._opened_at: Optional[float] = None
        self._half_open_probe_in_flight = False
        self._lock = threading.Lock()
        self._async_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()

    def _get_async_lock(self) -> asyncio.Lock:
        """Return an asyncio.Lock bound to the currently running event loop."""
        loop = asyncio.get_running_loop()
        with self._lock:
            lock = self._async_locks.get(loop)
            if lock is None:
                lock = asyncio.Lock()
                self._async_locks[loop] = lock
            return lock

    @property
    def state(self) -> CircuitState:
        """Return the current state of the circuit breaker."""
        with self._lock:
            return self._get_current_state_locked()

    def _get_current_state_locked(self) -> CircuitState:
        """
        Determine the effective current state, handling automatic transition
        from OPEN to HALF_OPEN after timeout. Must be called with lock held.

        Returns:
            The current effective CircuitState.
        """
        if self._state == CircuitState.OPEN and self._opened_at is not None:
            elapsed = time.monotonic() - self._opened_at
            if elapsed >= self._recovery_timeout:
                # Transition to HALF_OPEN
                self._state = CircuitState.HALF_OPEN
                self._consecutive_failures = 0
                self._half_open_probe_in_flight = False
        return self._state

    def record_success(self) -> None:
        """
        Record a successful authentication attempt.

        If the circuit is in HALF_OPEN state, this resets it to CLOSED.
        If the circuit is already CLOSED, this resets the failure counter.
        """
        with self._lock:
            current_state = self._get_current_state_locked()
            if current_state == CircuitState.HALF_OPEN:
                # Canary probe succeeded, close the circuit
                self._state = CircuitState.CLOSED
                self._consecutive_failures = 0
                self._opened_at = None
                self._half_open_probe_in_flight = False
            elif current_state == CircuitState.CLOSED:
                # Reset failure count on success
                self._consecutive_failures = 0

    def record_failure(self) -> None:
        """
        Record an authentication failure (HTTP 401 or 403).

        Increments the consecutive failure counter. If the threshold is reached
        and the circuit is CLOSED, it trips to OPEN. If the circuit is HALF_OPEN,
        any failure immediately re-trips it to OPEN.
        """
        with self._lock:
            current_state = self._get_current_state_locked()

            if current_state == CircuitState.HALF_OPEN:
                # Failure during canary probe, re-trip to OPEN
                self._state = CircuitState.OPEN
                self._opened_at = time.monotonic()
                self._consecutive_failures = self._failure_threshold
                self._half_open_probe_in_flight = False
            elif current_state == CircuitState.CLOSED:
                self._consecutive_failures += 1
                if self._consecutive_failures >= self._failure_threshold:
                    # Trip the circuit
                    self._state = CircuitState.OPEN
                    self._opened_at = time.monotonic()
            # If already OPEN, do nothing (failures don't extend timeout)

    def release_half_open_probe(self) -> None:
        """Release an in-flight HALF_OPEN canary slot after a non-auth outcome.

        Without this, a transient 5xx, timeout, cancellation, or early stream
        close during the single HALF_OPEN canary probe leaves
        ``_half_open_probe_in_flight`` stuck True and permanently wedges the
        breaker.
        """
        with self._lock:
            if self._state == CircuitState.HALF_OPEN:
                self._half_open_probe_in_flight = False

    def _allow_request_locked(self) -> bool:
        current_state = self._get_current_state_locked()
        if current_state == CircuitState.CLOSED:
            return True
        if current_state == CircuitState.HALF_OPEN:
            if not self._half_open_probe_in_flight:
                self._half_open_probe_in_flight = True
                return True
            return False
        return False

    def allow_request(self) -> bool:
        """
        Check whether a request should be allowed based on the current circuit state.

        Returns:
            True if the request is allowed, False otherwise.
        """
        with self._lock:
            return self._allow_request_locked()

    def is_circuit_open(self) -> bool:
        """Return True if the circuit breaker is currently OPEN."""
        return self.state == CircuitState.OPEN

    async def allow_request_async(self) -> bool:
        """
        Async version of allow_request for use in asynchronous contexts.

        Returns:
            True if the request is allowed, False otherwise.
        """
        async with self._get_async_lock():
            with self._lock:
                return self._allow_request_locked()

    async def record_success_async(self) -> None:
        """Async version of record_success."""
        async with self._get_async_lock():
            self.record_success()

    async def record_failure_async(self) -> None:
        """Async version of record_failure."""
        async with self._get_async_lock():
            self.record_failure()

    def reset(self) -> None:
        """
        Manually reset the circuit breaker to CLOSED state.

        Useful for testing or administrative intervention.
        """
        with self._lock:
            self._state = CircuitState.CLOSED
            self._consecutive_failures = 0
            self._opened_at = None
            self._half_open_probe_in_flight = False

    def get_status(self) -> dict:
        """
        Return a dictionary describing the current status of the circuit breaker.

        Returns:
            A dict containing state, consecutive_failures, and opened_at info.
        """
        with self._lock:
            current_state = self._get_current_state_locked()
            result = {
                "state": current_state.value,
                "consecutive_failures": self._consecutive_failures,
                "failure_threshold": self._failure_threshold,
                "recovery_timeout": self._recovery_timeout,
            }
            if self._opened_at is not None:
                elapsed = time.monotonic() - self._opened_at
                result["time_since_open"] = round(elapsed, 2)
                result["remaining_timeout"] = max(
                    0.0, round(self._recovery_timeout - elapsed, 2)
                )
            return result

    def __repr__(self) -> str:
        """Return a string representation of the circuit breaker."""
        with self._lock:
            current_state = self._get_current_state_locked()
            return (
                f"AuthCircuitBreaker(state={current_state.value}, "
                f"failures={self._consecutive_failures}/{self._failure_threshold})"
            )
