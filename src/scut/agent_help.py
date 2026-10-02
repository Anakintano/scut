"""``scut agent-help``: the operating manual for an agent driving scut.

The agent that runs an experiment works in the *experiment's* repository, so it
sees neither this repo's README nor any notes for agents working *on* scut.
What it always has is the ``scut`` binary, so that is where the instructions
live: ``agent_help.md`` ships as package data and is versioned with the code
it describes.

``--install-skill`` writes a deliberately thin Claude Code skill that only says
"run ``scut agent-help``". It carries no instructions of its own, so upgrading
scut can never leave a stale copy behind.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from loguru import logger

from . import __version__
from .schedule import Refusal

SKILL_MARKER = "<!-- managed by scut"

SKILL = f"""---
name: scut
description: Use when running, scheduling, submitting, or checking on experiments with the `scut` CLI (Slurm job arrays or delayed local runs), or when a project has a scut sweep.toml or experiments/*/tasks.json.
---
{SKILL_MARKER} {__version__}; regenerate with `scut agent-help --install-skill` -->

Before operating scut, run `scut agent-help` and follow it.

That text is versioned with the installed scut. This file deliberately carries no
instructions of its own so that it cannot go stale.
"""


def text() -> str:
    return Path(__file__).with_name("agent_help.md").read_text()


def skill_path() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    return Path(base) / "skills" / "scut" / "SKILL.md"


def _installed_version(path: Path) -> str | None:
    if not path.exists():
        return None
    m = re.search(re.escape(SKILL_MARKER) + r" (\S+);", path.read_text())
    return m[1] if m else ""


def install_skill() -> Path:
    path = skill_path()
    if path.exists() and _installed_version(path) == "":
        raise Refusal(f"{path} exists and was not written by scut; not overwriting it",
                      "move it aside, or merge `scut agent-help` into it by hand")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SKILL)
    logger.success(f"installed the scut skill at {path}")
    return path


def warn_if_skill_stale() -> None:
    v = _installed_version(skill_path())
    if v and v != __version__:
        logger.warning(f"the installed scut skill is from scut {v}, this is "
                       f"{__version__}; refresh it with `scut agent-help --install-skill`")
