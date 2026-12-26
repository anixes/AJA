"""
Comprehensive pytest test suite for AuthCircuitBreaker and CopilotAdapter circuit breaker integration.

Tests cover:
1. Initial state CLOSED, allow_request is True
2. 3 consecutive 401/403 failures trip state to OPEN
3. In OPEN state, allow_request is False and chat() raises CircuitBreakerOpenError without calling upstream
4. Non-auth errors (like 500 or ValueError) do not trip the circuit
5. Recovery timeout transition to HALF_OPEN allows canary request
6. Canary success closes circuit, canary failure re-trips to OPEN
7. Reset method works
"""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aja_copilot.circuit_breaker import (
    AuthCircuitBreaker,
    CircuitBreakerOpenError,
    CircuitState,
)


@pytest.fixture(autouse=True)
def mock_tos_check(monkeypatch):
    """Mock TOS check to prevent TOSAcknowledgmentRequiredError in tests."""
    monkeypatch.setenv("AJA_COPILOT_TOS_ACKNOWLEDGED", "1")
    yield


@pytest.fixture
def circuit_breaker():
    """Create a fresh AuthCircuitBreaker with default settings."""
    return AuthCircuitBreaker(failure_threshold=3, recovery_timeout=300.0)


@pytest.fixture
def fast_circuit_breaker():
    """Create an AuthCircuitBreaker with short recovery timeout for testing transitions."""
    return AuthCircuitBreaker(failure_threshold=3, recovery_timeout=0.1)


class TestAuthCircuitBreakerInitialState:
    """Test initial state of the circuit breaker."""

    def test_initial_state_is_closed(self, circuit_breaker):
        """Verify that the circuit breaker starts in CLOSED state."""
        assert circuit_breaker.state == CircuitState.CLOSED

    def test_allow_request_true_when_closed(self, circuit_breaker):
        """Verify that allow_request returns True when circuit is CLOSED."""
        assert circuit_breaker.allow_request() is True

    def test_is_circuit_open_false_when_closed(self, circuit_breaker):
        """Verify that is_circuit_open returns False when circuit is CLOSED."""
        assert circuit_breaker.is_circuit_open() is False

    def test_get_status_initial(self, circuit_breaker):
        """Verify get_status returns correct initial values."""
        status = circuit_breaker.get_status()
        assert status["state"] == "closed"
        assert status["consecutive_failures"] == 0
        assert status["failure_threshold"] == 3
        assert status["recovery_timeout"] == 300.0
        assert "time_since_open" not in status
        assert "remaining_timeout" not in status

    def test_repr_initial(self, circuit_breaker):
        """Verify string representation shows closed state."""
        repr_str = repr(circuit_breaker)
        assert "closed" in repr_str
        assert "failures=0/3" in repr_str


class TestAuthCircuitBreakerTripping:
    """Test tripping behavior on authentication failures."""

    def test_single_failure_does_not_trip(self, circuit_breaker):
        """Verify that a single auth failure does not trip the circuit."""
        circuit_breaker.record_failure()
        assert circuit_breaker.state == CircuitState.CLOSED
        assert circuit_breaker.allow_request() is True

    def test_two_failures_do_not_trip(self, circuit_breaker):
        """Verify that two consecutive auth failures do not trip the circuit."""
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        assert circuit_breaker.state == CircuitState.CLOSED
        assert circuit_breaker.allow_request() is True

    def test_three_consecutive_401_403_failures_trip_to_open(self, circuit_breaker):
        """Verify that 3 consecutive auth failures trip the circuit to OPEN."""
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        assert circuit_breaker.state == CircuitState.OPEN
        assert circuit_breaker.is_circuit_open() is True
        assert circuit_breaker.allow_request() is False

    def test_interleaved_success_resets_counter(self, circuit_breaker):
        """Verify that a success between failures resets the consecutive counter."""
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        circuit_breaker.record_success()
        # After success, counter should be reset
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        # Only 2 consecutive failures now, should still be CLOSED
        assert circuit_breaker.state == CircuitState.CLOSED
        assert circuit_breaker.allow_request() is True

    def test_non_auth_errors_do_not_trip(self, circuit_breaker):
        """Verify that non-auth errors (500, ValueError) do not affect circuit state."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock, patch
        from aja_copilot.adapter import CopilotAdapter

        adapter = CopilotAdapter(api_key="test-token")
        adapter.circuit_breaker = circuit_breaker

        err_500 = RuntimeError("Internal Server Error")
        err_500.status_code = 500
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(side_effect=err_500)

        with patch.object(adapter, "_get_client", return_value=mock_client):
            with patch("aja_copilot.tos_gate.check_tos_acknowledgment"):
                asyncio.run(adapter.chat(model="gpt-4o", messages=[{"role": "user", "content": "hi"}], retries=1))

        assert circuit_breaker.state == CircuitState.CLOSED
        assert circuit_breaker.get_status()["consecutive_failures"] == 0
        assert circuit_breaker.allow_request() is True

    def test_real_openai_compat_401_trips_breaker(self, circuit_breaker):
        """Verify HTTP 401 from AsyncOpenAI client is NOT swallowed and trips the circuit breaker."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock, patch
        from aja_copilot.adapter import CopilotAdapter

        adapter = CopilotAdapter(api_key="expired-token")
        adapter.circuit_breaker = circuit_breaker

        err_401 = RuntimeError("Unauthorized")
        err_401.status_code = 401
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(side_effect=err_401)

        with patch.object(adapter, "_get_client", return_value=mock_client):
            with patch("aja_copilot.tos_gate.check_tos_acknowledgment"):
                for _ in range(3):
                    with pytest.raises(RuntimeError):
                        asyncio.run(adapter.chat(model="gpt-4o", messages=[{"role": "user", "content": "hi"}], retries=1))

        assert circuit_breaker.state == CircuitState.OPEN
        assert circuit_breaker.allow_request() is False

    def test_more_than_threshold_failures_stays_open(self, circuit_breaker):
        """Verify that additional failures while OPEN keep it OPEN."""
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        assert circuit_breaker.state == CircuitState.OPEN
        # Additional failures should not change state
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        assert circuit_breaker.state == CircuitState.OPEN
        assert circuit_breaker.allow_request() is False


class TestAuthCircuitBreakerOpenState:
    """Test behavior when circuit is OPEN."""

    def test_allow_request_false_when_open(self, circuit_breaker):
        """Verify that allow_request returns False when circuit is OPEN."""
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        assert circuit_breaker.allow_request() is False

    def test_is_circuit_open_true_when_open(self, circuit_breaker):
        """Verify that is_circuit_open returns True when circuit is OPEN."""
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        assert circuit_breaker.is_circuit_open() is True

    def test_get_status_when_open(self, circuit_breaker):
        """Verify get_status returns correct values when OPEN."""
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        status = circuit_breaker.get_status()
        assert status["state"] == "open"
        assert status["consecutive_failures"] == 3
        assert "time_since_open" in status
        assert "remaining_timeout" in status
        assert status["remaining_timeout"] > 0


