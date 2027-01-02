"""
AJA CLI Command: serve
======================
Single-process composition of gateway + cron scheduler + autonomy loop.
Usage: aja serve [--host HOST] [--port PORT]
"""

import argparse
import asyncio
from typing import List, Optional

from aja.interface.modern import print_error, print_info


def _parse_port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Invalid port '{value}': must be an integer."
        ) from exc
    if not (1 <= port <= 65535):
        raise argparse.ArgumentTypeError(
            f"Invalid port {port}: must be between 1 and 65535."
        )
    return port


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aja serve",
        description="Serve AJA as one ambient process: gateway + scheduler + autonomy + web bridge.",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Override bridge bind host (default: AJA_BRIDGE_HOST or 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=_parse_port,
        default=None,
        help="Override bridge bind port, 1..65535 (default: AJA_BRIDGE_PORT or 8000).",
    )
    return parser


def cmd_serve(args: Optional[List[str]] = None) -> None:
    """Serve AJA as one ambient process: gateway + scheduler + autonomy."""
    parser = _build_parser()
    try:
        parsed = parser.parse_args(list(args) if args is not None else [])
    except SystemExit as exc:
        if exc.code == 0:
            return
        raise

    from aja.runtime.serve import serve

    print_info("AJA serving: gateway + scheduler + autonomy (Ctrl+C to stop)")
    try:
        asyncio.run(serve(bridge_host=parsed.host, bridge_port=parsed.port))
    except KeyboardInterrupt:
        pass
    except Exception as e:
        print_error(f"AJA serve failed: {e}")
        raise
