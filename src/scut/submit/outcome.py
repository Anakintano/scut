"""The outcome file of a local run: ``<version_dir>/schedules/<id>.json``.

Written by ``local.run_local`` (``running`` at start, terminal at exit) and read
by ``scut schedule list``.  It is what makes a run's state survive a reboot
(systemd forgets a service's history; the file does not) and what distinguishes
``lost`` -- started and never finished -- from ``missed``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .common import write_json

#: Every value ``systemd.list_schedules`` can report.  ``agent_help.md`` must
#: document each one; a test holds it to that.
STATES = (
    "scheduled",
    "running",
    "done",
    "failed",
    "missed",
    "interrupted",
    "halted",
    "locked",
    "lost",
)
TERMINAL = frozenset(STATES) - frozenset({"scheduled", "running"})


def path(tasks_path: Path, schedule_id: str) -> Path:
    return tasks_path.parent / "schedules" / f"{schedule_id}.json"


write = write_json


def read(file: Path) -> dict[str, Any] | None:
    if not file.exists():
        return None
    out: dict[str, Any] = json.loads(file.read_text())
    return out


def derive_state(
    outcome: dict[str, Any] | None, service: dict[str, str], timer: dict[str, str]
) -> str:
    """The state of one schedule, from what scut and systemd each know.

    The outcome file wins: scut wrote it, and unlike systemd's view it
    survives a reboot.  A ``running`` outcome whose service is no longer active
    means the run was killed before it could record anything -- ``lost``.
    """
    active = service.get("ActiveState") in ("active", "activating", "reloading", "deactivating")
    if outcome:
        if outcome.get("outcome") == "running":
            return "running" if active else "lost"
        return str(outcome["outcome"])
    if active:
        return "running"
    if timer.get("NextElapseUSecRealtime"):
        return "scheduled"
    return "missed"  # the time passed and the run never started
