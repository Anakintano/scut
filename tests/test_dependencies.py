"""Declared dependencies: validated, fingerprinted at build, and checked before
anything runs (both runners, a scheduled run, and ``build --extend``).

The repos here are real git repos in ``tmp_path``; nothing reads the user's
git configuration, so a signing hook or a default branch name cannot leak in.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from datetime import timedelta
from pathlib import Path

import pytest
from test_toolchain import MINIMAL_CONFIG

from scut import cli, clock, config, dependencies, extend, host, systemd
from scut.config import Refusal, ScutError
from scut.model import DependencySpec
from scut.submit import local, outcome, slurm

DEPENDENCY = """
[dependency.solver]
git  = "${root}/repo"
file = "${root}/repo/solver.bin"
"""


@pytest.fixture(autouse=True)
def plain_git(monkeypatch, tmp_path):
    """A git that ignores the user's and the system's configuration."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@example.org")


def git(repo: Path, *argv: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *argv], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def make_repo(root: Path) -> Path:
    """A work tree with one tracked source file, tagged v1, and an untracked "binary"."""
    repo = root / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q")
    (repo / "src.txt").write_text("one\n")
    git(repo, "add", "src.txt")
    git(repo, "commit", "-q", "-m", "one")
    git(repo, "tag", "v1")
    (repo / "solver.bin").write_bytes(b"built from one")
    return repo


def commit_two(repo: Path) -> str:
    (repo / "src.txt").write_text("two\n")
    git(repo, "commit", "-q", "-am", "two")
    return git(repo, "rev-parse", "HEAD")


def setup(tmp_path: Path, extra: str = DEPENDENCY) -> Path:
    make_repo(tmp_path)
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs" / "a.dzn").write_text("x")
    cfg = tmp_path / "sweep.toml"
    cfg.write_text(MINIMAL_CONFIG + extra)
    return cfg


def build(tmp_path: Path, cfg: Path, *defines: str) -> int:
    return cli.main(["build", str(cfg), f"-Droot={tmp_path}", *defines])


def tasks_json(tmp_path: Path) -> Path:
    return (tmp_path / "experiments" / "latest" / "tasks.json").resolve()


def statuses(tasks: Path) -> set[str]:
    return {t["status"] for t in json.loads(tasks.read_text())["tasks"]}


def json_out(capsys, argv: list[str]) -> tuple[int, dict]:
    code = cli.main(argv)
    return code, json.loads(capsys.readouterr().out)


# --------------------------------------------------------------------------
# validation
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("table", "message"),
    [
        ({"git": "/r", "branch": "main"}, "unknown key(s) ['branch']"),
        ({}, "at least one of"),
        ({"file": "/r/bin", "expect": "v1"}, "needs `git`"),
        ({"command": "minizinc --solvers-json"}, "list of tokens"),
        ({"command": []}, "list of tokens"),
        ({"git": ""}, "non-empty string"),
        ("/r", "must be a table"),
    ],
    ids=["unknown-key", "empty", "expect-without-git", "command-string", "command-empty",
         "git-empty", "not-a-table"],
)  # fmt: skip
def test_a_malformed_dependency_is_an_error(table, message):
    raw = tomllib.loads(MINIMAL_CONFIG.replace("${root}", "/r"))
    raw["dependency"] = {"solver": table}
    with pytest.raises(ScutError) as e:
        config.validate(raw, "sweep.toml")
    assert "[dependency.solver]" in str(e.value)
    assert message in str(e.value)


def test_dependencies_are_read_in_file_order():
    raw = tomllib.loads(MINIMAL_CONFIG.replace("${root}", "/r"))
    raw["dependency"] = {
        "b": {"command": ["minizinc", "--solvers-json"]},
        "a": {"git": "/r", "expect": "v1"},
    }
    cfg = config.validate(raw, "sweep.toml")
    assert list(cfg.dependencies) == ["b", "a"]
    assert cfg.dependencies["a"] == DependencySpec(git="/r", file=None, command=None, expect="v1")


# --------------------------------------------------------------------------
# fingerprints
# --------------------------------------------------------------------------


def spec(**kw) -> DependencySpec:
    return DependencySpec(**{"git": None, "file": None, "command": None, "expect": None, **kw})