class TestAuthCircuitBreakerRecoveryTimeout:
    """Test recovery timeout and HALF_OPEN transition."""

    @pytest.mark.anyio
    async def test_transition_to_half_open_after_timeout(self, fast_circuit_breaker):
        """Verify that circuit transitions to HALF_OPEN after recovery timeout expires."""
        # Trip the circuit
        fast_circuit_breaker.record_failure()
        fast_circuit_breaker.record_failure()
        fast_circuit_breaker.record_failure()
        assert fast_circuit_breaker.state == CircuitState.OPEN

        # Wait for recovery timeout to expire
        await asyncio.sleep(0.15)

        # Should now be HALF_OPEN
        assert fast_circuit_breaker.state == CircuitState.HALF_OPEN
        assert fast_circuit_breaker.allow_request() is True

    @pytest.mark.anyio
    async def test_canary_request_allowed_in_half_open(self, fast_circuit_breaker):
        """Verify that a canary request is allowed in HALF_OPEN state."""
        fast_circuit_breaker.record_failure()
        fast_circuit_breaker.record_failure()
        fast_circuit_breaker.record_failure()
        await asyncio.sleep(0.15)

        assert fast_circuit_breaker.state == CircuitState.HALF_OPEN
        assert fast_circuit_breaker.allow_request() is True

    @pytest.mark.anyio
    async def test_canary_success_closes_circuit(self, fast_circuit_breaker):
        """Verify that successful canary probe closes the circuit."""
        fast_circuit_breaker.record_failure()
        fast_circuit_breaker.record_failure()
        fast_circuit_breaker.record_failure()
        await asyncio.sleep(0.15)

        assert fast_circuit_breaker.state == CircuitState.HALF_OPEN
        fast_circuit_breaker.record_success()
        assert fast_circuit_breaker.state == CircuitState.CLOSED
        assert fast_circuit_breaker.allow_request() is True

    @pytest.mark.anyio
    async def test_canary_failure_retrips_to_open(self, fast_circuit_breaker):
        """Verify that failed canary probe re-trips the circuit to OPEN."""
        fast_circuit_breaker.record_failure()
        fast_circuit_breaker.record_failure()
        fast_circuit_breaker.record_failure()
        await asyncio.sleep(0.15)

        assert fast_circuit_breaker.state == CircuitState.HALF_OPEN
        fast_circuit_breaker.record_failure()
        assert fast_circuit_breaker.state == CircuitState.OPEN
        assert fast_circuit_breaker.allow_request() is False

    @pytest.mark.anyio
    async def test_half_open_allows_only_one_probe(self, fast_circuit_breaker):
        """Verify that HALF_OPEN allows requests but subsequent failures re-open."""
        fast_circuit_breaker.record_failure()
        fast_circuit_breaker.record_failure()
        fast_circuit_breaker.record_failure()
        await asyncio.sleep(0.15)

        assert fast_circuit_breaker.state == CircuitState.HALF_OPEN
        assert fast_circuit_breaker.allow_request() is True

        # First failure in HALF_OPEN re-trips to OPEN
        fast_circuit_breaker.record_failure()
        assert fast_circuit_breaker.state == CircuitState.OPEN
        assert fast_circuit_breaker.allow_request() is False


class TestAuthCircuitBreakerReset:
    """Test manual reset functionality."""

    def test_reset_from_open(self, circuit_breaker):
        """Verify that reset works from OPEN state."""
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        assert circuit_breaker.state == CircuitState.OPEN

        circuit_breaker.reset()
        assert circuit_breaker.state == CircuitState.CLOSED
        assert circuit_breaker.allow_request() is True
        assert circuit_breaker.is_circuit_open() is False

    def test_reset_from_half_open(self, fast_circuit_breaker):
        """Verify that reset works from HALF_OPEN state."""
        fast_circuit_breaker.record_failure()
        fast_circuit_breaker.record_failure()
        fast_circuit_breaker.record_failure()
        time.sleep(0.15)
        assert fast_circuit_breaker.state == CircuitState.HALF_OPEN

        fast_circuit_breaker.reset()
        assert fast_circuit_breaker.state == CircuitState.CLOSED
        assert fast_circuit_breaker.allow_request() is True

    def test_reset_clears_failure_count(self, circuit_breaker):
        """Verify that reset clears the consecutive failure count."""
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        circuit_breaker.reset()
        status = circuit_breaker.get_status()
        assert status["consecutive_failures"] == 0
        assert status["state"] == "closed"

    def test_reset_from_closed(self, circuit_breaker):
        """Verify that reset on already-closed circuit is safe."""
        circuit_breaker.reset()
        assert circuit_breaker.state == CircuitState.CLOSED
        assert circuit_breaker.allow_request() is True


class TestAuthCircuitBreakerAsyncMethods:
    """Test async versions of circuit breaker methods."""

    @pytest.mark.anyio
    async def test_allow_request_async_closed(self, circuit_breaker):
        """Verify async allow_request returns True when CLOSED."""
        result = await circuit_breaker.allow_request_async()
        assert result is True

    @pytest.mark.anyio
    async def test_allow_request_async_open(self, circuit_breaker):
        """Verify async allow_request returns False when OPEN."""
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        result = await circuit_breaker.allow_request_async()
        assert result is False

    @pytest.mark.anyio
    async def test_record_success_async(self, circuit_breaker):
        """Verify async record_success works correctly."""
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        await circuit_breaker.record_success_async()
        assert circuit_breaker.state == CircuitState.CLOSED

    @pytest.mark.anyio
    async def test_record_failure_async(self, circuit_breaker):
        """Verify async record_failure trips circuit after threshold."""
        await circuit_breaker.record_failure_async()
        await circuit_breaker.record_failure_async()
        await circuit_breaker.record_failure_async()
        assert circuit_breaker.state == CircuitState.OPEN

    @pytest.mark.anyio
    async def test_async_half_open_transition(self, fast_circuit_breaker):
        """Verify async methods work with HALF_OPEN state."""
        await fast_circuit_breaker.record_failure_async()
        await fast_circuit_breaker.record_failure_async()
        await fast_circuit_breaker.record_failure_async()
        await asyncio.sleep(0.15)

        assert fast_circuit_breaker.state == CircuitState.HALF_OPEN
        result = await fast_circuit_breaker.allow_request_async()
        assert result is True

        await fast_circuit_breaker.record_success_async()
        assert fast_circuit_breaker.state == CircuitState.CLOSED


