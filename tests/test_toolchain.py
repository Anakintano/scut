"""Checks on the toolchain itself, rather than on scut's behaviour.

Each one turns a convention from CONTRIBUTING.md into something CI enforces,
so a well-meant manual change fails loudly instead of silently winning.
"""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

from scut import cli

REPO = Path(__file__).resolve().parent.parent

MINIMAL_CONFIG = """
experiment_root = "${root}/experiments"

[input.set_a]
arguments = ["std", "path|${root}/inputs/*.dzn"]

[program.alpha]
command = ["echo", "alpha"]

[slurm]
experiment_name = "t"
partition = "p"
account = "a"

[resource_limits]
time_limit_minutes = 1
cpus = 1
mem_per_cpu = 100
"""


def test_version_is_dynamic():
    """The version comes from git tags (hatch-vcs), never from pyproject.toml."""
    project = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]
    assert "version" in project.get("dynamic", []), "pyproject.toml: version must be dynamic"
    assert "version" not in project, (
        "pyproject.toml has a static version; releases are git tags (see CONTRIBUTING.md)"
    )


def test_no_static_version_in_src():
    """No hand-written ``__version__ = "..."`` anywhere under src/."""
    literal = re.compile(r"""^__version__\s*=\s*["']""", re.MULTILINE)
    offenders = [
        str(p.relative_to(REPO))
        for p in (REPO / "src").rglob("*.py")
        if p.name != "_version.py" and literal.search(p.read_text())
    ]
    assert not offenders, (
        f"static __version__ in {offenders}; releases are git tags (see CONTRIBUTING.md)"
    )


def test_build_records_source_commit(tmp_path):
    """An editable checkout records the commit that built the campaign."""
    describe = subprocess.run(
        ["git", "-C", str(REPO), "describe", "--tags", "--always"],
        capture_output=True,
        text=True,
        check=False,
    )
    if describe.returncode != 0:
        pytest.skip("not running from a git checkout")

    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs" / "a.dzn").write_text("x")
    cfg = tmp_path / "sweep.toml"
    cfg.write_text(MINIMAL_CONFIG)
    assert cli.main(["build", str(cfg), f"-Droot={tmp_path}"]) == 0

    data = json.loads((tmp_path / "experiments" / "latest" / "tasks.json").read_text())
    assert data["scut_source"].startswith(describe.stdout.strip())
