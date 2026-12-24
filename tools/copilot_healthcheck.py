"""
Automated endpoint healthcheck and schema drift probe for AJA Copilot.

This module verifies:
1. Token resolution via aja_copilot.auth.resolve_copilot_token
2. Token exchange via exchange_copilot_token
3. Ping /v1/chat/completions with minimal payload
4. Ping /v1/responses with minimal payload
5. Check for schema drift, header rejection, or auth failure
6. Support --mock flag so CI can verify the probe logic without real credentials
7. Return exit code 0 on healthy, 1 on failure.
"""

import argparse
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

import requests

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("copilot_healthcheck")


class HealthStatus(Enum):
    """Enumeration of possible health check statuses."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    FAILED = "failed"


@dataclass
class CheckResult:
    """Result of a single health check step."""

    name: str
    status: HealthStatus
    message: str
    details: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None


@dataclass
class HealthCheckReport:
    """Aggregated report of all health checks."""

    results: List[CheckResult] = field(default_factory=list)
    overall_status: HealthStatus = HealthStatus.HEALTHY

    def add_result(self, result: CheckResult) -> None:
        """Add a check result to the report."""
        self.results.append(result)
        if result.status == HealthStatus.FAILED:
            self.overall_status = HealthStatus.FAILED
        elif result.status == HealthStatus.DEGRADED and self.overall_status != HealthStatus.FAILED:
            self.overall_status = HealthStatus.DEGRADED

    def is_healthy(self) -> bool:
        """Return True if overall status is HEALTHY."""
        return self.overall_status == HealthStatus.HEALTHY

    def to_dict(self) -> Dict[str, Any]:
        """Convert report to dictionary for serialization."""
        return {
            "overall_status": self.overall_status.value,
            "results": [
                {
                    "name": r.name,
                    "status": r.status.value,
                    "message": r.message,
                    "details": r.details,
                    "error": r.error,
                }
                for r in self.results
            ],
        }


def resolve_copilot_token_mock() -> str:
    """Mock token resolution for CI testing."""
    logger.info("Using mock token resolution")
    return "mock-copilot-token-12345"


def exchange_copilot_token_mock(token: str) -> str:
    """Mock token exchange for CI testing."""
    logger.info(f"Exchanging mock token: {token[:10]}...")
    return f"exchanged-{token}"


def ping_chat_completions_mock(base_url: str, api_key: str) -> Dict[str, Any]:
    """Mock chat completions ping for CI testing."""
    logger.info(f"Pinging mock /v1/chat/completions at {base_url}")
    return {
        "id": "chatcmpl-mock-123",
        "object": "chat.completion",
        "created": 1234567890,
        "model": "gpt-3.5-turbo",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "Hello from mock"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 5, "completion_tokens": 10, "total_tokens": 15},
    }


def ping_responses_mock(base_url: str, api_key: str) -> Dict[str, Any]:
    """Mock responses ping for CI testing."""
    logger.info(f"Pinging mock /v1/responses at {base_url}")
    return {
        "id": "resp-mock-123",
        "object": "response",
        "created_at": 1234567890,
        "status": "completed",
        "output": [{"type": "text", "text": "Hello from mock response"}],
        "usage": {"input_tokens": 5, "output_tokens": 10, "total_tokens": 15},
    }


def resolve_copilot_token_real() -> str:
    """Resolve copilot token using aja_copilot.auth module."""
    try:
        # Attempt to import and use the actual auth module
        from aja_copilot.auth import resolve_copilot_token as _resolve

        raw = _resolve()
        if isinstance(raw, tuple):
            token = raw[0] if raw else ""
        else:
            token = raw
        if not token:
            raise ValueError("resolve_copilot_token returned empty/None token")
        logger.info("Successfully resolved copilot token")
        return str(token)
    except ImportError:
        logger.warning("aja_copilot.auth not available, falling back to environment variable")
        env_token = os.environ.get("COPILOT_TOKEN") or os.environ.get("AJA_COPILOT_TOKEN")
        if not env_token:
            raise RuntimeError(
                "No copilot token found. Set COPILOT_TOKEN or AJA_COPILOT_TOKEN environment variable."
            )
        return env_token
    except Exception as e:
        raise RuntimeError(f"Failed to resolve copilot token: {e}")


def exchange_copilot_token_real(token: str) -> str:
    """Exchange copilot token using the exchange function."""
    try:
        # Try to import the exchange function
        try:
            from aja_copilot.auth import exchange_copilot_token as _exchange

            raw_exchanged = _exchange(token)
            if isinstance(raw_exchanged, tuple):
                exchanged = raw_exchanged[0] if raw_exchanged else ""
            else:
                exchanged = raw_exchanged
            if not exchanged:
                raise ValueError("exchange_copilot_token returned empty/None")
            logger.info("Successfully exchanged copilot token")
            return str(exchanged)
        except ImportError:
            # Fallback: assume token is already valid or use GitHub API directly
            logger.info("exchange_copilot_token not available, using token directly")
            return token
    except Exception as e:
        raise RuntimeError(f"Failed to exchange copilot token: {e}")


def _copilot_headers(api_key: str) -> Dict[str, str]:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    try:
        from aja_copilot.auth import copilot_request_headers

        headers = {**copilot_request_headers(is_agent_turn=True), **headers}
    except ImportError:
        pass
    return headers


def ping_chat_completions_real(base_url: str, api_key: str) -> Dict[str, Any]:
    """Ping /chat/completions with minimal payload."""
    url = f"{base_url.rstrip('/')}/chat/completions"
    headers = _copilot_headers(api_key)
    payload = {
        "model": os.environ.get("AJA_COPILOT_HEALTHCHECK_MODEL", "gpt-4o-mini"),
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 5,
    }

    logger.info(f"Pinging {url}")
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=30)
        response.raise_for_status()
        data = response.json()
        logger.info("Chat completions ping successful")
        return data
    except requests.exceptions.HTTPError as e:
        status_code = e.response.status_code if e.response is not None else None
        body = e.response.text if e.response is not None else ""
        raise RuntimeError(
            f"HTTP error pinging chat completions: {status_code} - {body[:200]}"
        )
    except requests.exceptions.RequestException as e:
        raise RuntimeError(f"Request error pinging chat completions: {e}")
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Invalid JSON response from chat completions: {e}")


def _discover_responses_model(base_url: str, headers: Dict[str, str]) -> str:
    explicit = os.environ.get("AJA_COPILOT_RESPONSES_MODEL", "").strip()
    if explicit:
        return explicit
    try:
        resp = requests.get(f"{base_url.rstrip('/')}/models", headers=headers, timeout=15)
        if resp.ok:
            models = resp.json().get("data", [])
            candidates = [
                m.get("id")
                for m in models
                if m.get("id")
                and any("responses" in str(ep) for ep in (m.get("supported_endpoints") or []))
            ]
            # Prefer a lightweight gpt-*-nano / mini model if available.
            for preferred in ("gpt-5.4-nano", "gpt-5-mini"):
                if preferred in candidates:
                    return preferred
            if candidates:
                return str(candidates[0])
    except Exception as exc:
        logger.debug("Could not discover /responses model: %s", exc)
    return "gpt-5.4-nano"


def ping_responses_real(base_url: str, api_key: str) -> Dict[str, Any]:
    """Ping /responses with minimal payload."""
    headers = _copilot_headers(api_key)
    model = _discover_responses_model(base_url, headers)
    payload = {
        "model": model,
        "input": "ping",
        "max_output_tokens": 16,
    }
    url = f"{base_url.rstrip('/')}/responses"

    logger.info(f"Pinging {url}")
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=30)
        response.raise_for_status()
        data = response.json()
        logger.info("Responses ping successful")
        return data
    except requests.exceptions.HTTPError as e:
        status_code = e.response.status_code if e.response is not None else None
        body = e.response.text if e.response is not None else ""
        raise RuntimeError(
            f"HTTP error pinging responses: {status_code} - {body[:200]}"
        )
    except requests.exceptions.RequestException as e:
        raise RuntimeError(f"Request error pinging responses: {e}")
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Invalid JSON response from responses: {e}")


def check_schema_drift(data: Dict[str, Any], expected_keys: List[str]) -> Tuple[bool, List[str]]:
    """
    Check for schema drift by verifying expected keys are present.

    Args:
        data: The response data to check.
        expected_keys: List of top-level keys expected in the response.

    Returns:
        Tuple of (is_valid, list_of_missing_or_unexpected_keys).
    """
    missing = []
    unexpected = []

    for key in expected_keys:
        if key not in data:
            missing.append(key)

    # For strict checking, we could also flag unexpected keys, but that's often too brittle
    # So we only report missing critical keys
    if missing:
        return False, missing

    return True, []


def run_health_check(mock: bool = False, base_url: Optional[str] = None) -> HealthCheckReport:
    """
    Run the full health check suite.

    Args:
        mock: If True, use mock implementations for CI testing.
        base_url: Base URL for the API endpoints. Defaults to https://api.github.com/copilot or similar.

    Returns:
        HealthCheckReport with all results.
    """
    report = HealthCheckReport()

    if not mock:
        try:
            from dotenv import load_dotenv

            load_dotenv(override=True)
        except ImportError:
            pass

    # Determine base URL
    if base_url is None:
        base_url = os.environ.get("COPILOT_API_BASE_URL", "https://api.githubcopilot.com")

    logger.info(f"Starting health check (mock={mock}, base_url={base_url})")

    # Step 1: Token Resolution
    try:
        if mock:
            token = resolve_copilot_token_mock()
        else:
            token = resolve_copilot_token_real()

        report.add_result(
            CheckResult(
                name="token_resolution",
                status=HealthStatus.HEALTHY,
                message="Token resolved successfully",
                details={"token_length": len(token)},
            )
        )
    except Exception as e:
        report.add_result(
            CheckResult(
                name="token_resolution",
                status=HealthStatus.FAILED,
                message=f"Token resolution failed: {str(e)}",
                error=str(e),
            )
        )
        # Cannot proceed without token
        return report

    # Step 2: Token Exchange
    try:
        if mock:
            exchanged_token = exchange_copilot_token_mock(token)
        else:
            exchanged_token = exchange_copilot_token_real(token)

        report.add_result(
            CheckResult(
                name="token_exchange",
                status=HealthStatus.HEALTHY,
                message="Token exchanged successfully",
                details={"exchanged_token_length": len(exchanged_token)},
            )
        )
    except Exception as e:
        report.add_result(
            CheckResult(
                name="token_exchange",
                status=HealthStatus.FAILED,
                message=f"Token exchange failed: {str(e)}",
                error=str(e),
            )
        )
        # Cannot proceed without exchanged token
        return report

    # Step 3: Ping /v1/chat/completions
    try:
        if mock:
            chat_data = ping_chat_completions_mock(base_url, exchanged_token)
        else:
            chat_data = ping_chat_completions_real(base_url, exchanged_token)

        # Check for schema drift (Copilot /chat/completions omits 'object' and 'created')
        expected_chat_keys = ["id", "model", "choices", "usage"]
        is_valid, issues = check_schema_drift(chat_data, expected_chat_keys)

        if is_valid:
            report.add_result(
                CheckResult(
                    name="chat_completions_ping",
                    status=HealthStatus.HEALTHY,
                    message="Chat completions endpoint healthy",
                    details={"response_id": chat_data.get("id"), "schema_valid": True},
                )
            )
        else:
            report.add_result(
                CheckResult(
                    name="chat_completions_ping",
                    status=HealthStatus.DEGRADED,
                    message=f"Schema drift detected in chat completions: missing {issues}",
                    details={"missing_keys": issues, "response_id": chat_data.get("id")},
                )
            )
    except Exception as e:
        error_str = str(e)
        # Check for auth failure indicators
        if "401" in error_str or "403" in error_str or "Unauthorized" in error_str or "Forbidden" in error_str:
            report.add_result(
                CheckResult(
                    name="chat_completions_ping",
                    status=HealthStatus.FAILED,
                    message=f"Auth failure on chat completions: {error_str}",
                    error=error_str,
                )
            )
        elif "header" in error_str.lower() or "reject" in error_str.lower():
            report.add_result(
                CheckResult(
                    name="chat_completions_ping",
                    status=HealthStatus.FAILED,
                    message=f"Header rejection on chat completions: {error_str}",
                    error=error_str,
                )
            )
        else:
            report.add_result(
                CheckResult(
                    name="chat_completions_ping",
                    status=HealthStatus.FAILED,
                    message=f"Chat completions ping failed: {error_str}",
                    error=error_str,
                )
            )

    # Step 4: Ping /v1/responses
    try:
        if mock:
            resp_data = ping_responses_mock(base_url, exchanged_token)
        else:
            resp_data = ping_responses_real(base_url, exchanged_token)

        # Check for schema drift
        expected_resp_keys = ["id", "object", "created_at", "status", "output", "usage"]
        is_valid, issues = check_schema_drift(resp_data, expected_resp_keys)

        if is_valid:
            report.add_result(
                CheckResult(
                    name="responses_ping",
                    status=HealthStatus.HEALTHY,
                    message="Responses endpoint healthy",
                    details={"response_id": resp_data.get("id"), "schema_valid": True},
                )
            )
        else:
            report.add_result(
                CheckResult(
                    name="responses_ping",
                    status=HealthStatus.DEGRADED,
                    message=f"Schema drift detected in responses: missing {issues}",
                    details={"missing_keys": issues, "response_id": resp_data.get("id")},
                )
            )
    except Exception as e:
        error_str = str(e)
        # Check for auth failure indicators
        if "401" in error_str or "403" in error_str or "Unauthorized" in error_str or "Forbidden" in error_str:
            report.add_result(
                CheckResult(
                    name="responses_ping",
                    status=HealthStatus.FAILED,
                    message=f"Auth failure on responses: {error_str}",
                    error=error_str,
                )
            )
        elif "header" in error_str.lower() or "reject" in error_str.lower():
            report.add_result(
                CheckResult(
                    name="responses_ping",
                    status=HealthStatus.FAILED,
                    message=f"Header rejection on responses: {error_str}",
                    error=error_str,
                )
            )
        else:
            report.add_result(
                CheckResult(
                    name="responses_ping",
                    status=HealthStatus.FAILED,
                    message=f"Responses ping failed: {error_str}",
                    error=error_str,
                )
            )

    return report


def main() -> int:
    """Main entry point for the health check tool."""
    parser = argparse.ArgumentParser(
        description="AJA Copilot Endpoint Healthcheck and Schema Drift Probe"
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Run in mock mode for CI testing without real credentials",
    )
    parser.add_argument(
        "--base-url",
        type=str,
        default=None,
        help="Base URL for the Copilot API (default: from COPILOT_API_BASE_URL env var)",
    )
    parser.add_argument(
        "--json-output",
        action="store_true",
        help="Output results as JSON instead of human-readable format",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable verbose logging",
    )

    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    report = run_health_check(mock=args.mock, base_url=args.base_url)

    if args.json_output:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print("\n=== AJA Copilot Health Check Report ===\n")
        print(f"Overall Status: {report.overall_status.value.upper()}")
        print("-" * 50)
        for result in report.results:
            status_tag = "OK" if result.status == HealthStatus.HEALTHY else ("WARN" if result.status == HealthStatus.DEGRADED else "FAIL")
            print(f"[{status_tag}] {result.name}: {result.message}")
            if result.details:
                print(f"    Details: {result.details}")
            if result.error:
                print(f"    Error: {result.error}")
        print("-" * 50)

    # Exit code: 0 if healthy, 1 otherwise
    return 0 if report.is_healthy() else 1


if __name__ == "__main__":
    sys.exit(main())