class TestCopilotAdapterCircuitBreakerIntegration:
    """Test CopilotAdapter integration with circuit breaker."""

    @pytest.mark.anyio
    async def test_chat_raises_circuit_breaker_error_when_open(self):
        """Verify that chat() raises CircuitBreakerOpenError when circuit is OPEN."""
        from aja_copilot.adapter import CopilotAdapter

        adapter = CopilotAdapter(api_key="test-key")
        assert adapter.circuit_breaker is not None

        # Trip the circuit breaker
        adapter.circuit_breaker.record_failure()
        adapter.circuit_breaker.record_failure()
        adapter.circuit_breaker.record_failure()
        assert adapter.circuit_breaker.state == CircuitState.OPEN

        # Mock the parent chat method to ensure it's NOT called
        with patch.object(
            type(adapter).__mro__[1], 'chat', new_callable=AsyncMock
        ) as mock_parent_chat:
            with pytest.raises(CircuitBreakerOpenError):
                await adapter.chat(
                    model="gpt-4o",
                    messages=[{"role": "user", "content": "hello"}],
                )
            # Verify upstream was never called
            mock_parent_chat.assert_not_called()

    @pytest.mark.anyio
    async def test_chat_records_success_on_successful_call(self):
        """Verify that chat() records success when upstream call succeeds."""
        from aja_copilot.adapter import CopilotAdapter
        from aja.orchestration.providers.base import LLMResponse

        adapter = CopilotAdapter(api_key="test-key")

        # Create a mock response
        mock_response = LLMResponse(
            content="Hello!",
            tool_calls=[],
            model="gpt-4o",
        )

        # Mock the parent chat method
        with patch.object(
            type(adapter).__mro__[1], 'chat', new_callable=AsyncMock
        ) as mock_parent_chat:
            mock_parent_chat.return_value = mock_response

            result = await adapter.chat(
                model="gpt-4o",
                messages=[{"role": "user", "content": "hello"}],
            )

            assert result.content == "Hello!"
            # Verify circuit breaker recorded success
            assert adapter.circuit_breaker.state == CircuitState.CLOSED
            assert adapter.circuit_breaker._consecutive_failures == 0

    @pytest.mark.anyio
    async def test_chat_records_failure_on_401(self):
        """Verify that chat() records failure on HTTP 401 error."""
        from aja_copilot.adapter import CopilotAdapter

        adapter = CopilotAdapter(api_key="test-key")

        # Create an exception with status_code 401
        exc = RuntimeError("Unauthorized")
        setattr(exc, "status_code", 401)

        # Mock the parent chat method to raise 401
        with patch.object(
            type(adapter).__mro__[1], 'chat', new_callable=AsyncMock
        ) as mock_parent_chat:
            mock_parent_chat.side_effect = exc

            with pytest.raises(RuntimeError):
                await adapter.chat(
                    model="gpt-4o",
                    messages=[{"role": "user", "content": "hello"}],
                )

            # Verify circuit breaker recorded failure
            assert adapter.circuit_breaker._consecutive_failures == 1
            assert adapter.circuit_breaker.state == CircuitState.CLOSED

    @pytest.mark.anyio
    async def test_chat_records_failure_on_403(self):
        """Verify that chat() records failure on HTTP 403 error."""
        from aja_copilot.adapter import CopilotAdapter

        adapter = CopilotAdapter(api_key="test-key")

        # Create an exception with status_code 403
        exc = RuntimeError("Forbidden")
        setattr(exc, "status_code", 403)

        # Mock the parent chat method to raise 403
        with patch.object(
            type(adapter).__mro__[1], 'chat', new_callable=AsyncMock
        ) as mock_parent_chat:
            mock_parent_chat.side_effect = exc

            with pytest.raises(RuntimeError):
                await adapter.chat(
                    model="gpt-4o",
                    messages=[{"role": "user", "content": "hello"}],
                )

            # Verify circuit breaker recorded failure
            assert adapter.circuit_breaker._consecutive_failures == 1
            assert adapter.circuit_breaker.state == CircuitState.CLOSED

    @pytest.mark.anyio
    async def test_chat_does_not_record_failure_on_500(self):
        """Verify that chat() does NOT record failure on HTTP 500 error."""
        from aja_copilot.adapter import CopilotAdapter

        adapter = CopilotAdapter(api_key="test-key")

        # Create an exception with status_code 500
        exc = RuntimeError("Internal Server Error")
        setattr(exc, "status_code", 500)

        # Mock the parent chat method to raise 500
        with patch.object(
            type(adapter).__mro__[1], 'chat', new_callable=AsyncMock
        ) as mock_parent_chat:
            mock_parent_chat.side_effect = exc

            with pytest.raises(RuntimeError):
                await adapter.chat(
                    model="gpt-4o",
                    messages=[{"role": "user", "content": "hello"}],
                )

            # Verify circuit breaker did NOT record failure
            assert adapter.circuit_breaker._consecutive_failures == 0
            assert adapter.circuit_breaker.state == CircuitState.CLOSED

    @pytest.mark.anyio
    async def test_chat_does_not_record_failure_on_valueerror(self):
        """Verify that chat() does NOT record failure on ValueError."""
        from aja_copilot.adapter import CopilotAdapter

        adapter = CopilotAdapter(api_key="test-key")

        # Mock the parent chat method to raise ValueError
        with patch.object(
            type(adapter).__mro__[1], 'chat', new_callable=AsyncMock
        ) as mock_parent_chat:
            mock_parent_chat.side_effect = ValueError("Invalid input")

            with pytest.raises(ValueError):
                await adapter.chat(
                    model="gpt-4o",
                    messages=[{"role": "user", "content": "hello"}],
                )

            # Verify circuit breaker did NOT record failure
            assert adapter.circuit_breaker._consecutive_failures == 0
            assert adapter.circuit_breaker.state == CircuitState.CLOSED

    @pytest.mark.anyio
    async def test_three_401_failures_trip_circuit_via_adapter(self):
        """Verify that 3 consecutive 401 failures through adapter trip the circuit."""
        from aja_copilot.adapter import CopilotAdapter

        adapter = CopilotAdapter(api_key="test-key")

        exc = RuntimeError("Unauthorized")
        setattr(exc, "status_code", 401)

        with patch.object(
            type(adapter).__mro__[1], 'chat', new_callable=AsyncMock
        ) as mock_parent_chat:
            mock_parent_chat.side_effect = exc

            # Make 3 calls that fail with 401
            for _ in range(3):
                with pytest.raises(RuntimeError):
                    await adapter.chat(
                        model="gpt-4o",
                        messages=[{"role": "user", "content": "hello"}],
                    )

            # Circuit should now be OPEN
            assert adapter.circuit_breaker.state == CircuitState.OPEN
            assert adapter.is_circuit_open() is True

    @pytest.mark.anyio
    async def test_fourth_call_raises_circuit_breaker_error(self):
        """Verify that after circuit opens, next chat() raises CircuitBreakerOpenError."""
        from aja_copilot.adapter import CopilotAdapter

        adapter = CopilotAdapter(api_key="test-key")

        exc = RuntimeError("Unauthorized")
        setattr(exc, "status_code", 401)

        with patch.object(
            type(adapter).__mro__[1], 'chat', new_callable=AsyncMock
        ) as mock_parent_chat:
            mock_parent_chat.side_effect = exc

            # Trip the circuit with 3 failures
            for _ in range(3):
                with pytest.raises(RuntimeError):
                    await adapter.chat(
                        model="gpt-4o",
                        messages=[{"role": "user", "content": "hello"}],
                    )

            assert adapter.circuit_breaker.state == CircuitState.OPEN

            # Fourth call should raise CircuitBreakerOpenError without calling upstream
            mock_parent_chat.reset_mock()
            with pytest.raises(CircuitBreakerOpenError):
                await adapter.chat(
                    model="gpt-4o",
                    messages=[{"role": "user", "content": "hello"}],
                )
            mock_parent_chat.assert_not_called()

    @pytest.mark.anyio
    async def test_mixed_errors_only_auth_failures_count(self):
        """Verify that mixed errors only count auth failures toward threshold."""
        from aja_copilot.adapter import CopilotAdapter

        adapter = CopilotAdapter(api_key="test-key")

        exc_401 = RuntimeError("Unauthorized")
        setattr(exc_401, "status_code", 401)

        exc_500 = RuntimeError("Server Error")
        setattr(exc_500, "status_code", 500)

        with (
            patch.object(adapter, "_refresh_auth_locked", new_callable=AsyncMock, return_value=False),
            patch.object(type(adapter).__mro__[1], 'chat', new_callable=AsyncMock) as mock_parent_chat,
        ):
            # Sequence: 401, 500, 401, 500, 401 -> should trip after 3rd 401
            side_effects = [exc_401, exc_500, exc_401, exc_500, exc_401]
            mock_parent_chat.side_effect = side_effects

            for i, expected_exc in enumerate(side_effects):
                with pytest.raises(type(expected_exc)):
                    await adapter.chat(
                        model="gpt-4o",
                        messages=[{"role": "user", "content": f"msg {i}"}],
                    )

            # After 3 auth failures (401s), circuit should be OPEN
            assert adapter.circuit_breaker.state == CircuitState.OPEN

    @pytest.mark.anyio
    async def test_success_between_failures_resets_counter(self):
        """Verify that a success between failures resets the consecutive counter."""
        from aja_copilot.adapter import CopilotAdapter
        from aja.orchestration.providers.base import LLMResponse

        adapter = CopilotAdapter(api_key="test-key")

        exc_401 = RuntimeError("Unauthorized")
        setattr(exc_401, "status_code", 401)

        mock_response = LLMResponse(content="OK", tool_calls=[], model="gpt-4o")

        with (
            patch.object(adapter, "_refresh_auth_locked", new_callable=AsyncMock, return_value=False),
            patch.object(type(adapter).__mro__[1], 'chat', new_callable=AsyncMock) as mock_parent_chat,
        ):
            # Two failures, then success, then two more failures - should NOT trip
            mock_parent_chat.side_effect = [
                exc_401,
                exc_401,
                mock_response,
                exc_401,
                exc_401,
            ]

            for i in range(5):
                try:
                    await adapter.chat(
                        model="gpt-4o",
                        messages=[{"role": "user", "content": f"msg {i}"}],
                    )
                except RuntimeError:
                    pass

            # Circuit should still be CLOSED because success reset the counter
            assert adapter.circuit_breaker.state == CircuitState.CLOSED
            assert adapter.circuit_breaker._consecutive_failures == 2

    @pytest.mark.anyio
    async def test_responses_api_path_with_circuit_breaker(self):
        """Verify circuit breaker works with Responses API path (Claude models)."""
        from aja_copilot.adapter import CopilotAdapter

        adapter = CopilotAdapter(api_key="test-key")

        exc_401 = RuntimeError("Unauthorized")
        setattr(exc_401, "status_code", 401)

        # Use a Claude model which triggers responses API path
        with patch.object(
            adapter, '_chat_responses_api', new_callable=AsyncMock
        ) as mock_responses_chat:
            mock_responses_chat.side_effect = exc_401

            for _ in range(3):
                with pytest.raises(RuntimeError):
                    await adapter.chat(
                        model="claude-3.5-sonnet",
                        messages=[{"role": "user", "content": "hello"}],
                    )

            assert adapter.circuit_breaker.state == CircuitState.OPEN

            # Next call should raise CircuitBreakerOpenError
            mock_responses_chat.reset_mock()
            with pytest.raises(CircuitBreakerOpenError):
                await adapter.chat(
                    model="claude-3.5-sonnet",
                    messages=[{"role": "user", "content": "hello"}],
                )
            mock_responses_chat.assert_not_called()

    @pytest.mark.anyio
    async def test_recovery_timeout_allows_canary_via_adapter(self):
        """Verify that after timeout expires, circuit becomes HALF_OPEN and allows canary request."""
        from aja_copilot.adapter import CopilotAdapter
        from aja.orchestration.providers.base import LLMResponse

        adapter = CopilotAdapter(api_key="test-key")
        adapter.circuit_breaker._recovery_timeout = 0.05

        # Trip the circuit
        for _ in range(3):
            adapter.circuit_breaker.record_failure()
        assert adapter.circuit_breaker.state == CircuitState.OPEN
        assert adapter.is_circuit_open() is True

        # Wait for timeout to expire
        await asyncio.sleep(0.06)
        assert adapter.circuit_breaker.state == CircuitState.HALF_OPEN
        assert adapter.is_circuit_open() is False

        # Canary request should succeed and close the circuit
        mock_response = LLMResponse(content="Canary OK", tool_calls=[], model="gpt-4o")
        with patch.object(type(adapter).__mro__[1], "chat", new_callable=AsyncMock) as mock_chat:
            mock_chat.return_value = mock_response
            resp = await adapter.chat(model="gpt-4o", messages=[{"role": "user", "content": "canary"}])
            assert resp.content == "Canary OK"
            assert adapter.circuit_breaker.state == CircuitState.CLOSED

    @pytest.mark.anyio
    async def test_half_open_canary_released_on_non_auth_error(self):
        """Transient 5xx/non-auth failure during HALF_OPEN canary must not wedge the breaker."""
        from aja_copilot.adapter import CopilotAdapter
        from aja.orchestration.providers.base import LLMResponse

        adapter = CopilotAdapter(api_key="test-key")
        adapter.circuit_breaker._failure_threshold = 1
        adapter.circuit_breaker._recovery_timeout = 0.02
        adapter.circuit_breaker.record_failure()
        await asyncio.sleep(0.03)
        assert adapter.circuit_breaker.state == CircuitState.HALF_OPEN

        exc_500 = RuntimeError("Internal server error")
        setattr(exc_500, "status_code", 500)
        ok_resp = LLMResponse(content="recovered", tool_calls=[], model="gpt-4o")

        with patch.object(type(adapter).__mro__[1], "chat", new_callable=AsyncMock) as mock_chat:
            mock_chat.side_effect = [exc_500, ok_resp]
            with pytest.raises(RuntimeError, match="Internal server error"):
                await adapter.chat(model="gpt-4o", messages=[{"role": "user", "content": "canary1"}])

            # Probe slot must be released so the next canary can run instead of
            # raising CircuitBreakerOpenError forever.
            resp = await adapter.chat(model="gpt-4o", messages=[{"role": "user", "content": "canary2"}])
            assert resp.content == "recovered"
            assert adapter.circuit_breaker.state == CircuitState.CLOSED

    @pytest.mark.anyio
    async def test_stream_accepts_tools_normalizes_model_and_avoids_double_gate(self):
        """CopilotAdapter.stream() must not TypeError on tools/extra_body and must
        not double-gate HALF_OPEN canaries when falling back to non-streamed chat."""
        from types import SimpleNamespace
        from aja_copilot.adapter import CopilotAdapter
        from aja.orchestration.providers.base import LLMResponse

        adapter = CopilotAdapter(api_key="test-key")
        adapter.circuit_breaker._failure_threshold = 1
        adapter.circuit_breaker._recovery_timeout = 0.02
        adapter.circuit_breaker.record_failure()
        await asyncio.sleep(0.03)

        # Case 1: streaming with model prefix succeeds
        async def _fake_stream():
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="hi "))]
            )
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="there"))]
            )

        fake_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=AsyncMock(return_value=_fake_stream()))
            )
        )
        with patch.object(adapter, "_get_client", return_value=fake_client):
            chunks = [
                c
                async for c in adapter.stream(
                    model="copilot:gpt-4o",
                    messages=[{"role": "user", "content": "hello"}],
                )
            ]
        assert "".join(chunks) == "hi there"
        assert fake_client.chat.completions.create.await_args.kwargs["model"] == "gpt-4o"
        assert adapter.circuit_breaker.state == CircuitState.CLOSED

        # Case 2: HALF_OPEN stream error falls back to _chat_ungated without double-gating
        adapter.circuit_breaker.record_failure()
        await asyncio.sleep(0.03)
        failing_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=AsyncMock(side_effect=RuntimeError("stream unsupported")))
            )
        )
        with (
            patch.object(adapter, "_get_client", return_value=failing_client),
            patch.object(
                type(adapter).__mro__[1],
                "chat",
                new_callable=AsyncMock,
                return_value=LLMResponse(content="fallback ok", tool_calls=[], model="gpt-4o"),
            ),
        ):
            chunks = [
                c
                async for c in adapter.stream(
                    model="copilot:gpt-4o",
                    messages=[{"role": "user", "content": "fallback"}],
                )
            ]
        assert chunks == ["fallback ok"]
        assert adapter.circuit_breaker.state == CircuitState.CLOSED

        # Case 3: passing tools / extra_body does not raise TypeError
        with patch.object(
            type(adapter).__mro__[1],
            "chat",
            new_callable=AsyncMock,
            return_value=LLMResponse(content="tools ok", tool_calls=[], model="gpt-4o"),
        ):
            chunks = [
                c
                async for c in adapter.stream(
                    model="copilot:gpt-4o",
                    messages=[{"role": "user", "content": "use tool"}],
                    tools=[{"type": "function", "function": {"name": "ping", "parameters": {}}}],
                    extra_body={"seed": 42},
                )
            ]
        assert chunks == ["tools ok"]

    @pytest.mark.anyio
    async def test_stream_retries_once_on_401_after_refresh(self):
        from aja_copilot.adapter import CopilotAdapter

        adapter = CopilotAdapter(api_key="old-key")
        exc_401 = RuntimeError("Unauthorized")
        setattr(exc_401, "status_code", 401)

        class _Chunk:
            def __init__(self, text):
                self.choices = [type("C", (), {"delta": type("D", (), {"content": text})()})()]

        async def _good_stream():
            yield _Chunk("reauth ")
            yield _Chunk("ok")

        create_mock = AsyncMock(side_effect=[exc_401, _good_stream()])
        fake_client = type(
            "FakeClient",
            (),
            {"chat": type("Chat", (), {"completions": type("Comp", (), {"create": create_mock})()})()},
        )()

        async def _fake_refresh():
            adapter.api_key = "fresh-key"
            return True

        with (
            patch.object(adapter, "_get_client", return_value=fake_client),
            patch.object(adapter, "_refresh_auth_locked", side_effect=_fake_refresh) as refresh_mock,
        ):
            chunks = [
                c
                async for c in adapter.stream(
                    model="copilot:gpt-4o",
                    messages=[{"role": "user", "content": "hi"}],
                )
            ]

        assert chunks == ["reauth ", "ok"]
        assert refresh_mock.call_count == 1
        assert create_mock.call_count == 2
        assert adapter.circuit_breaker.state == CircuitState.CLOSED

    def test_is_auth_error_ignores_bare_numeric_substrings(self):
        from aja_copilot.adapter import _is_auth_error

        assert _is_auth_error(RuntimeError("Connection refused on port 40123")) is False
        assert _is_auth_error(RuntimeError("Payload size 403 bytes exceeded")) is False
        err_500 = RuntimeError("Error code: 401 in upstream body")
        setattr(err_500, "status_code", 500)
        assert _is_auth_error(err_500) is False
        assert _is_auth_error(RuntimeError("Error code: 401 - Unauthorized")) is True
        err_403 = RuntimeError("forbidden")
        setattr(err_403, "status_code", 403)
        assert _is_auth_error(err_403) is True

    def test_token_manager_invalidate_prevents_disk_resurrection(self, tmp_path):
        import time
        from aja_copilot.token_manager import TokenData, TokenManager

        tm = TokenManager(cache_dir=str(tmp_path))
        tok = TokenData(access_token="stale-tok", expires_at=time.time() + 3600)
        gen_before = tm._generation
        tm.invalidate()
        saved = tm._save_to_disk(tok, expected_generation=gen_before)
        assert saved is False
        assert not tm._disk_path.exists()
        assert tm._in_memory_cache is None

    def test_circuit_breaker_async_lock_binds_per_event_loop(self):
        cb = AuthCircuitBreaker(failure_threshold=2, recovery_timeout=1.0)

        async def _use():
            assert await cb.allow_request_async() is True
            await cb.record_failure_async()
            await cb.record_success_async()

        asyncio.run(_use())
        asyncio.run(_use())
        assert cb.state == CircuitState.CLOSED


