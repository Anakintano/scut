"""Structured event logging, for the *experiment* to import.

The convention: your program logs a one-line JSON payload behind a marker, and
the stock parser (``scut.parsers.loguru_evt``) lifts it out verbatim.  Nothing
downstream then depends on the wording of the prose half -- which is what made
an earlier prose-scraping parser go stale every time a log line was reworded.

``loguru`` is used when present because that is what the marker's placement is
designed around, but it is optional: without it the same line goes to stderr in
a loguru-shaped format, so a program can adopt the convention without adopting
the dependency.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from loguru import Logger

# Deliberately starts with "|": the parser splits the loguru prefix on "|" with
# maxsplit=2, so the marker survives inside the message field intact.
EVENT_MARKER = "| EVT "


def _optional_loguru() -> Logger | None:
    try:
        from loguru import logger
    except ImportError:  # pragma: no cover - trivial
        return None
    return logger


logger = _optional_loguru()


def emit_event(payload: dict[str, Any], level: str = "DEBUG", message: str = "") -> None:
    """Log `payload` as a machine-readable event, optionally prefixed by prose.

    ``json.dumps`` escapes newlines, so the result is always a single line.
    """
    encoded = json.dumps(payload, separators=(",", ":"))
    text = f"{message} {EVENT_MARKER}{encoded}" if message else f"{EVENT_MARKER}{encoded}"
    if logger is not None:
        logger.opt(depth=1).log(level, text)
    else:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]  # noqa: DTZ005 -- display-only, local like loguru's
        print(f"{ts} | {level:<8s} | {text}", file=sys.stderr, flush=True)
