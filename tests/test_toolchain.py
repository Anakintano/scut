"""Checks on the toolchain itself, rather than on scut's behaviour.

Each one turns a convention from CONTRIBUTING.md into something CI enforces,
so a well-meant manual change fails loudly instead of silently winning.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from scut import cli, host
from scut import tasks as tasks_mod
from scut.config import Refusal
from scut.submit import local, slurm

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


def _runtime_imports(path: Path) -> set[str]:
    """Top-level modules `path` imports at run time (``TYPE_CHECKING`` blocks excluded)."""
    tree = ast.parse(path.read_text())
    skip = {
        id(node)
        for guard in ast.walk(tree)
        if isinstance(guard, ast.If) and ast.unparse(guard.test).endswith("TYPE_CHECKING")
        for stmt in guard.body
        for node in ast.walk(stmt)
    }
    found = set()
    for node in ast.walk(tree):
        if id(node) in skip:
            continue
        if isinstance(node, ast.Import):
            found |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module.split(".")[0])
    return found


@pytest.mark.parametrize(
    "rel", ["src/scut/wrap.py", "src/scut/parsers/loguru_evt.py"], ids=["wrap", "loguru_evt"]
)
def test_wrap_is_stdlib_only(rel):
    """The wrapper and the stock parser run under the compute node's python3,
    without scut's environment: an import outside the stdlib would fail there."""
    third_party = _runtime_imports(REPO / rel) - set(sys.stdlib_module_names) - {"__future__"}
    assert not third_party, f"{rel} imports {sorted(third_party)}; see wrap.py's docstring"


def _fake_python(tmp_path: Path, version: str) -> str:
    exe = tmp_path / "bin" / "python3"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_text(f"#!/bin/sh\necho {version}\n")
    exe.chmod(0o755)
    return str(exe)


def _minimal_campaign(tmp_path: Path) -> Path:
    (tmp_path / "inputs").mkdir(exist_ok=True)
    (tmp_path / "inputs" / "a.dzn").write_text("x")
    cfg = tmp_path / "sweep.toml"
    cfg.write_text(MINIMAL_CONFIG)
    return cfg


def test_build_records_the_wrapper_python_version(tmp_path):
    cfg = _minimal_campaign(tmp_path)
    assert cli.main(["build", str(cfg), f"-Droot={tmp_path}"]) == 0
    data = json.loads((tmp_path / "experiments" / "latest" / "tasks.json").read_text())
    probed = subprocess.run(
        [data["wrapper_python"], "-c", "import platform; print(platform.python_version())"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert data["wrapper_python_version"] == probed.stdout.strip()


def test_build_refuses_a_wrapper_python_below_the_floor(tmp_path, monkeypatch, capsys):
    cfg = _minimal_campaign(tmp_path)
    monkeypatch.setattr(tasks_mod, "_system_python3", lambda: _fake_python(tmp_path, "3 6 8"))
    assert cli.main(["build", str(cfg), f"-Droot={tmp_path}", "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert "3.6.8" in out["error"]
    assert "module load" in out["remedy"]
    assert not (tmp_path / "experiments" / "latest").exists()


def test_submit_refuses_when_the_wrapper_python_is_gone(tmp_path):
    """A retired software stack: refuse once, instead of failing every task."""
    cfg = _minimal_campaign(tmp_path)
    assert cli.main(["build", str(cfg), f"-Droot={tmp_path}"]) == 0
    tasks = (tmp_path / "experiments" / "latest" / "tasks.json").resolve()
    data = json.loads(tasks.read_text())
    data["wrapper_python"] = str(tmp_path / "retired" / "python3")
    tasks.write_text(json.dumps(data))

    with pytest.raises(Refusal, match="no longer exists"):
        local.run_local(tasks)
    with pytest.raises(Refusal, match="no longer exists"):
        slurm.submit(tasks)
    assert {t["status"] for t in json.loads(tasks.read_text())["tasks"]} == {"pending"}


@pytest.mark.parametrize(
    ("argv", "slurm_host", "refused"),
    [
        (["submit"], False, "needs Slurm"),
        (["nodes"], False, "needs Slurm"),
        (["submit", "--local"], True, "login node"),
        (["submit", "--local", "--at", "+1h"], True, "login node"),
        (["run", "true"], True, "login node"),
    ],
    ids=["submit-here", "nodes-here", "local-on-login", "at-on-login", "run-on-login"],
)
def test_each_machine_gets_one_way_of_running(
    tmp_path, monkeypatch, capsys, argv, slurm_host, refused
):
    """Refused first, before the command looks at anything (here: the tasks
    path does not even exist), and with the other way named as the remedy."""
    monkeypatch.setattr(host, "has_slurm", lambda: slurm_host)
    missing = str(tmp_path / "no-such" / "tasks.json")
    args = argv if argv[0] == "run" else [*argv, missing]
    assert cli.main(args) == 1
    err = capsys.readouterr().err
    assert refused in err
    assert ("--local" in err or "--sacct-file" in err) if not slurm_host else "scut submit" in err


def test_reading_commands_and_sacct_files_work_anywhere(tmp_path, monkeypatch):
    """Only running tasks is host-specific; the host check never fires here."""
    cfg = _minimal_campaign(tmp_path)
    for slurm_host in (False, True):
        monkeypatch.setattr(host, "has_slurm", lambda s=slurm_host: s)
        monkeypatch.setattr(host, "require_slurm", lambda *a, **k: pytest.fail("checked"))
        monkeypatch.setattr(host, "require_no_slurm", lambda *a, **k: pytest.fail("checked"))
        assert cli.main(["build", str(cfg), f"-Droot={tmp_path}"]) == 0
        tasks = str(tmp_path / "experiments" / "latest" / "tasks.json")
        assert cli.main(["plan", tasks]) == 0
        assert cli.main(["status", tasks]) == 0


def _help(monkeypatch, capsys, slurm_host: bool, *argv: str) -> str:
    monkeypatch.setattr(host, "has_slurm", lambda: slurm_host)
    with pytest.raises(SystemExit):
        cli.main([*argv, "--help"])
    return _flat(capsys.readouterr().out)


def _flat(text: str) -> str:
    """Without whitespace: argparse wraps lines, and breaks them at hyphens too."""
    return "".join(text.split())


def test_help_says_which_machine_this_is_and_marks_what_is_refused(monkeypatch, capsys):
    """Same commands everywhere; the help says which ones this machine refuses,
    and where to run them instead."""
    own = _help(monkeypatch, capsys, False)
    assert _flat("Here: this machine has no Slurm") in own
    assert (
        _flat("[here: --local only; to submit to Slurm, run it on the cluster's login node]") in own
    )
    assert _flat("[here: --sacct-file only") in own
    assert _flat("refused here") not in own.split(_flat("run one command"))[1].split("replay")[0]

    login = _help(monkeypatch, capsys, True)
    assert _flat("Here: this machine has Slurm") in login
    assert _flat("[here: Slurm only; for --local, run it on your own machine]") in login
    assert (
        _flat("(debugging) [refused here, a Slurm login node: run it on your own machine]") in login
    )

    submit = _help(monkeypatch, capsys, True, "submit")
    assert _flat("Here: this machine has Slurm") in submit
    assert _flat("local runs: refused here") in submit
    assert _flat("scheduling a local run (systemd user timer): refused here") in submit
    assert _flat("refused here, a Slurm login node") not in _help(
        monkeypatch, capsys, False, "submit"
    )
