"""
libs/aja-core/aja/orchestration/telemetry.py
============================================
Swarm Telemetry Bridge for AJA OS.
Provides non-blocking, exception-isolated publication of canonical SWARM_*
lifecycle events across EventBus and presentation surfaces.
"""

from __future__ import annotations

import copy
import datetime
import logging
from typing import Any, Dict, Optional

from aja.runtime.event_bus import bus as global_bus, EventBus, EVENTS

logger = logging.getLogger(__name__)


def publish_swarm_event(
    event_type: str,
    payload: Dict[str, Any],
    bus: Optional[EventBus] = None,
) -> None:
    """
    Publish a canonical swarm lifecycle event to the EventBus in a non-blocking,
    isolated manner. Guarantees that subscriber exceptions or payload mutations
    never crash or block worker execution.
    """
    target_bus = bus if bus is not None else global_bus
    if target_bus is None:
        return

    try:
        # Deepcopy payload to prevent subsequent mutation data races
        try:
            safe_payload = copy.deepcopy(payload)
        except Exception:
            safe_payload = dict(payload)

        # Inject ISO timestamp if missing
        if "timestamp" not in safe_payload:
            safe_payload["timestamp"] = (
                datetime.datetime.now(datetime.timezone.utc).isoformat()
            )

        # Verify event type conforms to EVENTS dictionary or standard taxonomy
        canonical_type = EVENTS.get(event_type, event_type)

        target_bus.publish(canonical_type, safe_payload)
        logger.debug("[SwarmTelemetry] Published %s: %s", canonical_type, safe_payload)
    except Exception as e:
        logger.warning("[SwarmTelemetry] Failed to publish event %s: %s", event_type, e)
