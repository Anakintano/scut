"""The postprocess hook: declared in the config, run once the campaign has finished.

Local runs are exercised end to end (a real wrapper, a real hook command).  On
Slurm, nothing is submitted: a stand-in executor records what would be queued,
and the job's function, `slurm.run_postprocess`, is called here as the node
would call it.
"""

from __future__ import annotations

import json
import pickle
import subprocess
import sys
import tomllib
import types
from contextlib import contextmanager
from pathlib import Path

import pytest
from test_toolchain import MINIMAL_CONFIG

from scut import alerts, cli, config, halt, postprocess
from scut.config import Refusal, ScutError
from scut.model import TasksFile
from scut.submit import slurm
from scut.wrap import create_halt

#: What the hook runs: write a file into the directory it was given.
WRITES_A_FILE = "import pathlib, sys; pathlib.Path(sys.argv[1], 'out.txt').write_text('hi')"


def hook_config(script: str = WRITES_A_FILE, extra: str = "") -> str:
    """MINIMAL_CONFIG plus a hook that runs `script` in the Python running the tests."""
    return (
        MINIMAL_CONFIG
        + f"""
[postprocess]
command = ["${{py}}", "-c", {json.dumps(script)}, "${{postprocess_dir}}"]
time_limit_minutes = 5
{extra}"""
    )


def build(tmp_path: Path, text: str, inputs: int = 2) -> Path:
    (tmp_path / "inputs").mkdir(exist_ok=True)
    for i in range(inputs):
        (tmp_path / "inputs" / f"f{i}.dzn").write_text("x")
    cfg = tmp_path / "sweep.toml"
    cfg.write_text(text)
    args = ["build", str(cfg), f"-Droot={tmp_path}", f"-Dpy={sys.executable}"]
    assert cli.main(args) == 0
    return (tmp_path / "experiments" / "latest" / "tasks.json").resolve()


def read(tasks: Path) -> TasksFile:
    data: TasksFile = json.loads(tasks.read_text())
    return data


def kinds() -> list[str]:
    """The postprocess alerts so far; the campaign's own are not in question here."""
    return [a.kind for a in alerts.load_all() if a.kind.startswith("postprocess.")]


# --------------------------------------------------------------------------
# the config
# --------------------------------------------------------------------------


def validate(extra: str):
    return config.validate(tomllib.loads(MINIMAL_CONFIG.replace("${root}", "/x") + extra), "c")


def test_a_config_without_a_hook_builds_the_tasks_json_it_always_did(tmp_path):
    tasks = build(tmp_path, MINIMAL_CONFIG)
    assert "postprocess" not in read(tasks)
    assert postprocess.status(read(tasks), tasks).line() == "postprocess: none"


def test_the_hook_is_recorded_with_its_placeholders_unfilled(tmp_path):
    """They name things that exist only once the campaign does."""
    tasks = build(tmp_path, hook_config())
    table = read(tasks)["postprocess"]
    assert table["time_limit_minutes"] == 5
    assert table["command"][-1] == "${postprocess_dir}"


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ('[postprocess]\ncommand = "python3 x.py"\ntime_limit_minutes = 5\n', "list of tokens"),
        ("[postprocess]\ncommand = []\ntime_limit_minutes = 5\n", "non-empty list"),
        ('[postprocess]\ncommand = ["x"]\n', "time_limit_minutes"),
        ('[postprocess]\ncommand = ["x"]\ntime_limit_minutes = 0\n', "positive whole number"),
        ('[postprocess]\ncommand = ["x"]\ntime_limit_minutes = 5\ncpu = 2\n', "unknown key"),
    ],
)
def test_a_malformed_hook_is_refused_at_build(extra, message):
    with pytest.raises(ScutError, match=message):
        validate(extra)


def test_a_task_may_not_use_the_hooks_placeholders():
    """Left alone, it would reach the program as the literal ``${tasks_json}``."""
    text = MINIMAL_CONFIG.replace('["echo", "alpha"]', '["echo", "${tasks_json}"]')
    with pytest.raises(ScutError, match=r"only \[postprocess\]"):
        config.validate(tomllib.loads(text.replace("${root}", "/x")), "c")


def test_the_command_is_filled_in_for_its_generation(tmp_path):
    tasks = build(tmp_path, hook_config())
    argv = postprocess.command(read(tasks)["postprocess"], tasks, 3)
    assert argv[-1] == str(tasks.parent / "postprocess" / "3")
    assert "${" not in " ".join(argv[:-1]).replace("${py}", "")