def test_git_fingerprint_names_the_source_and_its_dirt(tmp_path):
    repo = make_repo(tmp_path)
    rec = dependencies.fingerprint("s", spec(git=str(repo)))["git"]
    assert rec == {
        "path": str(repo),
        "head": git(repo, "rev-parse", "HEAD"),
        "describe": "v1",
        "dirty": False,
    }

    (repo / "src.txt").write_text("edited\n")
    dirty = dependencies.fingerprint("s", spec(git=str(repo)))["git"]
    assert dirty["dirty"] is True
    assert dirty["describe"] == "v1-dirty"
    # An already-dirty tree, edited again, is a different tree.
    (repo / "src.txt").write_text("edited again\n")
    again = dependencies.fingerprint("s", spec(git=str(repo)))["git"]
    assert again["diff_sha256"] != dirty["diff_sha256"]


def test_an_untracked_file_does_not_make_a_tree_dirty(tmp_path):
    repo = make_repo(tmp_path)  # solver.bin is untracked
    assert dependencies.fingerprint("s", spec(git=str(repo)))["git"]["dirty"] is False


def test_file_and_command_fingerprints_are_sha256(tmp_path):
    import hashlib

    blob = tmp_path / "bin"
    blob.write_bytes(b"\x7fELF")
    argv = [sys.executable, "-c", "print('registry')"]
    rec = dependencies.fingerprint("s", spec(file=str(blob), command=argv))
    assert rec["file"] == {"path": str(blob), "sha256": hashlib.sha256(b"\x7fELF").hexdigest()}
    assert rec["command"] == {"argv": argv, "sha256": hashlib.sha256(b"registry\n").hexdigest()}


def test_a_relative_path_is_recorded_absolute(tmp_path, monkeypatch):
    (tmp_path / "bin").write_bytes(b"x")
    monkeypatch.chdir(tmp_path)
    assert dependencies.fingerprint("s", spec(file="bin"))["file"]["path"] == str(tmp_path / "bin")


@pytest.mark.parametrize(
    ("kind", "message"),
    [
        ("missing-file", "does not exist"),
        ("not-a-repo", "not a git work tree"),
        ("no-dir", "not a directory"),
        ("command-fails", "exited 3: broken registry"),
        ("command-missing", "not found"),
    ],
)
def test_nothing_to_record_is_an_error(tmp_path, kind, message):
    (tmp_path / "plain").mkdir()
    s = {
        "missing-file": spec(file=str(tmp_path / "nope")),
        "not-a-repo": spec(git=str(tmp_path / "plain")),
        "no-dir": spec(git=str(tmp_path / "nope")),
        "command-fails": spec(
            command=[
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('broken registry\\n'); sys.exit(3)",
            ]
        ),
        "command-missing": spec(command=[str(tmp_path / "no-such-program")]),
    }[kind]
    with pytest.raises(ScutError, match=message):
        dependencies.fingerprint("s", s)


# --------------------------------------------------------------------------
# build
# --------------------------------------------------------------------------


def test_build_records_dependencies_and_plan_shows_them(tmp_path, capsys):
    cfg = setup(tmp_path)
    assert build(tmp_path, cfg) == 0
    data = json.loads(tasks_json(tmp_path).read_text())
    rec = data["dependencies"]["solver"]
    assert rec["git"]["describe"] == "v1"
    assert rec["file"]["path"] == str(tmp_path / "repo" / "solver.bin")

    capsys.readouterr()
    assert cli.main(["plan", str(tasks_json(tmp_path))]) == 0
    out = capsys.readouterr().out
    line = next(ln for ln in out.splitlines() if "solver:" in ln)
    assert line.split()[0] == "dependencies"
    assert f"git v1 ({rec['git']['head'][:12]})" in line
    assert f"file {rec['file']['sha256'][:12]}" in line
    assert "dirty" not in line


def test_a_config_without_dependencies_records_none(tmp_path):
    cfg = setup(tmp_path, extra="")
    assert build(tmp_path, cfg) == 0
    assert "dependencies" not in json.loads(tasks_json(tmp_path).read_text())


PINNED = DEPENDENCY + 'expect = "${pin}"\n'