class TestCopilotStreamingEventsAndResponsesApi:
    """Tests for CopilotAdapter.stream_events, multi-turn tool messages, and /v1/responses."""

    @pytest.mark.anyio
    async def test_stream_preserves_tool_calls_and_tool_call_id(self):
        from types import SimpleNamespace
        from aja_copilot.adapter import CopilotAdapter

        adapter = CopilotAdapter(api_key="test-key")
        messages = [
            {"role": "user", "content": "run ping"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "tc1", "type": "function", "function": {"name": "ping", "arguments": "{}"}}
                ],
            },
            {"role": "tool", "tool_call_id": "tc1", "content": "pong"},
        ]

        async def _stream():
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="done"))])

        create_mock = AsyncMock(return_value=_stream())
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
        )
        with patch.object(adapter, "_get_client", return_value=fake_client):
            chunks = [c async for c in adapter.stream(model="copilot:gpt-4o", messages=messages)]

        assert chunks == ["done"]
        sent = create_mock.await_args.kwargs["messages"]
        assert sent[2]["tool_calls"][0]["id"] == "tc1"
        assert sent[3]["tool_call_id"] == "tc1"

    @pytest.mark.anyio
    async def test_stream_events_streams_chat_completions_with_tools_and_extra_body(self):
        from types import SimpleNamespace
        from aja_copilot.adapter import CopilotAdapter

        adapter = CopilotAdapter(api_key="test-key")
        tools = [{"type": "function", "function": {"name": "ping", "parameters": {}}}]

        async def _stream():
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            reasoning_content="think ",
                            content="ok ",
                            tool_calls=[
                                SimpleNamespace(
                                    index=0,
                                    id="c1",
                                    function=SimpleNamespace(name="ping", arguments='{"a":'),
                                )
                            ],
                        ),
                        finish_reason=None,
                    )
                ],
                usage=None,
            )
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            reasoning_content=None,
                            content=None,
                            tool_calls=[
                                SimpleNamespace(
                                    index=0,
                                    id=None,
                                    function=SimpleNamespace(name=None, arguments="1}"),
                                )
                            ],
                        ),
                        finish_reason="tool_calls",
                    )
                ],
                usage=None,
            )
            yield SimpleNamespace(
                choices=[],
                usage=SimpleNamespace(prompt_tokens=8, completion_tokens=4, total_tokens=12),
            )

        create_mock = AsyncMock(return_value=_stream())
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
        )
        with (
            patch.object(adapter, "_get_client", return_value=fake_client),
            patch.object(adapter, "_chat_ungated", side_effect=AssertionError("must stream directly")),
        ):
            events = [
                ev
                async for ev in adapter.stream_events(
                    model="copilot:gpt-4o",
                    messages=[{"role": "user", "content": "hi"}],
                    tools=tools,
                    extra_body={"seed": 42},
                )
            ]

        assert events == [
            {"type": "thinking", "delta": "think "},
            {"type": "text", "delta": "ok "},
            {
                "type": "tool_call",
                "tool_calls": [{"id": "c1", "name": "ping", "arguments": '{"a":1}'}],
            },
            {
                "type": "usage",
                "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12},
            },
            {"type": "done", "finish_reason": "tool_calls"},
        ]
        kw = create_mock.await_args.kwargs
        assert kw["tools"] == tools
        assert kw["extra_body"] == {"seed": 42}
        assert kw["stream_options"] == {"include_usage": True}

    @pytest.mark.anyio
    async def test_stream_events_responses_api_and_tool_role_usage_translation(self):
        from aja_copilot.adapter import CopilotAdapter

        adapter = CopilotAdapter(api_key="test-key")
        captured = {}

        class _FakeResp:
            status = 200

            async def json(self):
                return {
                    "output": [
                        {"type": "message", "content": [{"type": "output_text", "text": "result text"}]},
                    ],
                    "usage": {"input_tokens": 20, "output_tokens": 5, "total_tokens": 25},
                }

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        def _fake_post(url, json=None, headers=None):
            captured["url"] = url
            captured["json"] = json
            return _FakeResp()

        fake_session = MagicMock()
        fake_session.post = MagicMock(side_effect=_fake_post)

        messages = [
            {"role": "user", "content": "use tool"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "fc_1", "type": "function", "function": {"name": "ping", "arguments": "{}"}}
                ],
            },
            {"role": "tool", "tool_call_id": "fc_1", "content": "pong"},
        ]

        with patch.object(adapter, "_get_http_session", new_callable=AsyncMock, return_value=fake_session):
            events = [
                ev
                async for ev in adapter.stream_events(
                    model="copilot:claude-3.5-sonnet",
                    messages=messages,
                )
            ]

        assert captured["url"].endswith("/v1/responses")
        assert captured["json"]["input"][1] == {
            "type": "function_call",
            "call_id": "fc_1",
            "name": "ping",
            "arguments": "{}",
        }
        assert captured["json"]["input"][2] == {
            "type": "function_call_output",
            "call_id": "fc_1",
            "output": "pong",
        }
        assert events == [
            {"type": "text", "delta": "result text"},
            {
                "type": "usage",
                "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
            },
            {"type": "done", "finish_reason": "stop"},
        ]

    @pytest.mark.anyio
    async def test_stream_events_auth_refresh_400_retry_and_canary_settlement(self):
        from types import SimpleNamespace
        from aja_copilot.adapter import CopilotAdapter

        # 1. Single 401 refresh before first yield succeeds and closes HALF_OPEN canary
        adapter = CopilotAdapter(api_key="old-key")
        adapter.circuit_breaker._failure_threshold = 1
        adapter.circuit_breaker._recovery_timeout = 0.02
        adapter.circuit_breaker.record_failure()
        await asyncio.sleep(0.03)

        exc_401 = RuntimeError("Unauthorized")
        setattr(exc_401, "status_code", 401)
        exc_400 = RuntimeError("stream_options unsupported")
        setattr(exc_400, "status_code", 400)

        async def _ok_stream():
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="ok"), finish_reason="stop")],
                usage=None,
            )

        create_mock = AsyncMock(side_effect=[exc_401, exc_400, _ok_stream()])
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
        )

        async def _fake_refresh():
            adapter.api_key = "fresh-key"
            return True

        with (
            patch.object(adapter, "_get_client", return_value=fake_client),
            patch.object(adapter, "_refresh_auth_locked", side_effect=_fake_refresh) as refresh_mock,
        ):
            events = [
                ev
                async for ev in adapter.stream_events(
                    model="gpt-4o",
                    messages=[{"role": "user", "content": "hi"}],
                )
            ]

        assert events == [
            {"type": "text", "delta": "ok"},
            {"type": "done", "finish_reason": "stop"},
        ]
        assert refresh_mock.call_count == 1
        assert create_mock.call_count == 3
        assert "stream_options" not in create_mock.call_args_list[2].kwargs
        assert adapter.circuit_breaker.state == CircuitState.CLOSED

        # 2. Partial yield error releases HALF_OPEN canary and does NOT refresh or double-reply
        adapter.circuit_breaker.record_failure()
        await asyncio.sleep(0.03)

        async def _partial_fail():
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="half"), finish_reason=None)],
                usage=None,
            )
            err = RuntimeError("boom")
            setattr(err, "status_code", 500)
            raise err

        partial_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=_partial_fail())))
        )
        with (
            patch.object(adapter, "_get_client", return_value=partial_client),
            patch.object(adapter, "_refresh_auth_locked", new_callable=AsyncMock) as refresh_mock2,
            patch.object(adapter, "_chat_ungated", new_callable=AsyncMock) as fallback_mock,
        ):
            with pytest.raises(RuntimeError, match="boom"):
                _ = [
                    ev
                    async for ev in adapter.stream_events(
                        model="gpt-4o",
                        messages=[{"role": "user", "content": "hi"}],
                    )
                ]
            refresh_mock2.assert_not_called()
            fallback_mock.assert_not_called()
        assert adapter.circuit_breaker.state == CircuitState.HALF_OPEN
        assert adapter.circuit_breaker._half_open_probe_in_flight is False

        # 3. Auth failure inside _chat_ungated fallback is NOT double-counted
        adapter2 = CopilotAdapter(api_key="bad-key")
        err_500 = RuntimeError("no stream")
        setattr(err_500, "status_code", 500)
        err_401_fb = RuntimeError("Unauthorized")
        setattr(err_401_fb, "status_code", 401)
        fail_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=err_500)))
        )
        with (
            patch.object(adapter2, "_get_client", return_value=fail_client),
            patch.object(type(adapter2).__mro__[1], "chat", new_callable=AsyncMock, side_effect=err_401_fb),
        ):
            with pytest.raises(RuntimeError, match="Unauthorized"):
                _ = [
                    ev
                    async for ev in adapter2.stream_events(
                        model="gpt-4o",
                        messages=[{"role": "user", "content": "hi"}],
                    )
                ]
        assert adapter2.circuit_breaker._consecutive_failures == 1

    @pytest.mark.anyio
    async def test_stream_events_edge_cases_auth_refresh_and_midstream_cancel(self):
        from pathlib import Path
        from types import SimpleNamespace
        from aja_copilot.adapter import CopilotAdapter

        # 1. Auth error on second attempt after refresh raises & records 1 failure
        adapter = CopilotAdapter(api_key="old-key")
        exc_401 = RuntimeError("Unauthorized")
        setattr(exc_401, "status_code", 401)
        create_mock = AsyncMock(side_effect=[exc_401, exc_401])
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
        )

        async def _change_key():
            adapter.api_key = "new-key"
            return True

        with (
            patch.object(adapter, "_get_client", return_value=fake_client),
            patch.object(adapter, "_refresh_auth_locked", side_effect=_change_key) as refresh_mock,
        ):
            with pytest.raises(RuntimeError, match="Unauthorized"):
                _ = [ev async for ev in adapter.stream_events(model="gpt-4o", messages=[{"role": "user", "content": "hi"}])]
        assert refresh_mock.call_count == 1
        assert create_mock.call_count == 2
        assert adapter.circuit_breaker._consecutive_failures == 1

        # 2. _refresh_auth_locked returning True with unchanged api_key does not retry
        adapter2 = CopilotAdapter(api_key="same-key")
        create_mock2 = AsyncMock(side_effect=[exc_401])
        fake_client2 = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock2))
        )
        with (
            patch.object(adapter2, "_get_client", return_value=fake_client2),
            patch.object(adapter2, "_refresh_auth_locked", new_callable=AsyncMock, return_value=True) as refresh_mock2,
        ):
            with pytest.raises(RuntimeError, match="Unauthorized"):
                _ = [ev async for ev in adapter2.stream_events(model="gpt-4o", messages=[{"role": "user", "content": "hi"}])]
        assert refresh_mock2.call_count == 1
        assert create_mock2.call_count == 1
        assert adapter2.circuit_breaker._consecutive_failures == 1

        # 3. Consumer cancelling/closing generator mid-stream releases HALF_OPEN probe
        adapter3 = CopilotAdapter(api_key="test-key")
        adapter3.circuit_breaker._failure_threshold = 1
        adapter3.circuit_breaker._recovery_timeout = 0.02
        adapter3.circuit_breaker.record_failure()
        await asyncio.sleep(0.03)

        async def _two_chunks():
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="first"), finish_reason=None)], usage=None)
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="second"), finish_reason="stop")], usage=None)

        cancel_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=_two_chunks())))
        )
        with patch.object(adapter3, "_get_client", return_value=cancel_client):
            agen = adapter3.stream_events(model="gpt-4o", messages=[{"role": "user", "content": "hi"}])
            first_ev = await agen.__anext__()
            assert first_ev == {"type": "text", "delta": "first"}
            assert adapter3.circuit_breaker._half_open_probe_in_flight is True
            await agen.aclose()
        assert adapter3.circuit_breaker.state == CircuitState.HALF_OPEN
        assert adapter3.circuit_breaker._half_open_probe_in_flight is False

        # 4. HTTP 400 via .status attr (aiohttp-style) retries without stream_options
        err_400 = RuntimeError("bad stream_options")
        setattr(err_400, "status", 400)

        async def _ok_stream():
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="ok"), finish_reason="stop")], usage=None)

        create_400 = AsyncMock(side_effect=[err_400, _ok_stream()])
        client_400 = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create_400)))
        with patch.object(adapter3, "_get_client", return_value=client_400):
            evs = [ev async for ev in adapter3.stream_events(model="gpt-4o", messages=[{"role": "user", "content": "hi"}])]
        assert evs == [{"type": "text", "delta": "ok"}, {"type": "done", "finish_reason": "stop"}]
        assert create_400.call_count == 2
        assert "stream_options" not in create_400.call_args_list[1].kwargs

        # 5. _chat_responses_api handles None/non-JSON-serializable tool content and None assistant content
        captured = {}

        class _FakeResp:
            status = 200

            async def json(self):
                return {"output": [{"type": "message", "content": [{"type": "output_text", "text": "done"}]}]}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        def _fake_post(url, json=None, headers=None):
            captured["json"] = json
            return _FakeResp()

        fake_session = MagicMock()
        fake_session.post = MagicMock(side_effect=_fake_post)
        with patch.object(adapter, "_get_http_session", new_callable=AsyncMock, return_value=fake_session):
            _ = [
                ev
                async for ev in adapter.stream_events(
                    model="copilot:claude-3.5-sonnet",
                    messages=[
                        {"role": "assistant", "content": None, "tool_calls": []},
                        {"role": "tool", "tool_call_id": "tc_none", "content": None},
                        {"role": "tool", "tool_call_id": "tc_path", "content": {"p": Path("foo.py")}},
                    ],
                )
            ]
        assert captured["json"]["input"][0]["content"][0]["text"] == ""
        assert captured["json"]["input"][1] == {"type": "function_call_output", "call_id": "tc_none", "output": ""}
        assert captured["json"]["input"][2] == {"type": "function_call_output", "call_id": "tc_path", "output": '{"p": "foo.py"}'}

    @pytest.mark.anyio
    async def test_responses_api_403_no_double_post_and_refresh_returns_false_on_unchanged_raw(self):
        """403 on Responses API must not double-POST when refresh fails or key is unchanged."""
        from aja_copilot.adapter import CopilotAdapter

        class _Resp403:
            status = 403

            async def text(self):
                return "Forbidden"

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        # 1. _refresh_copilot_auth() returns False when exchange falls back to unchanged raw token
        adapter_raw = CopilotAdapter(api_key="gho_stale_raw", token_is_exchanged=True)
        sentinel_raw = object()
        adapter_raw._client = sentinel_raw
        with (
            patch("aja_copilot.auth.invalidate_copilot_cache"),
            patch("aja_copilot.auth.resolve_copilot_token", return_value=("gho_stale_raw", "env")),
            patch("aja_copilot.auth.get_copilot_api_token", return_value="gho_stale_raw"),
        ):
            assert adapter_raw._refresh_copilot_auth() is False
            assert adapter_raw.api_key == "gho_stale_raw"
            assert adapter_raw._client is sentinel_raw

        # 2. _refresh_copilot_auth() returns False when exchange fails and returns a *different* raw token
        adapter_rot_fail = CopilotAdapter(api_key="tid=old;exp=1;proxy-ep=a")
        sentinel_rot = object()
        adapter_rot_fail._client = sentinel_rot
        with (
            patch("aja_copilot.auth.invalidate_copilot_cache"),
            patch("aja_copilot.auth.resolve_copilot_token", return_value=("gho_other_raw", "env")),
            patch("aja_copilot.auth.get_copilot_api_token", return_value="gho_other_raw"),
        ):
            assert adapter_rot_fail._refresh_copilot_auth() is False
            assert adapter_rot_fail.api_key == "tid=old;exp=1;proxy-ep=a"
            assert adapter_rot_fail._client is sentinel_rot

        # 2b. _refresh_copilot_auth() returns False and preserves _client on unchanged API token
        adapter_same_jwt = CopilotAdapter(api_key="tid=old;exp=1;proxy-ep=a")
        sentinel_jwt = object()
        adapter_same_jwt._client = sentinel_jwt
        with (
            patch("aja_copilot.auth.invalidate_copilot_cache"),
            patch("aja_copilot.auth.resolve_copilot_token", return_value=("tid=old;exp=1;proxy-ep=a", "env")),
            patch("aja_copilot.auth.get_copilot_api_token", return_value="tid=old;exp=1;proxy-ep=a"),
        ):
            assert adapter_same_jwt._refresh_copilot_auth() is False
            assert adapter_same_jwt._client is sentinel_jwt

        # 3. _refresh_copilot_auth() returns True when exchange yields a fresh API token
        adapter_ok = CopilotAdapter(api_key="tid=old;exp=1;proxy-ep=a")
        with (
            patch("aja_copilot.auth.invalidate_copilot_cache"),
            patch("aja_copilot.auth.resolve_copilot_token", return_value=("ghu_good", ".env")),
            patch("aja_copilot.auth.get_copilot_api_token", return_value="tid=new;exp=9;proxy-ep=a"),
        ):
            assert adapter_ok._refresh_copilot_auth() is True
            assert adapter_ok.api_key == "tid=new;exp=9;proxy-ep=a"

        # 4. _chat_responses_api() sends only 1 POST on 403 when _refresh_auth_locked returns True with unchanged key
        adapter_same = CopilotAdapter(api_key="same-key", token_is_exchanged=True)
        post_same = MagicMock(side_effect=lambda *a, **kw: _Resp403())
        session_same = MagicMock(post=post_same)
        with (
            patch.object(adapter_same, "_get_http_session", new_callable=AsyncMock, return_value=session_same),
            patch.object(adapter_same, "_refresh_auth_locked", new_callable=AsyncMock, return_value=True) as ref_same,
        ):
            with pytest.raises(RuntimeError, match="403"):
                await adapter_same._chat_responses_api(
                    model="claude-3.5-sonnet",
                    messages=[{"role": "user", "content": "hi"}],
                    system="",
                    tools=None,
                    temperature=None,
                    extra_body=None,
                    retries=3,
                )
        assert post_same.call_count == 1
        assert ref_same.call_count == 1

        # 5. _chat_responses_api() sends only 1 POST on 403 when _refresh_auth_locked returns False
        adapter_fail = CopilotAdapter(api_key="stale-key", token_is_exchanged=True)
        post_fail = MagicMock(side_effect=lambda *a, **kw: _Resp403())
        session_fail = MagicMock(post=post_fail)
        with (
            patch.object(adapter_fail, "_get_http_session", new_callable=AsyncMock, return_value=session_fail),
            patch.object(adapter_fail, "_refresh_auth_locked", new_callable=AsyncMock, return_value=False) as ref_fail,
        ):
            with pytest.raises(RuntimeError, match="403"):
                await adapter_fail._chat_responses_api(
                    model="claude-3.5-sonnet",
                    messages=[{"role": "user", "content": "hi"}],
                    system="",
                    tools=None,
                    temperature=None,
                    extra_body=None,
                    retries=3,
                )
        assert post_fail.call_count == 1
        assert ref_fail.call_count == 1

        # 6. _chat_responses_api() retries once (2 POSTs total) when refresh returns a genuinely new key
        adapter_new = CopilotAdapter(api_key="old-key", token_is_exchanged=True)
        post_new = MagicMock(side_effect=lambda *a, **kw: _Resp403())
        session_new = MagicMock(post=post_new)

        async def _swap_key():
            adapter_new.api_key = "new-key"
            return True

        with (
            patch.object(adapter_new, "_get_http_session", new_callable=AsyncMock, return_value=session_new),
            patch.object(adapter_new, "_refresh_auth_locked", side_effect=_swap_key) as ref_new,
        ):
            with pytest.raises(RuntimeError, match="403"):
                await adapter_new._chat_responses_api(
                    model="claude-3.5-sonnet",
                    messages=[{"role": "user", "content": "hi"}],
                    system="",
                    tools=None,
                    temperature=None,
                    extra_body=None,
                    retries=3,
                )
        assert post_new.call_count == 2
        assert ref_new.call_count == 1

        # 7. _chat_responses_api() handles 429 -> 403 -> refreshed 200
        class _RespAny:
            def __init__(self, status: int, body=None, text: str = ""):
                self.status = status
                self._body = body or {}
                self._text = text

            async def text(self):
                return self._text

            async def json(self):
                return self._body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        adapter_mix = CopilotAdapter(api_key="old-key", token_is_exchanged=True)
        seq = [
            _RespAny(429, text="rate limited"),
            _RespAny(403, text="expired"),
            _RespAny(200, body={"output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]}),
        ]
        seen_auth = []

        def _post_seq(url, json=None, headers=None):
            seen_auth.append(headers["Authorization"])
            return seq.pop(0)

        async def _swap_mix():
            adapter_mix.api_key = "fresh-key"
            return True

        session_mix = MagicMock(post=MagicMock(side_effect=_post_seq))
        with (
            patch.object(adapter_mix, "_get_http_session", new_callable=AsyncMock, return_value=session_mix),
            patch.object(adapter_mix, "_refresh_auth_locked", side_effect=_swap_mix) as ref_mix,
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            out_mix = await adapter_mix._chat_responses_api(
                model="claude-3.5-sonnet",
                messages=[{"role": "user", "content": "hi"}],
                system="",
                tools=None,
                temperature=None,
                extra_body=None,
                retries=3,
            )
        assert out_mix.content == "ok"
        assert seen_auth == ["Bearer old-key", "Bearer old-key", "Bearer fresh-key"]
        assert ref_mix.call_count == 1

        # 8. aiohttp ClientResponseError(status=403) fails immediately (no retry loop) and counts as auth error
        import aiohttp
        from yarl import URL
        from aja_copilot.adapter import _is_auth_error

        adapter_cre = CopilotAdapter(api_key="stale-key", token_is_exchanged=True)
        req_info = aiohttp.RequestInfo(url=URL("https://example.com"), method="POST", headers={})
        cre_403 = aiohttp.ClientResponseError(req_info, (), status=403, message="Forbidden")
        assert _is_auth_error(cre_403) is True
        post_cre = MagicMock(side_effect=cre_403)
        session_cre = MagicMock(post=post_cre)
        with (
            patch.object(adapter_cre, "_get_http_session", new_callable=AsyncMock, return_value=session_cre),
            patch("asyncio.sleep", new_callable=AsyncMock) as sleep_cre,
        ):
            with pytest.raises(aiohttp.ClientResponseError):
                await adapter_cre._chat_responses_api(
                    model="claude-3.5-sonnet",
                    messages=[{"role": "user", "content": "hi"}],
                    system="",
                    tools=None,
                    temperature=None,
                    extra_body=None,
                    retries=3,
                )
        assert post_cre.call_count == 1
        assert sleep_cre.call_count == 0