def test_an_escaped_dollar_in_the_command_stays_a_dollar(tmp_path):
    tasks = build(tmp_path, hook_config().replace('"time_limit', 'x = 1\n"time_limit', 0))
    table = read(tasks)["postprocess"]
    table["command"] = ["echo", "$HOME", "${postprocess_dir}", "${other}"]
    assert postprocess.command(table, tasks, 1)[1:] == [
        "$HOME",
        str(tasks.parent / "postprocess" / "1"),
        "${other}",
    ]


# --------------------------------------------------------------------------
# generations and `latest`
# --------------------------------------------------------------------------


def test_latest_only_moves_forward(tmp_path):
    tasks = build(tmp_path, hook_config())
    data = read(tasks)
    for _ in range(3):
        postprocess.begin(data, tasks)
    assert postprocess.repoint_latest(tasks, 2) is True
    assert postprocess.repoint_latest(tasks, 1) is False  # an older one that finished late
    assert postprocess.repoint_latest(tasks, 2) is False
    assert postprocess.repoint_latest(tasks, 3) is True
    link = tasks.parent / "postprocess" / "latest"
    assert link.is_symlink()
    assert link.readlink() == Path("3")  # relative: a copied campaign keeps working


def test_a_generation_number_is_never_reused(tmp_path):
    """A hook that was queued and never recorded still has its directory."""
    tasks = build(tmp_path, hook_config())
    data = read(tasks)
    (tasks.parent / "postprocess" / "4").mkdir(parents=True)
    assert postprocess.begin(data, tasks) == 5


# --------------------------------------------------------------------------
# a local run
# --------------------------------------------------------------------------


def run_local(tasks: Path, *flags: str) -> int:
    return cli.main(["submit", "--local", str(tasks), *flags])


def test_a_local_run_ends_with_the_hook_and_points_latest_at_it(tmp_path):
    tasks = build(tmp_path, hook_config())
    assert run_local(tasks) == 0
    generation = tasks.parent / "postprocess" / "1"
    assert (generation / "out.txt").read_text() == "hi"
    assert json.loads((generation / "outcome.json").read_text())["exit_code"] == 0
    assert (tasks.parent / "postprocess" / "latest" / "out.txt").read_text() == "hi"
    assert postprocess.status(read(tasks), tasks).line() == "postprocess: generation 1 landed"
    assert "postprocess.finished" in kinds()


def test_it_does_not_run_while_tasks_are_pending(tmp_path):
    tasks = build(tmp_path, hook_config())
    assert run_local(tasks, "--limit", "1") == 0
    assert not (tasks.parent / "postprocess").exists()
    status = postprocess.status(read(tasks), tasks)
    assert status.line() == "postprocess: waiting for the campaign to finish"
    assert run_local(tasks) == 0  # the rest: now it runs
    assert (tasks.parent / "postprocess" / "1" / "out.txt").exists()


def test_a_second_run_with_nothing_new_does_not_run_it_again(tmp_path):
    tasks = build(tmp_path, hook_config())
    assert run_local(tasks) == 0
    assert run_local(tasks) == 0
    assert sorted(p.name for p in (tasks.parent / "postprocess").iterdir()) == ["1", "latest"]


def test_postprocess_runs_it_again_as_a_new_generation(tmp_path):
    tasks = build(tmp_path, hook_config())
    assert run_local(tasks) == 0
    assert run_local(tasks, "--postprocess") == 0
    assert (tasks.parent / "postprocess" / "1" / "out.txt").exists()  # not overwritten
    assert (tasks.parent / "postprocess" / "2" / "out.txt").exists()
    assert (tasks.parent / "postprocess" / "latest").readlink() == Path("2")


def test_a_failing_hook_leaves_latest_alone_and_says_so(tmp_path):
    tasks = build(tmp_path, hook_config())
    assert run_local(tasks) == 0
    broken = read(tasks)
    broken["postprocess"]["command"] = [sys.executable, "-c", "raise SystemExit(3)"]
    tasks.write_text(json.dumps(broken))
    assert run_local(tasks, "--postprocess") == 1
    status = postprocess.status(read(tasks), tasks)
    assert status.line() == "postprocess: generation 2 failed (exit code 3)"
    assert (tasks.parent / "postprocess" / "latest").readlink() == Path("1")
    assert "postprocess.failed" in kinds()


