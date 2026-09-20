"""Numbered rerun directories, and the ``latest`` symlink.

Each ``scut build`` allocates the next integer under ``experiment_root`` and
gets its own ``tasks.json``, ``experiments/`` and ``slurmlogs/``.  Nothing ever
overwrites a previous rerun's output tree, and there is no counter file to drift
out of sync -- **the filesystem listing is the state.**
"""
from __future__ import annotations

from pathlib import Path

from loguru import logger


def next_version_dir(experiment_root: Path) -> Path:
    existing = [int(p.name) for p in experiment_root.glob("*")
                if p.is_dir() and p.name.isdigit()]
    version = max(existing, default=0) + 1
    version_dir = experiment_root / str(version)
    version_dir.mkdir(parents=True)     # exist_ok=False: fail loudly on a collision
    logger.debug(f"existing reruns: {sorted(existing)} -> allocated {version}")
    return version_dir


def update_latest_symlink(experiment_root: Path, version_dir: Path) -> None:
    latest = experiment_root / "latest"
    latest.unlink(missing_ok=True)
    # Relative target: survives experiment_root being moved or renamed.
    latest.symlink_to(version_dir.name)
