"""The project briefing: what an agent landing in a checkout needs to know first.

A static manual cannot say anything about *this* checkout: which configs it
has, what they still need, which campaigns were built from them and how far
they got, what is waiting for attention.  An agent otherwise reconstructs that
from files, and usually only in part.  So ``scut agent-help`` ends with a
briefing on the checkout it runs in (``scut agent-help brief`` prints it
alone); #43 has the reasoning.

It only presents; the reading is the rest of scut's:

* **Configs**: the checkout's ``*.toml`` files (``git ls-files``, or a walk
  outside a repository) that `scut.config.read_unresolved` reads as a config,
  with the variables each has remembered (`scut.variables`).
* **Campaigns**: those in the registry (`scut.campaigns`) whose config is in
  this checkout, with their `scut.campaigns.CampaignState`.
* **Attention**: unacknowledged alerts (`scut.alerts`) and halted campaigns.

It is read-only, fast (no Slurm, no builds, no git beyond one ``ls-files``)
and capped (`CAP` entries per list, then "and N more"), so it fits on a screen
however large the project.  Whether each dependency is at its ``expect`` and
clean is left to ``build`` and ``submit``, which check it anyway: doing it here
would mean running git in every declared work tree on every briefing.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scut import campaigns as campaigns_mod
from scut import config as config_mod
from scut import variables as variables_mod

#: Entries per list, so the briefing stays a screen long.
CAP = 10
#: Directories a walk outside a repository does not enter.
SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".scut", "experiments"}


@dataclass(frozen=True, slots=True)
class ConfigSummary:
    """One config in the checkout, for the briefing."""

    #: Relative to the checkout.
    path: str
    config: config_mod.UnresolvedConfig
    #: Variables it references that have a remembered value here.
    stored: list[str]
    #: Variables it references that have none: ``build`` will ask, or needs ``-D``.
    missing: list[str]

    @classmethod
    def of(cls, config: config_mod.UnresolvedConfig, root: Path) -> ConfigSummary:
        stored = variables_mod.load_stored(config.path)
        p = config.path
        return cls(
            path=str(p.relative_to(root)) if p.is_relative_to(root) else str(p),
            config=config,
            stored=[n for n in config.variables if n in stored],
            missing=[n for n in config.variables if n not in stored],
        )

    def line(self) -> str:
        c = self.config
        grid = " x ".join(f"{n}({k})" for n, k in c.factors.items()) or "no factors"
        parts = [
            f"{self.path}: inputs {', '.join(c.inputs)}; programs {', '.join(c.programs)}; {grid}"
        ]
        if self.missing:
            parts.append(f"needs -D {', '.join(self.missing)}")
        if self.stored:
            parts.append(f"remembers {', '.join(self.stored)}")
        if c.dependencies:
            parts.append(f"pins {', '.join(c.dependencies)}")
        return "; ".join(parts)

    def to_json(self) -> dict[str, Any]:
        c = self.config
        return {
            "path": self.path,
            "inputs": c.inputs,
            "programs": c.programs,
            "factors": c.factors,
            "stored": self.stored,
            "missing": self.missing,
            "dependencies": c.dependencies,
        }


@dataclass(frozen=True, slots=True)
class Briefing:
    root: Path
    configs: list[ConfigSummary]
    campaigns: list[campaigns_mod.CampaignState]
    #: Unacknowledged alerts: how many, and the subjects of the first three.
    alert_count: int
    alert_subjects: list[str]
    #: Entries shown per list (`CAP`); None shows them all.
    cap: int | None

    def text(self) -> str:
        lines = [f"## This checkout: {self.root}", ""]
        lines += _capped("Configs", [c.line() for c in self.configs], self.cap)
        lines += _capped(
            "Campaigns built from them", [c.describe() for c in self.campaigns], self.cap
        )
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
            "configs": [c.to_json() for c in self.configs],
            "campaigns": [c.to_json() for c in self.campaigns],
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


def brief(start: Path, *, show_all: bool = False) -> Briefing:
    from scut import alerts

    root = checkout_root(start.resolve())
    configs = [
        ConfigSummary.of(c, root)
        for p in toml_files(root)
        if (c := config_mod.read_unresolved(p)) is not None
    ]
    mine = [r for r in campaigns_mod.registered() if Path(r.config).is_relative_to(root)]
    unacked = alerts.unacknowledged()
    return Briefing(
        root=root,
        configs=configs,
        campaigns=[campaigns_mod.CampaignState.read(r) for r in mine],
        alert_count=len(unacked),
        alert_subjects=[a.subject for a in unacked[:3]],
        cap=None if show_all else CAP,
    )