def test_failed_tasks_still_get_their_report(tmp_path):
    """A campaign with failures is one to look at: the hook runs, `afterany`."""
    text = hook_config().replace('["echo", "alpha"]', '["false"]')
    tasks = build(tmp_path, text)
    assert run_local(tasks) == 1
    assert (tasks.parent / "postprocess" / "1" / "out.txt").exists()


def test_a_halted_campaign_gets_no_hook(tmp_path, capsys):
    tasks = build(tmp_path, hook_config())
    gone = {"dependency": "solver", "path": str(tmp_path / "gone"), "expected": "ab" * 32}
    create_halt(
        halt.path(tasks), [{**gone, "found": None}], when="start", task_id=None, run_dir=tmp_path
    )
    assert run_local(tasks) == 1  # refused
    assert "still changed" in capsys.readouterr().err
    assert not (tasks.parent / "postprocess").exists()


def test_a_rerun_flag_on_a_campaign_without_a_hook_is_refused(tmp_path, capsys):
    tasks = build(tmp_path, MINIMAL_CONFIG)
    assert run_local(tasks, "--postprocess") == 1
    assert "declares no [postprocess]" in capsys.readouterr().err


def test_scheduling_with_the_flag_is_refused(tmp_path, capsys):
    tasks = build(tmp_path, hook_config())
    assert run_local(tasks, "--at", "+1h", "--postprocess") == 1
    assert "--postprocess is not supported with --at" in capsys.readouterr().err


def test_status_reports_the_hook(tmp_path, capsys):
    tasks = build(tmp_path, hook_config())
    assert cli.main(["status", str(tasks)]) == 0
    assert "postprocess: waiting for the campaign to finish)" in capsys.readouterr().out
    assert run_local(tasks) == 0
    capsys.readouterr()
    assert cli.main(["status", str(tasks), "--json"]) == 0
    hook = json.loads(capsys.readouterr().out)["postprocess"]
    assert hook == {"phase": "landed", "generation": 1, "why": None}


# --------------------------------------------------------------------------
# on Slurm: what is queued
# --------------------------------------------------------------------------


class Queue:
    """Stands in for submitit and for ``scancel``: records what is asked of them."""

    def __init__(self) -> None:
        self.arrays: list[dict] = []
        self.hooks: list[dict] = []
        self.cancelled: list[str] = []
        self.next_array = 100
        #: The array ids ``squeue`` shows; None for every one submitted.
        self.shown: list[str] | None = None


@pytest.fixture
def queue(monkeypatch):
    q = Queue()

    class Executor:
        def __init__(self, folder: str) -> None:
            self.params: dict = {}

        def update_parameters(self, **kw) -> None:
            self.params.update(kw)

        @contextmanager
        def batch(self):
            self.jobs: list = []
            yield
            q.arrays.append({**self.params, "size": len(self.jobs)})
            for i, job in enumerate(self.jobs):
                job.job_id = f"{q.next_array}_{i}"
            q.next_array += 1

        def submit(self, fn, *args):
            if fn is slurm.run_one:  # a task, queued inside `batch()`
                job = types.SimpleNamespace(job_id=None, fn=fn, args=args)
                self.jobs.append(job)
                return job
            q.hooks.append({**self.params, "fn": fn, "args": args})
            return types.SimpleNamespace(job_id=f"9{len(q.hooks)}")

    monkeypatch.setitem(sys.modules, "submitit", types.SimpleNamespace(AutoExecutor=Executor))
    monkeypatch.setattr(slurm, "get_submit_quota", lambda *_a, **_k: 1000)
    monkeypatch.setattr(slurm, "current_submitted_count", lambda: 0)
    monkeypatch.setattr(slurm, "cluster_config", lambda: "")

    real_run = subprocess.run

    def scancel(argv, **kwargs):
        """Only ``scancel`` and ``squeue`` are stood in for: `scut build` runs real programs too."""
        if argv[0] == "squeue":
            ids = q.shown if q.shown is not None else [str(100 + i) for i in range(len(q.arrays))]
            return subprocess.CompletedProcess(argv, 0, "\n".join(ids), "")
        if argv[0] != "scancel":
            return real_run(argv, **kwargs)
        q.cancelled.append(argv[1])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", scancel)
    return q


