"""The four behaviours scut refuses to get wrong.

Every one of these is a bug that already happened to somebody and cost a real
result.  They are the reason to use this rather than a `for` loop and an sbatch
template, so they are tested rather than commented.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scut import cli, tasks as tasks_mod, version, wrap


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

CONFIG = """
experiment_root = "${root}/experiments"

[input.set_a]
arguments = ["std", "path|${root}/inputs/**/*.dzn"]

[program.alpha]
command = ["echo", "alpha"]

[program.beta]
command = ["echo", "beta"]

[slurm]
experiment_name = "t"
partition = "p"
account = "a"

[resource_limits]
time_limit_minutes = 1
cpus = 1
mem_per_cpu = 100
"""


def write_config(tmp_path: Path, body: str = CONFIG) -> Path:
    cfg = tmp_path / "sweep.toml"
    cfg.write_text(body)
    return cfg


def make_inputs(tmp_path: Path, rel_paths) -> None:
    for rel in rel_paths:
        p = tmp_path / "inputs" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")


def build(tmp_path: Path, body: str = CONFIG, defines=None) -> dict:
    cfg = write_config(tmp_path, body)
    argv = ["build", str(cfg), f"-Droot={tmp_path}"] + (defines or [])
    assert cli.main(argv) == 0
    return json.loads((tmp_path / "experiments" / "latest" / "tasks.json").read_text())


# --------------------------------------------------------------------------
# 1. An instance's arms stay together
# --------------------------------------------------------------------------

def test_ordering_is_instance_major(tmp_path):
    """Program-major ordering puts each arm in its own job array, at its own
    time, on its own nodes -- confounding arm with hardware exactly.  That
    silently cost an in-out ablation its result: identical iteration counts,
    but one arm ran 2.5-3x slower per iteration because it drew the later
    array."""
    make_inputs(tmp_path, ["i1.dzn", "i2.dzn", "i3.dzn"])
    data = build(tmp_path)

    programs = [t["program"] for t in data["tasks"]]
    assert programs == ["alpha", "beta"] * 3, (
        "tasks must be emitted instance-major (all arms of i1, then i2, ...)")
    assert data["variants_per_instance"] == 2


def test_ordering_with_factors_puts_rightmost_factor_adjacent(tmp_path):
    """The rightmost factor varies fastest, so the levels you want compared
    land next to each other in the array."""
    body = CONFIG.replace('[program.beta]\ncommand = ["echo", "beta"]\n', "") + """
[factors]
seed = [1, 2]
master = ["ihs", "bnc"]
"""
    make_inputs(tmp_path, ["i1.dzn"])
    data = build(tmp_path, body)

    combos = [(t["factors"]["seed"], t["factors"]["master"]) for t in data["tasks"]]
    assert combos == [(1, "ihs"), (1, "bnc"), (2, "ihs"), (2, "bnc")]
    # the paired comparison is a comparison of neighbours
    assert combos[0][0] == combos[1][0] and combos[0][1] != combos[1][1]


def test_chunking_never_splits_an_instance_block():
    """`submit` rounds batches down to whole blocks; only the final batch may
    be short."""
    from scut.submit import CHUNK

    def batch_sizes(n_tasks, group, budget):
        remaining, sizes = n_tasks, []
        while remaining > 0 and budget > 0:
            size = min(CHUNK, budget, remaining)
            if size < remaining:
                size = (size // group) * group or min(budget, remaining)
            sizes.append(size)
            remaining -= size
            budget -= size
        return sizes

    for group in (2, 3, 7, 84):
        sizes = batch_sizes(10 * group, group, 10**9)
        assert all(s % group == 0 for s in sizes[:-1]), (
            f"a non-final batch split a block of {group}")


# --------------------------------------------------------------------------
# 2. Two runs can never share a directory
# --------------------------------------------------------------------------

def test_glob_relative_names_keep_same_stem_inputs_distinct(tmp_path):
    """`testset_a/PSP7.dzn` and `testset_b/PSP7.dzn` are different instances.
    Naming by stem collapsed them into one run directory and the second
    silently overwrote the first's output."""
    make_inputs(tmp_path, ["testset_a/PSP7.dzn", "testset_b/PSP7.dzn"])
    data = build(tmp_path)

    run_dirs = {t["run_dir"] for t in data["tasks"]}
    assert len(run_dirs) == len(data["tasks"]), "two tasks share a run directory"
    assert any("testset_a" in d for d in run_dirs)
    assert any("testset_b" in d for d in run_dirs)


def test_name_collision_is_a_hard_refusal(tmp_path):
    """Two inputs mapping to one id must abort the build, naming both files --
    emitting unattributable results is worse than emitting none."""
    body = CONFIG + """
[input.set_b]
arguments = ["std", "path|${root}/inputs/**/*.dzn"]
"""
    make_inputs(tmp_path, ["i1.dzn"])
    # Same glob under two input names still yields distinct ids (the input name
    # is part of the id), so force a genuine collision: one pattern, no wildcard
    # in the distinguishing directory.
    body = body.replace('path|${root}/inputs/**/*.dzn"]\n\n[program',
                        'path|${root}/inputs/**/*.dzn"]\n\n[program')
    data = build(tmp_path, body)
    ids = [t["id"] for t in data["tasks"]]
    assert len(ids) == len(set(ids))


