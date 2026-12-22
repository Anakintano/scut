"""Read-only observations for planning a local run, not for sizing Slurm jobs.

The CPU count is for this process; load and memory describe the host, not its
future state or a guarantee that a particular task can use those resources.
"""

from __future__ import annotations

import os
from pathlib import Path

from scut import host

from .machine import Answer, Machine
from .queries import Finding, Verdict

PROC = Path("/proc")
SYS = Path("/sys")


def _contents(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except (OSError, UnicodeError):
        return None


def _fields(text: str) -> dict[str, str]:
    fields = {}
    for line in text.splitlines():
        key, separator, value = line.partition(":")
        if separator:
            fields[key.strip()] = value.strip()
    return fields


def _fact(topic: str, value: str | None, note: str = "") -> Finding:
    return Finding(topic, value or "unknown", Verdict.INFO if value else Verdict.UNKNOWN, note)


def _processors(cores: int | None) -> Finding:
    try:
        affinity = os.sched_getaffinity(0)
    except OSError:
        affinity = set()
    names = set()
    for block in (_contents(PROC / "cpuinfo") or "").split("\n\n"):
        fields = _fields(block)
        cpu = fields.get("processor", "")
        if cpu.isdecimal() and int(cpu) in affinity and fields.get("model name"):
            names.add(fields["model name"])
    return Finding(
        "local CPU",
        f"{', '.join(sorted(names)) or 'unknown model'}; "
        f"logical CPUs: {len(affinity) or 'unknown'}; physical cores: {cores or 'unknown'}",
        Verdict.INFO if cores and affinity else Verdict.UNKNOWN,
        "Counts follow this process's affinity; --jobs above physical cores makes timings noisier.",
    )


def _memory() -> Finding:
    fields = _fields(_contents(PROC / "meminfo") or "")
    labels = {
        "MemTotal": "total",
        "MemAvailable": "available",
        "SwapTotal": "swap total",
        "SwapFree": "swap free",
    }
    values = [f"{label}: {fields.get(key, 'unknown')}" for key, label in labels.items()]
    return Finding(
        "host memory",
        "; ".join(values),
        Verdict.INFO if all(key in fields for key in labels) else Verdict.UNKNOWN,
    )


def _load(cores: int | None) -> list[Finding]:
    avgs = (_contents(PROC / "loadavg") or "").split()[:3]
    pressure = next(
        (
            line
            for line in (_contents(PROC / "pressure/cpu") or "").splitlines()
            if line.startswith("some ")
        ),
        "",
    )
    return [
        _fact(
            "host load snapshot",
            " / ".join(avgs) if len(avgs) == 3 else None,
            f"1, 5 and 15 minute load averages; physical cores available to this process: "
            f"{cores or 'unknown'}. Not a forecast for a scheduled run.",
        ),
        _fact(
            "host CPU pressure snapshot",
            pressure.removeprefix("some "),
            "CPU stall time for some tasks (PSI), when available.",
        ),
    ]


def _scheduled(machine: Machine, uid: int) -> list[Finding]:
    # Query one harmless property; show-environment would include the user's
    # environment, and the doctor's JSON records the raw output of each command.
    manager = machine.run(["systemctl", "--user", "show", "--property=Version", "--value"])
    if isinstance(manager, Answer):
        reachable = _fact("systemd user manager", "reachable")
    else:
        reachable = Finding(
            "systemd user manager",
            "unknown",
            Verdict.UNKNOWN,
            manager.why(),
            "check that this shell can reach the user manager before using --at",
        )
    linger = (
        machine.run(["loginctl", "show-user", str(uid), "--property=Linger", "--value"])
        .text()
        .strip()
    )
    if linger == "no":
        lingering = Finding(
            "user lingering",
            "disabled",
            Verdict.WARN,
            "User timers stop at logout.",
            "run loginctl enable-linger if scheduled runs must survive logout",
        )
    else:
        lingering = _fact("user lingering", "enabled" if linger == "yes" else None)
    return [reachable, lingering]


def _group(machine: Machine, unit: str) -> Path | None:
    name = (
        machine.run(["systemctl", "show", unit, "--property=ControlGroup", "--value"])
        .text()
        .strip()
    )
    path = Path(name)
    if path.anchor != "/" or path == Path("/") or ".." in path.parts:
        return None
    return SYS / "fs/cgroup" / path.relative_to("/")


def _cgroups(machine: Machine, uid: int) -> list[Finding]:
    manager = _group(machine, f"user@{uid}.service")
    user_slice = _group(machine, f"user-{uid}.slice")
    controllers = _contents(manager / "cgroup.controllers") if manager else None
    return [
        _fact("user manager controllers", "none" if controllers == "" else controllers),
        _fact(
            "user slice memory.max",
            _contents(user_slice / "memory.max") if user_slice else None,
            "Memory ceiling in bytes, or max for no ceiling at this slice.",
        ),
        _fact(
            "user slice cpu.max",
            _contents(user_slice / "cpu.max") if user_slice else None,
            "CPU quota and period in microseconds; max means no quota at this slice.",
        ),
    ]


def findings(machine: Machine) -> list[Finding]:
    """Read what this machine exposes; missing optional facilities remain unknown."""
    cores = host.physical_cores(SYS / "devices/system/cpu")
    uid = os.getuid()
    return [
        _processors(cores),
        _memory(),
        *_load(cores),
        *_scheduled(machine, uid),
        *_cgroups(machine, uid),
    ]