def test_the_hook_is_queued_after_the_last_array_and_waits_for_them(tmp_path, queue, monkeypatch):
    tasks = build(tmp_path, hook_config(), inputs=3)
    monkeypatch.setattr(slurm, "CHUNK", 2)
    assert slurm.submit(tasks) == 0
    assert [a["size"] for a in queue.arrays] == [2, 1]
    [hook] = queue.hooks
    assert hook["slurm_additional_parameters"]["dependency"] == "afterany:100:101"
    assert hook["timeout_min"] == 5
    assert hook["cpus_per_task"] == 1
    assert hook["name"] == f"t-v{tasks.parent.name}:postprocess"
    data = read(tasks)
    [run] = data["postprocess_runs"]
    assert (run["generation"], run["job_id"], run["after"]) == (1, "91", ["100", "101"])
    assert data["postprocess_due"] is False
    assert postprocess.status(data, tasks).line() == "postprocess: generation 1 in flight"
    assert (tasks.parent / "postprocess" / "1").is_dir()  # the job writes into it


def test_the_hook_does_not_wait_for_an_array_slurm_no_longer_shows(tmp_path, queue):
    """A task whose wrapper was killed stays ``submitted``, and names an array
    that ended long ago and may have been forgotten."""
    tasks = build(tmp_path, hook_config())
    assert slurm.submit(tasks) == 0
    queue.hooks.clear()
    queue.shown = []  # nothing is queued any more
    assert slurm.submit(tasks, rerun_postprocess=True) == 0
    [hook] = queue.hooks
    assert "dependency" not in hook["slurm_additional_parameters"]
    assert read(tasks)["postprocess_runs"][-1]["after"] == []


def test_the_hook_asks_for_what_the_config_says(tmp_path, queue):
    tasks = build(tmp_path, hook_config(extra="cpus = 2\nmem_per_cpu = 777\n"))
    assert slurm.submit(tasks) == 0
    [hook] = queue.hooks
    assert hook["cpus_per_task"] == 2
    assert hook["slurm_additional_parameters"]["mem-per-cpu"] == "777"


def test_no_hook_is_queued_for_a_campaign_that_declares_none(tmp_path, queue):
    tasks = build(tmp_path, MINIMAL_CONFIG)
    assert slurm.submit(tasks) == 0
    assert queue.hooks == []
    assert "postprocess_runs" not in read(tasks)


def test_a_slot_of_the_quota_is_kept_for_the_hook(tmp_path, queue, monkeypatch):
    """With room for exactly the tasks, the last one waits for the next submit
    rather than leaving the campaign with every task queued and no hook."""
    tasks = build(tmp_path, hook_config(), inputs=3)
    monkeypatch.setattr(slurm, "get_submit_quota", lambda *_a, **_k: 3)
    assert slurm.submit(tasks) == 0
    assert [a["size"] for a in queue.arrays] == [2]
    assert queue.hooks == []  # a task is still pending

    monkeypatch.setattr(slurm, "get_submit_quota", lambda *_a, **_k: 100)
    assert slurm.submit(tasks) == 0
    assert [a["size"] for a in queue.arrays] == [2, 1]
    [hook] = queue.hooks
    assert hook["slurm_additional_parameters"]["dependency"] == "afterany:100:101"


def test_no_room_for_the_hook_is_said_and_the_next_submit_queues_it(tmp_path, queue, monkeypatch):
    tasks = build(tmp_path, hook_config())
    assert slurm.submit(tasks) == 0
    queue.hooks.clear()
    # The hook is due again (as after a failure the user wants rerun), and the queue is full.
    monkeypatch.setattr(slurm, "current_submitted_count", lambda: 1000)
    assert slurm.submit(tasks, rerun_postprocess=True) == 0
    assert queue.hooks == []
    assert read(tasks)["postprocess_due"] is True  # remembered
    monkeypatch.setattr(slurm, "current_submitted_count", lambda: 0)
    assert slurm.submit(tasks) == 0
    assert len(queue.hooks) == 1  # nothing was pending, yet the due hook was queued


def test_new_work_cancels_a_hook_that_has_not_ended_and_queues_another(tmp_path, queue):
    tasks = build(tmp_path, hook_config())
    assert slurm.submit(tasks) == 0
    data = read(tasks)
    data["tasks"][0]["status"] = "pending"  # a rerun
    tasks.write_text(json.dumps(data))

    assert slurm.submit(tasks) == 0
    assert queue.cancelled == ["91"]
    runs = read(tasks)["postprocess_runs"]
    assert [(r["generation"], r.get("cancelled")) for r in runs] == [(1, True), (2, None)]
    assert "101" in runs[1]["after"]  # after the array of the rerun
    assert postprocess.status(read(tasks), tasks).line() == "postprocess: generation 2 in flight"