@pytest.mark.parametrize("pin", ["v1", "HEAD~0"])
def test_build_accepts_a_matching_pin(tmp_path, pin):
    cfg = setup(tmp_path, PINNED)
    assert build(tmp_path, cfg, f"-Dpin={pin}") == 0
    assert (
        json.loads(tasks_json(tmp_path).read_text())["dependencies"]["solver"]["git"]["expect"]
        == pin
    )


def test_build_refuses_a_pin_that_does_not_match(tmp_path, capsys):
    cfg = setup(tmp_path, PINNED)
    commit_two(tmp_path / "repo")
    code, out = json_out(capsys, ["build", str(cfg), f"-Droot={tmp_path}", "-Dpin=v1", "--json"])
    assert code == 1
    assert "[dependency.solver]" in out["error"]
    assert "'v1'" in out["error"]
    assert "check out v1" in out["remedy"]
    assert not (tmp_path / "experiments" / "1").exists(), "a refused build left a numbered dir"


def test_build_refuses_a_pin_that_names_no_commit(tmp_path, capsys):
    cfg = setup(tmp_path, PINNED)
    code, out = json_out(
        capsys, ["build", str(cfg), f"-Droot={tmp_path}", "-Dpin=deadbeef", "--json"]
    )
    assert code == 1
    assert "names no commit" in out["error"]


def test_build_refuses_a_dirty_pinned_tree(tmp_path, capsys):
    cfg = setup(tmp_path, PINNED)
    (tmp_path / "repo" / "src.txt").write_text("edited\n")
    code, out = json_out(capsys, ["build", str(cfg), f"-Droot={tmp_path}", "-Dpin=v1", "--json"])
    assert code == 1
    assert "uncommitted changes" in out["error"]
    assert "stash" in out["remedy"]


def test_an_unpinned_dirty_tree_is_recorded_with_a_warning(tmp_path, capsys):
    cfg = setup(tmp_path)
    (tmp_path / "repo" / "src.txt").write_text("edited\n")
    assert build(tmp_path, cfg) == 0
    assert "uncommitted changes" in capsys.readouterr().err
    git_rec = json.loads(tasks_json(tmp_path).read_text())["dependencies"]["solver"]["git"]
    assert git_rec["dirty"] is True
    assert "diff_sha256" in git_rec


def test_build_fails_when_a_declared_file_is_missing(tmp_path):
    cfg = setup(tmp_path)
    (tmp_path / "repo" / "solver.bin").unlink()
    assert build(tmp_path, cfg) == 1
    assert not (tmp_path / "experiments" / "latest").exists()


# --------------------------------------------------------------------------
# submit
# --------------------------------------------------------------------------


def test_submit_local_refuses_after_the_binary_changed(tmp_path, capsys):
    cfg = setup(tmp_path)
    assert build(tmp_path, cfg) == 0
    tasks = tasks_json(tmp_path)
    (tmp_path / "repo" / "solver.bin").write_bytes(b"built from two")

    code, out = json_out(capsys, ["submit", "--local", str(tasks), "--json"])
    assert code == 1
    assert "solver:" in out["error"]
    assert str(tmp_path / "repo" / "solver.bin") in out["error"]
    assert out["remedy"] == "restore the recorded version, or `scut build` a new campaign"
    assert statuses(tasks) == {"pending"}

    (tmp_path / "repo" / "solver.bin").write_bytes(b"built from one")  # restored
    assert cli.main(["submit", "--local", str(tasks)]) == 0
    assert statuses(tasks) == {"done"}


def test_submit_refuses_after_head_moved(tmp_path):
    cfg = setup(tmp_path)
    assert build(tmp_path, cfg) == 0
    tasks = tasks_json(tmp_path)
    head = commit_two(tmp_path / "repo")
    with pytest.raises(Refusal) as e:
        local.run_local(tasks)
    assert "was at v1" in e.value.message
    assert head[:12] in e.value.message


def test_submit_refuses_when_a_file_is_gone(tmp_path):
    cfg = setup(tmp_path)
    assert build(tmp_path, cfg) == 0
    (tmp_path / "repo" / "solver.bin").unlink()
    with pytest.raises(Refusal, match="does not exist"):
        local.run_local(tasks_json(tmp_path))


