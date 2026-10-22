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

import hashlib
import os
import re
from pathlib import Path

from loguru import logger

from . import __version__
from .config import Refusal

SKILL_MARKER = "<!-- managed by scut"


def text() -> str:
    return Path(__file__).with_name("agent_help.md").read_text()


def _text_hash() -> str:
    """Short digest of agent_help.md: the skill is stale when *this* changes.

    Comparing versions instead would nag after every commit on a branch, since
    hatch-vcs gives each one a new version even when the manual is unchanged.
    """
    return hashlib.sha256(text().encode()).hexdigest()[:12]


SKILL_DESCRIPTION = (
    "Use when running, scheduling, submitting, or checking on experiments with the `scut` "
    "CLI (Slurm job arrays or delayed local runs), or when a project has a scut sweep.toml "
    "or experiments/*/tasks.json."
)

SKILL = f"""---
name: scut
description: {SKILL_DESCRIPTION}
---
{SKILL_MARKER} {__version__} {_text_hash()}; regenerate with `scut agent-help --install-skill` -->

Before operating scut, run `scut agent-help` and follow it.

That text is versioned with the installed scut. This file deliberately carries no
instructions of its own so that it cannot go stale.
"""


def skill_path() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    return Path(base) / "skills" / "scut" / "SKILL.md"


def _installed_marker(path: Path) -> tuple[str, str] | None:
    """(version, text hash) from an installed skill; ("", "") if not scut's.

    Skills written before the hash existed carry only a version; their hash is
    "", so they count as stale exactly once.
    """
    if not path.exists():
        return None
    m = re.search(re.escape(SKILL_MARKER) + r" (\S+?)(?: (\w+))?;", path.read_text())
    return (m[1], m[2] or "") if m else ("", "")


def install_skill() -> Path:
    path = skill_path()
    if path.exists() and _installed_marker(path) == ("", ""):
        raise Refusal(
            f"{path} exists and was not written by scut; not overwriting it",
            "move it aside, or merge `scut agent-help` into it by hand",
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SKILL)
    logger.success(f"installed the scut skill at {path}")
    return path


def warn_if_skill_stale() -> None:
    marker = _installed_marker(skill_path())
    if marker and marker[0] and marker[1] != _text_hash():
        logger.warning(
            f"the installed scut skill is from scut {marker[0]}, whose agent "
            f"help differs from this {__version__}'s; refresh it with "
            f"`scut agent-help --install-skill`"
        )