def test_the_old_hook_is_cancelled_at_once_even_if_the_new_work_does_not_all_fit(
    tmp_path, queue, monkeypatch
):
    """It must not run, or be released by its arrays, while the campaign has
    pending tasks; so it goes when `submit` sees them, not when a new one is queued."""
    tasks = build(tmp_path, hook_config(), inputs=3)
    assert slurm.submit(tasks) == 0
    data = read(tasks)
    for task in data["tasks"][:2]:
        task["status"] = "pending"
    tasks.write_text(json.dumps(data))

    monkeypatch.setattr(slurm, "get_submit_quota", lambda *_a, **_k: 2)  # room for one task
    assert slurm.submit(tasks) == 0
    assert queue.cancelled == ["91"]
    assert len(queue.hooks) == 1  # no new one yet: a task is still pending
    status = postprocess.status(read(tasks), tasks)
    assert status.line() == "postprocess: waiting for the campaign to finish"


def test_a_hook_that_has_ended_is_left_alone_by_new_work(tmp_path, queue):
    tasks = build(tmp_path, hook_config())
    assert slurm.submit(tasks) == 0
    (tasks.parent / "postprocess" / "1" / "outcome.json").write_text(
        json.dumps({"exit_code": 0, "signal": None})
    )
    data = read(tasks)
    data["tasks"][0]["status"] = "pending"
    tasks.write_text(json.dumps(data))

    assert slurm.submit(tasks) == 0
    assert queue.cancelled == []
    assert [r["generation"] for r in read(tasks)["postprocess_runs"]] == [1, 2]


def test_postprocess_replaces_a_hook_in_flight(tmp_path, queue):
    tasks = build(tmp_path, hook_config())
    assert slurm.submit(tasks) == 0
    assert slurm.submit(tasks, rerun_postprocess=True) == 0
    assert queue.cancelled == ["91"]
    assert [r["generation"] for r in read(tasks)["postprocess_runs"]] == [1, 2]


def test_the_flag_is_refused_for_a_campaign_without_a_hook(tmp_path, queue):
    tasks = build(tmp_path, MINIMAL_CONFIG)
    with pytest.raises(Refusal, match="declares no"):
        slurm.submit(tasks, rerun_postprocess=True)


# --------------------------------------------------------------------------
# on the node: the job
# --------------------------------------------------------------------------


def test_run_postprocess_is_picklable():
    """submitit ships it to the compute node, like `run_one`."""
    assert pickle.loads(pickle.dumps(slurm.run_postprocess)) is slurm.run_postprocess


@pytest.fixture
def finished(tmp_path, monkeypatch):
    """A campaign whose tasks have all run (locally, so each has an outcome),
    with the hook not yet run, as a hook job finds it."""
    monkeypatch.setattr(slurm, "SETTLE_PAUSE", 0)
    tasks = build(tmp_path, hook_config())
    data = read(tasks)
    hook = data.pop("postprocess")
    tasks.write_text(json.dumps(data))  # no hook: the local run ends without one
    assert run_local(tasks) == 0
    data = read(tasks)
    data["postprocess"] = hook
    tasks.write_text(json.dumps(data))
    return tasks


def node(tasks: Path) -> tuple[list[str], str, str, int]:
    """The arguments `attach_postprocess` gives the job, for a new generation."""
    data = read(tasks)
    generation = postprocess.begin(data, tasks)
    directory = postprocess.generation_dir(tasks, generation)
    return (
        postprocess.wrapper_argv(data, tasks, generation),
        str(directory),
        str(tasks),
        generation,
    )


def test_the_job_runs_the_command_and_points_latest_at_the_result(finished):
    argv, directory, tasks, generation = node(finished)
    assert slurm.run_postprocess(argv, directory, tasks, generation) == 0
    assert (Path(directory) / "out.txt").read_text() == "hi"
    assert (finished.parent / "postprocess" / "latest").readlink() == Path(str(generation))
    assert kinds() == ["postprocess.finished"]