def test_a_timed_run_that_refuses_records_failed(tmp_path):
    """What an --at timer does when it fires: the outcome says why."""
    cfg = setup(tmp_path)
    assert build(tmp_path, cfg) == 0
    tasks = tasks_json(tmp_path)
    (tmp_path / "repo" / "solver.bin").write_bytes(b"built from two")
    with pytest.raises(Refusal):
        local.run_local(tasks, schedule_id="scut-t-v1-x")
    recorded = json.loads(outcome.path(tasks, "scut-t-v1-x").read_text())
    assert recorded["outcome"] == "failed"
    assert "solver.bin" in recorded["error"]
    assert statuses(tasks) == {"pending"}


def test_scheduling_refuses_too(tmp_path):
    cfg = setup(tmp_path)
    assert build(tmp_path, cfg) == 0
    (tmp_path / "repo" / "solver.bin").write_bytes(b"built from two")
    at = clock.now() + timedelta(hours=1)
    with pytest.raises(Refusal, match=r"solver\.bin"):
        systemd.plan(tasks_json(tmp_path), at=at, until=None, jobs=1, grace=None, wake=False)


def test_slurm_submit_refuses_before_asking_slurm_anything(tmp_path, monkeypatch):
    cfg = setup(tmp_path)
    assert build(tmp_path, cfg) == 0
    tasks = tasks_json(tmp_path)
    (tmp_path / "repo" / "solver.bin").write_bytes(b"built from two")
    monkeypatch.setattr(host, "has_slurm", lambda: True)
    monkeypatch.setattr(slurm, "get_submit_quota", lambda: pytest.fail("asked for the quota"))
    monkeypatch.setattr(
        slurm, "current_submitted_count", lambda: pytest.fail("asked for the queue")
    )
    assert cli.main(["submit", str(tasks)]) == 1
    assert statuses(tasks) == {"pending"}


def test_a_tasks_json_from_before_dependencies_still_submits(tmp_path):
    cfg = setup(tmp_path, extra="")
    assert build(tmp_path, cfg) == 0
    tasks = tasks_json(tmp_path)
    assert "dependencies" not in json.loads(tasks.read_text())
    assert local.run_local(tasks) == 0
    assert statuses(tasks) == {"done"}


# --------------------------------------------------------------------------
# build --extend
# --------------------------------------------------------------------------


def extend_argv(tmp_path: Path, cfg: Path) -> list[str]:
    return ["build", str(cfg), f"-Droot={tmp_path}", "--extend", str(tasks_json(tmp_path))]


def test_extend_passes_when_nothing_changed(tmp_path):
    cfg = setup(tmp_path)
    assert build(tmp_path, cfg) == 0
    (tmp_path / "inputs" / "b.dzn").write_text("x")
    assert cli.main(extend_argv(tmp_path, cfg)) == 0
    assert len(json.loads(tasks_json(tmp_path).read_text())["tasks"]) == 2


def test_extend_refuses_a_changed_dependency(tmp_path, capsys):
    cfg = setup(tmp_path)
    assert build(tmp_path, cfg) == 0
    before = tasks_json(tmp_path).read_text()
    (tmp_path / "inputs" / "b.dzn").write_text("x")
    commit_two(tmp_path / "repo")
    code, out = json_out(capsys, [*extend_argv(tmp_path, cfg), "--json"])
    assert code == 1
    assert "a dependency changed" in out["error"]
    assert "was at v1" in out["error"]
    assert tasks_json(tmp_path).read_text() == before


@pytest.mark.parametrize(
    ("built_with", "extended_with"),
    [("", DEPENDENCY), (DEPENDENCY, ""), (DEPENDENCY, DEPENDENCY.replace("solver.bin", "src.txt"))],
    ids=["declared-later", "dropped", "other-file"],
)
def test_extend_refuses_a_different_declaration(tmp_path, built_with, extended_with):
    cfg = setup(tmp_path, built_with)
    assert build(tmp_path, cfg) == 0
    cfg.write_text(MINIMAL_CONFIG + extended_with)
    loaded, variables, _, _ = config.load(cfg, [f"root={tmp_path}"])
    with pytest.raises(extend.ExtendRefused, match=r"\[dependency\.solver\] differs"):
        extend.extend(tasks_json(tmp_path), loaded, variables, cfg)