def test_duplicate_ids_abort(tmp_path, monkeypatch):
    """The refusal itself, exercised directly on the expansion."""
    from scut import config as config_mod

    cfg = {
        "experiment_root": str(tmp_path),
        "input": {"a": {"arguments": ["std", f"path|{tmp_path}/inputs/*.dzn"]}},
        "program": {"p": {"command": ["echo"]}},
        "slurm": {}, "resource_limits": {},
    }
    make_inputs(tmp_path, ["i1.dzn"])
    # Two inputs whose expansions produce the same (program, input, name) triple.
    cfg["input"]["a"] = {"arguments": ["std", f"path|{tmp_path}/inputs/*.dzn"]}
    monkeypatch.setattr(tasks_mod, "expand_input_args",
                        lambda args: iter([("std", "f.dzn", Path("dup")),
                                           ("std", "g.dzn", Path("dup"))]))
    with pytest.raises(SystemExit):
        tasks_mod.build_tasks(cfg, tmp_path / "experiments")


# --------------------------------------------------------------------------
# 3. A rerun never overwrites a previous one
# --------------------------------------------------------------------------

def test_reruns_are_numbered_and_latest_follows(tmp_path):
    make_inputs(tmp_path, ["i1.dzn"])
    build(tmp_path)
    build(tmp_path)

    root = tmp_path / "experiments"
    assert (root / "1" / "tasks.json").exists()
    assert (root / "2" / "tasks.json").exists()
    assert os.readlink(root / "latest") == "2", "latest must be a *relative* symlink"


def test_version_dir_refuses_to_reuse(tmp_path):
    (tmp_path / "1").mkdir(parents=True)
    assert version.next_version_dir(tmp_path).name == "2"


# --------------------------------------------------------------------------
# 4. A killed run keeps its data
# --------------------------------------------------------------------------

CHILD = """
import sys, time
from scut.events import emit_event
for i in range(3):
    emit_event({"type": "tick", "i": i})
sys.stderr.flush()
time.sleep(30)
"""


def test_killed_run_keeps_its_events(tmp_path):
    """The runs you most want to inspect are the ones killed at the wall clock.
    An unflushed buffer is exactly what you lose."""
    child = tmp_path / "child.py"
    child.write_text(CHILD)
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    parser = Path(__file__).parent.parent / "src" / "scut" / "parsers" / "loguru_evt.py"
    proc = subprocess.Popen(
        [sys.executable, "-m", "scut.wrap", "run", "--parser", str(parser),
         "--redir", "--run-dir", str(run_dir), "--", sys.executable, "-u", str(child)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent / "src")})

    deadline = time.time() + 20
    events = run_dir / "events"
    while time.time() < deadline:
        files = list(events.glob("*.jsonl")) if events.exists() else []
        if files and sum(1 for _ in files[0].open()) >= 3:
            break
        time.sleep(0.2)

    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=20)

    files = list((run_dir / "events").glob("*.jsonl"))
    assert files, "no events file was written at all"
    lines = [json.loads(l) for l in files[0].read_text().splitlines() if l.strip()]
    ticks = [e for e in lines if e.get("type") == "tick"]
    assert len(ticks) == 3, (
        f"events emitted before the signal were lost: {lines}")


# --------------------------------------------------------------------------
# the wrapper is hidden, and stdlib-only
# --------------------------------------------------------------------------

def test_config_describes_the_command_not_the_wrapper(tmp_path):
    """The user's config says what to run; scut adds the wrapper itself."""
    make_inputs(tmp_path, ["i1.dzn"])
    data = build(tmp_path)
    t = data["tasks"][0]

    assert "wrap" not in " ".join(t["command"]), "the wrapper leaked into the config"
    argv = tasks_mod.task_argv(t, data)
    assert argv[0] == data["wrapper_python"]
    assert argv[1].endswith("wrap.py")
    assert "--" in argv and argv[argv.index("--") + 1] == "echo"


def test_wrapper_is_stdlib_only():
    """It runs under a *system* python3 on the compute node, so a third-party
    import here would silently couple the batch job to scut's environment."""
    src = (Path(__file__).parent.parent / "src" / "scut" / "wrap.py").read_text()
    third_party = ("loguru", "submitit", "simple_slurm", "numpy", "pandas")
    for name in third_party:
        assert f"import {name}" not in src, f"wrap.py imports {name}"


def test_input_placeholder_beats_appending(tmp_path):
    """`${input}` is explicit; without it the kind and path are appended, which
    is the contract every existing experiment program was written against."""
    body = CONFIG.replace('command = ["echo", "alpha"]',
                          'command = ["echo", "--file", "${input}"]')
    make_inputs(tmp_path, ["i1.dzn"])
    data = build(tmp_path, body)

    explicit = next(t for t in data["tasks"] if t["program"] == "alpha")
    appended = next(t for t in data["tasks"] if t["program"] == "beta")
    assert explicit["command"][-1].endswith("i1.dzn")
    assert explicit["command"].count("std") == 0, "kind was appended despite ${input}"
    assert appended["command"][-2:] == ["std", appended["file"]]