def test_a_failing_command_fails_the_job_and_leaves_latest(finished):
    postprocess.repoint_latest(finished, 1)
    data = read(finished)
    data["postprocess"]["command"] = [sys.executable, "-c", "raise SystemExit(3)"]
    finished.write_text(json.dumps(data))
    argv, directory, tasks, generation = node(finished)
    with pytest.raises(slurm.RunFailedError) as e:
        slurm.run_postprocess(argv, directory, tasks, generation)
    assert e.value.exit_code == 3
    assert (finished.parent / "postprocess" / "latest").readlink() == Path("1")
    assert kinds() == ["postprocess.failed"]


def test_a_halted_campaign_runs_nothing(finished):
    create_halt(halt.path(finished), [], when="start", task_id=None, run_dir=finished.parent)
    argv, directory, tasks, generation = node(finished)
    assert slurm.run_postprocess(argv, directory, tasks, generation) == 0
    assert not (Path(directory) / "out.txt").exists()
    outcome = json.loads((Path(directory) / "outcome.json").read_text())
    assert outcome["skipped"] == "the campaign is halted"
    assert kinds() == []


def test_a_task_without_an_outcome_means_a_cancelled_campaign(finished):
    """What ``scancel`` leaves of a task that never started."""
    data = read(finished)
    victim = data["tasks"][0]
    victim["status"], victim["slurm_job_id"] = "submitted", "7_0"
    finished.write_text(json.dumps(data))
    (Path(victim["run_dir"]) / "outcome.json").unlink()

    argv, directory, tasks, generation = node(finished)
    assert slurm.run_postprocess(argv, directory, tasks, generation) == 0
    assert not (Path(directory) / "out.txt").exists()
    outcome = json.loads((Path(directory) / "outcome.json").read_text())
    assert "1 task(s) have no outcome" in outcome["skipped"]
    assert kinds() == []
    data = read(finished)
    postprocess.record(data, generation, job_id="1", after=[])
    status = postprocess.status(data, finished)
    assert status.phase == postprocess.Phase.SKIPPED
    assert status.line().startswith(f"postprocess: generation {generation} skipped (1 task(s)")


def test_an_outcome_that_is_only_late_to_appear_is_waited_for(finished, monkeypatch):
    """A task that has just ended on another node may not be visible yet (NFS)."""
    data = read(finished)
    victim = data["tasks"][0]
    victim["status"], victim["slurm_job_id"] = "submitted", "7_0"
    finished.write_text(json.dumps(data))
    outcome = Path(victim["run_dir"]) / "outcome.json"
    saved = outcome.read_text()
    outcome.unlink()

    def appears(_seconds):
        outcome.write_text(saved)

    monkeypatch.setattr("scut.submit.slurm.time.sleep", appears)
    argv, directory, tasks, generation = node(finished)
    assert slurm.run_postprocess(argv, directory, tasks, generation) == 0
    assert (Path(directory) / "out.txt").exists()


def test_a_hook_that_was_cancelled_on_purpose_does_not_raise_an_alarm(finished):
    argv, directory, tasks, generation = node(finished)
    data = read(finished)
    postprocess.record(data, generation, job_id="9", after=[])
    data["postprocess_runs"][-1]["cancelled"] = True
    finished.write_text(json.dumps(data))
    slurm.run_postprocess(argv, directory, tasks, generation)
    assert kinds() == []
    assert not (finished.parent / "postprocess" / "latest").exists()


def test_the_job_never_writes_tasks_json(finished):
    """Only ``scut submit``, under the lock, does."""
    before = finished.read_bytes()
    argv, directory, tasks, generation = node(finished)
    slurm.run_postprocess(argv, directory, tasks, generation)
    assert finished.read_bytes() == before


# --------------------------------------------------------------------------
# extending
# --------------------------------------------------------------------------


def test_extending_takes_the_hook_the_config_has_now(tmp_path):
    tasks = build(tmp_path, hook_config())
    (tmp_path / "inputs" / "f9.dzn").write_text("x")
    cfg = tmp_path / "sweep.toml"
    cfg.write_text(hook_config(extra="cpus = 4\n"))
    args = [
        "build",
        str(cfg),
        f"-Droot={tmp_path}",
        f"-Dpy={sys.executable}",
        "--extend",
        str(tasks),
    ]
    assert cli.main(args) == 0
    assert read(tasks)["postprocess"]["cpus"] == 4
    assert len(read(tasks)["tasks"]) == 3
