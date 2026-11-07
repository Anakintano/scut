"""The project briefing: what an agent landing in a checkout needs to know first.

A static manual cannot say anything about *this* checkout: which configs it
has, what they still need, which campaigns were built from them and how far
they got, what is waiting for attention.  An agent otherwise reconstructs that
from files, and usually only in part.  So ``scut agent-help`` ends with a
briefing on the checkout it runs in (``scut agent-help brief`` prints it
alone), and #43 has the reasoning.

**Configs** are found by listing the checkout's ``*.toml`` files (``git
ls-files``, or a walk outside a repository) and keeping those that read as a
scut config.  Each is read the way `scut.config` reads one before asking for
anything: comments dropped, placeholders found, the text parsed with every
``${name}`` read as a value.  Nothing is substituted or prompted for.

**Campaigns** usually live outside the checkout (on ``/scratch``), so they
cannot be found by walking it.  ``scut build`` therefore records each campaign
it writes in a per-user registry, ``$XDG_STATE_HOME/scut/campaigns/``, one
file per campaign, named by its ``tasks.json`` path: the store's rule (one file
per fact, created whole) for the same NFS reasons as the alert store.  The
briefing lists the campaigns whose config is in this checkout, with status
counts for those this host can read, and only that they exist for the others.

**Properties** it keeps: read-only (the registry is written by ``build``,
never here), fast (no Slurm, no builds, no git beyond one ``ls-files``), and
capped (`CAP` entries per part, then "and N more"), so it fits on a screen
however large the project.  Whether each dependency is at its ``expect`` and
clean is left to ``build`` and ``submit``, which check it anyway: doing it here
would mean running git in every declared work tree on every briefing.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from scut import __version__, clock
from scut import config as config_mod
from scut import variables as variables_mod

#: Entries per part of the briefing, so it stays a screen long.
CAP = 10
#: Directories a walk outside a repository does not enter.
SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".scut", "experiments"}


def registry_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "scut" / "campaigns"


@dataclass(frozen=True, slots=True)
class CampaignRecord:
    """One campaign in the registry, as ``scut build`` recorded it."""

    #: Where its ``tasks.json`` was written, absolute.
    tasks_path: str
    #: The config it was built from, absolute.
    config: str
    #: The host that built it: its paths mean something there.
    host: str
    #: When, ``clock.iso``.
    built_at: str
    scut_version: str
    #: Fields this scut does not know, kept.
    unknown: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            **self.unknown,
            "tasks_path": self.tasks_path,
            "config": self.config,
            "host": self.host,
            "built_at": self.built_at,
            "scut_version": self.scut_version,
        }

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> CampaignRecord:
        known = {"tasks_path", "config", "host", "built_at", "scut_version"}
        return cls(
            tasks_path=str(record["tasks_path"]),
            config=str(record["config"]),
            host=str(record.get("host", "")),
            built_at=str(record.get("built_at", "")),
            scut_version=str(record.get("scut_version", "")),
            unknown={k: v for k, v in record.items() if k not in known},
        )


def record_campaign(tasks_path: Path, config_path: Path) -> None:
    """Add a campaign ``scut build`` just wrote to the registry.

    One file per campaign, written whole and renamed into place.  Never fails
    the build: a registry that cannot be written costs the briefing one entry.
    """
    record = CampaignRecord(
        tasks_path=str(tasks_path.resolve()),
        config=str(config_path.resolve()),
        host=socket.gethostname(),
        built_at=clock.iso(clock.now()),
        scut_version=__version__,
    )
    name = hashlib.sha256(record.tasks_path.encode()).hexdigest()[:16] + ".json"
    try:
        d = registry_dir()
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f".{name}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(record.to_json(), indent=2))
        tmp.replace(d / name)
    except OSError as e:
        logger.warning(f"could not record the campaign for `scut agent-help brief`: {e}")


def registered() -> list[CampaignRecord]:
    """Every campaign in the registry, newest first; unreadable entries skipped."""
    out = []
    for p in registry_dir().glob("*.json"):
        try:
            out.append(CampaignRecord.from_json(json.loads(p.read_text())))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(out, key=lambda r: r.built_at, reverse=True)


@dataclass(frozen=True, slots=True)
class ConfigSummary:
    """One config in the checkout, as far as it can be read without values."""

    #: Relative to the checkout.
    path: str
    inputs: list[str]
    programs: list[str]
    #: Factor name -> how many levels.
    factors: dict[str, int]
    #: Variables it references that have a remembered value here.
    stored: list[str]
    #: Variables it references that have none: ``build`` will ask, or needs ``-D``.
    missing: list[str]
    dependencies: list[str]

    def line(self) -> str:
        grid = " x ".join(f"{n}({k})" for n, k in self.factors.items()) or "no factors"
        parts = [
            f"{self.path}: inputs {', '.join(self.inputs)}; programs {', '.join(self.programs)}; "
            f"{grid}"
        ]
        if self.missing:
            parts.append(f"needs -D {', '.join(self.missing)}")
        if self.stored:
            parts.append(f"remembers {', '.join(self.stored)}")
        if self.dependencies:
            parts.append(f"pins {', '.join(self.dependencies)}")
        return "; ".join(parts)


@dataclass(frozen=True, slots=True)
class CampaignSummary:
    record: CampaignRecord
    #: Status counts, when this host can read the campaign; None otherwise.
    counts: dict[str, int] | None
    halted: bool

    def line(self) -> str:
        where = self.record.tasks_path
        if self.counts is None:
            return f"{where}: on {self.record.host}, built {self.record.built_at}"
        counts = ", ".join(f"{n} {s}" for s, n in sorted(self.counts.items()))
        return f"{where}: {counts}" + ("; HALTED" if self.halted else "")


@dataclass(frozen=True, slots=True)
class Briefing:
    root: Path
    configs: list[ConfigSummary]
    campaigns: list[CampaignSummary]
    #: Unacknowledged alerts: how many, and the subjects of the first three.
    alert_count: int
    alert_subjects: list[str]
    #: Entries shown per list (`CAP`); None shows them all.
    cap: int | None

    def text(self) -> str:
        lines = [f"## This checkout: {self.root}", ""]
        lines += _capped("Configs", [c.line() for c in self.configs], self.cap)
        lines += _capped("Campaigns built from them", [c.line() for c in self.campaigns], self.cap)
        lines.append("Needs attention:")
        halted = [c.record.tasks_path for c in self.campaigns if c.halted]
        if self.alert_count:
            lines.append(f"  {self.alert_count} unacknowledged alert(s): `scut alerts --json`")
            lines += [f"    {s}" for s in self.alert_subjects]
        lines += [f"  halted: {h} (`scut agent-help halts`)" for h in halted[:3]]
        if len(halted) > 3:
            lines.append(f"  and {len(halted) - 3} more halted: `scut agent-help brief --all`")
        if not self.alert_count and not halted:
            lines.append("  nothing")
        return "\n".join(lines) + "\n"

    def to_json(self) -> dict[str, Any]:
        return {
            "root": str(self.root),
            "configs": [
                {
                    "path": c.path,
                    "inputs": c.inputs,
                    "programs": c.programs,
                    "factors": c.factors,
                    "stored": c.stored,
                    "missing": c.missing,
                    "dependencies": c.dependencies,
                }
                for c in self.configs
            ],
            "campaigns": [
                {**c.record.to_json(), "counts": c.counts, "halted": c.halted}
                for c in self.campaigns
            ],
            "alerts": {"unacknowledged": self.alert_count, "first": self.alert_subjects},
        }


def _capped(title: str, items: list[str], cap: int | None) -> list[str]:
    if not items:
        return [f"{title}: none", ""]
    shown = items if cap is None else items[:cap]
    more = len(items) - len(shown)
    tail = [f"  and {more} more: `scut agent-help brief --all`"] if more else []
    return [f"{title}:", *[f"  {i}" for i in shown], *tail, ""]


def checkout_root(start: Path) -> Path:
    """The git work tree `start` is in, or `start` itself outside one."""
    try:
        r = subprocess.run(
            ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return start
    return Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else start


def toml_files(root: Path) -> list[Path]:
    """The checkout's ``*.toml`` files: tracked or untracked-but-not-ignored in
    a repository, else a walk that skips environments and campaigns."""
    try:
        r = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-co", "--exclude-standard", "*.toml"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if r.returncode == 0:
            return sorted(root / line for line in r.stdout.splitlines() if line)
    except (OSError, subprocess.TimeoutExpired):
        pass
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        found += [Path(dirpath) / f for f in filenames if f.endswith(".toml")]
    return sorted(found)


def summarise_config(path: Path, root: Path) -> ConfigSummary | None:
    """`path` as a scut config, or None if it is not one (or cannot be read)."""
    try:
        text = config_mod.uncommented(path.read_text())
        referenced = config_mod.referenced_names(text, path)
        neutral = config_mod.PLACEHOLDER.sub(
            lambda m: "0" if m.group("braced") else m.group(), text
        )
        doc = tomllib.loads(neutral)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, config_mod.ScutError):
        return None
    inputs, programs = doc.get("input"), doc.get("program")
    if not isinstance(inputs, dict) or not isinstance(programs, dict):
        return None
    raw_factors = doc.get("factors", {})
    factors = {
        name: len(levels) if isinstance(levels, list | dict) else 1
        for name, levels in (raw_factors.items() if isinstance(raw_factors, dict) else [])
    }
    deferred = config_mod.deferred_names(list(factors))
    names = [n for n in referenced if n not in deferred]
    stored = variables_mod.load_stored(path)
    deps = doc.get("dependency", {})
    return ConfigSummary(
        path=str(path.relative_to(root)) if path.is_relative_to(root) else str(path),
        inputs=list(inputs),
        programs=list(programs),
        factors=factors,
        stored=[n for n in names if n in stored],
        missing=[n for n in names if n not in stored],
        dependencies=list(deps) if isinstance(deps, dict) else [],
    )


def summarise_campaign(record: CampaignRecord) -> CampaignSummary:
    from scut import halt, tasks

    tasks_path = Path(record.tasks_path)
    if record.host != socket.gethostname() and not tasks_path.exists():
        return CampaignSummary(record=record, counts=None, halted=False)
    try:
        data = json.loads(tasks_path.read_text())
        counts = tasks.status_counts(data)
    except (OSError, ValueError, KeyError, TypeError):
        return CampaignSummary(record=record, counts=None, halted=False)
    return CampaignSummary(record=record, counts=counts, halted=halt.read(tasks_path) is not None)


def brief(start: Path, *, show_all: bool = False) -> Briefing:
    from scut import alerts

    root = checkout_root(start.resolve())
    configs = [s for p in toml_files(root) if (s := summarise_config(p, root)) is not None]
    mine = [r for r in registered() if Path(r.config).is_relative_to(root) and _still_there(r)]
    unacked = alerts.unacknowledged()
    return Briefing(
        root=root,
        configs=configs,
        campaigns=[summarise_campaign(r) for r in mine],
        alert_count=len(unacked),
        alert_subjects=[a.subject for a in unacked[:3]],
        cap=None if show_all else CAP,
    )


def _still_there(record: CampaignRecord) -> bool:
    """A campaign deleted on this host is dropped; another host's is kept,
    since its paths mean nothing here."""
    return record.host != socket.gethostname() or Path(record.tasks_path).exists()
