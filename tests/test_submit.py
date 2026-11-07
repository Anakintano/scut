"""Quota accounting: a pending array remainder is one squeue row but many jobs."""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import types
from pathlib import Path
from typing import ClassVar

import pytest
from test_toolchain import MINIMAL_CONFIG

from scut import alerts, cli
from scut.config import Refusal, ScutError
from scut.model import ResourceLimits, SlurmSpec
from scut.submit import slurm
from scut.submit.slurm import _array_task_count, current_submitted_count


@pytest.mark.parametrize(
    ("job_id", "expected"),
    [
        ("662099", 1),
        ("662100_351", 1),
        ("662100_[352-467%256]", 116),
        ("7_[1,3,5-7]", 5),
        ("8_[0-10:2]", 6),
    ],
)
def test_array_task_count(job_id, expected):
    assert _array_task_count(job_id) == expected


def _fake_squeue(monkeypatch, *, stdout="", returncode=0, stderr="", missing=False):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if missing:
            raise FileNotFoundError(argv[0])
        if returncode and kwargs.get("check"):
            raise subprocess.CalledProcessError(returncode, argv, stdout, stderr)
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    monkeypatch.setattr("scut.submit.slurm.subprocess.run", fake_run)
    return calls


def test_submitted_count_expands_pending_array(monkeypatch):
    calls = _fake_squeue(monkeypatch, stdout="662099\n662100_[352-467%256]\n662100_351\n")
    assert current_submitted_count() == 1 + 116 + 1
    assert calls == [["squeue", "--me", "--noheader", "--format=%i"]]


def test_submitted_count_empty_queue(monkeypatch):
    _fake_squeue(monkeypatch, stdout="")
    assert current_submitted_count() == 0


def test_submitted_count_squeue_missing(monkeypatch):
    """No Slurm on this machine: a one-line error, not a traceback."""
    _fake_squeue(monkeypatch, missing=True)
    with pytest.raises(ScutError) as e:
        current_submitted_count()
    assert str(e.value) == "squeue not found; please check your Slurm configuration"


def test_submitted_count_squeue_fails(monkeypatch):
    _fake_squeue(
        monkeypatch,
        returncode=1,
        stderr="slurm_load_jobs error: Unable to contact slurm controller\n",
    )
    with pytest.raises(ScutError) as e:
        current_submitted_count()
    assert str(e.value) == (
        "squeue failed: slurm_load_jobs error: Unable to contact slurm controller"
    )


def test_run_one_is_picklable():
    """submitit ships `run_one` to the compute node; a closure would not survive."""
    import pickle

    assert pickle.loads(pickle.dumps(slurm.run_one)) is slurm.run_one


def test_run_one_returns_on_success_and_raises_on_failure(tmp_path):
    """submitit marks a task FAILED only on an exception: a failed run must raise."""
    ok = [sys.executable, "-c", "pass"]
    assert slurm.run_one(ok, str(tmp_path / "ok")) == 0
    with pytest.raises(slurm.RunFailedError) as e:
        slurm.run_one([sys.executable, "-c", "raise SystemExit(3)"], str(tmp_path / "bad"))
    assert e.value.exit_code == 3


def test_run_failed_survives_pickling():
    """submitit pickles the exception back to the submitting side."""
    import pickle

    back = pickle.loads(pickle.dumps(slurm.RunFailedError(75)))
    assert isinstance(back, slurm.RunFailedError)
    assert back.exit_code == 75
    assert "exited 75" in str(back)


def _built(tmp_path, config: str) -> Path:
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs" / "a.dzn").write_text("x")
    cfg = tmp_path / "sweep.toml"
    cfg.write_text(config)
    assert cli.main(["build", str(cfg), f"-Droot={tmp_path}"]) == 0
    return (tmp_path / "experiments" / "latest" / "tasks.json").resolve()


def test_slurm_spec_reads_what_was_written(tmp_path):
    tasks = _built(tmp_path, MINIMAL_CONFIG)
    spec, limits = slurm.slurm_spec(json.loads(tasks.read_text()), tasks)
    assert spec == SlurmSpec(experiment_name="t", partition="p", account="a")
    assert limits == ResourceLimits(time_limit_minutes=1, cpus=1, mem_per_cpu=100)


def test_a_missing_slurm_key_is_refused_at_submit_not_at_build(tmp_path, monkeypatch):
    """Build accepts a partial [slurm] (a local-only campaign needs none of it);
    submitting it names every missing key, before asking Slurm for anything."""
    partial = MINIMAL_CONFIG.replace('account = "a"\n', "").replace("cpus = 1\n", "")
    tasks = _built(tmp_path, partial)
    calls = _fake_squeue(monkeypatch)
    monkeypatch.setattr(slurm, "get_submit_quota", lambda: pytest.fail("asked for the quota"))
    with pytest.raises(Refusal) as e:
        slurm.submit(tasks)
    assert "[slurm].account" in e.value.message
    assert "[resource_limits].cpus" in e.value.message
    assert str(tmp_path / "sweep.toml") in e.value.message
    assert calls == []
    assert {t["status"] for t in json.loads(tasks.read_text())["tasks"]} == {"pending"}


# --------------------------------------------------------------------------
# what reaches submitit: mail, and array names (nothing is submitted)
# --------------------------------------------------------------------------


class FakeExecutor:
    """Stands in for submitit.AutoExecutor: records parameters per array."""

    arrays: ClassVar[list[dict]] = []

    def __init__(self, folder: str) -> None:
        self.params: dict = {}
        self.next_id = 100

    def update_parameters(self, **kw) -> None:
        self.params.update(kw)

    @contextlib.contextmanager
    def batch(self):
        jobs: list = []
        self._jobs = jobs
        yield
        FakeExecutor.arrays.append({**self.params, "size": len(jobs)})
        for i, job in enumerate(jobs):
            job.job_id = f"{self.next_id}_{i}"
        self.next_id += 1

    def submit(self, fn, *args):
        job = types.SimpleNamespace(job_id=None, fn=fn, args=args)
        self._jobs.append(job)
        return job


@pytest.fixture
def fake_submitit(monkeypatch):
    import submitit

    FakeExecutor.arrays = []
    monkeypatch.setattr(submitit, "AutoExecutor", FakeExecutor)
    monkeypatch.setattr(slurm, "get_submit_quota", lambda: 5000)
    monkeypatch.setattr(slurm, "current_submitted_count", lambda: 0)
    return FakeExecutor.arrays


def _sleeper(tmp_path) -> Path:
    from test_schedule import build_sleeper

    return build_sleeper(tmp_path, exp="lift")


def _alerts_toml(text: str) -> None:
    from scut import notify

    notify.config_path().parent.mkdir(parents=True, exist_ok=True)
    notify.config_path().write_text(text)


def test_arrays_are_named_after_the_campaign_and_their_range(tmp_path, monkeypatch, fake_submitit):
    tasks = _sleeper(tmp_path)
    monkeypatch.setattr(slurm, "CHUNK", 2)
    assert slurm.submit(tasks) == 0
    version = tasks.parent.name
    assert [(a["name"], a["size"]) for a in fake_submitit] == [
        (f"lift-v{version}:1-2/4", 2),
        (f"lift-v{version}:3-4/4", 2),
    ]
    assert {t["status"] for t in json.loads(tasks.read_text())["tasks"]} == {"submitted"}


def test_no_slurm_table_means_no_mail(tmp_path, fake_submitit):
    _alerts_toml('[mail]\nto = "me@example.org"\n')
    assert slurm.submit(_sleeper(tmp_path)) == 0
    [array] = fake_submitit
    assert "mail-type" not in array["slurm_additional_parameters"]
    assert array["slurm_additional_parameters"]["ntasks"] == 1


@pytest.mark.parametrize(("mode", "mail_type"), [("failures", "FAIL"), ("all", "END,FAIL")])
def test_slurm_mail_sets_the_mail_type_and_no_mail_user(tmp_path, fake_submitit, mode, mail_type):
    _alerts_toml(f'[slurm]\nmail = "{mode}"\n')
    assert slurm.submit(_sleeper(tmp_path)) == 0
    [array] = fake_submitit
    extra = array["slurm_additional_parameters"]
    assert extra["mail-type"] == mail_type
    assert "mail-user" not in extra


def test_a_muted_campaign_is_submitted_without_mail(tmp_path, fake_submitit):
    _alerts_toml('[slurm]\nmail = "all"\n')
    tasks = _sleeper(tmp_path)
    alerts.mute(tasks)
    assert slurm.submit(tasks) == 0
    [array] = fake_submitit
    assert "mail-type" not in array["slurm_additional_parameters"]


@pytest.mark.parametrize(
    ("text", "complaint"),
    [
        ('[slurm]\nmail = "sometimes"\n', 'mail must be "failures" or "all"'),
        ('[slurm]\nmail = "all"\nmail_user = "me@x"\n', "unknown key(s) mail_user"),
    ],
)
def test_a_bad_slurm_table_stops_the_submission(tmp_path, fake_submitit, text, complaint):
    _alerts_toml(text)
    tasks = _sleeper(tmp_path)
    with pytest.raises(ScutError, match=re.escape(complaint)):
        slurm.submit(tasks)
    assert fake_submitit == []


# --------------------------------------------------------------------------
# Stopped between sbatch and tasks.json: the batch must not be submitted twice
# --------------------------------------------------------------------------


class Interrupted(Exception):  # noqa: N818 -- names the event, as the test reads it
    pass


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGHUP, signal.SIGTERM])
def test_a_signal_during_sbatch_waits_until_the_batch_is_recorded(
    tmp_path, monkeypatch, fake_submitit, signum
):
    """Ctrl-C, a dropped ssh session or a kill, arriving just as sbatch has
    accepted an array: the array is queued, so tasks.json must say so before
    scut stops, or the next submit queues the same tasks again."""
    tasks = _sleeper(tmp_path)
    monkeypatch.setattr(slurm, "CHUNK", 2)

    def stop(*_a):
        raise Interrupted

    previous = signal.signal(signum, stop)
    original_batch = FakeExecutor.batch

    @contextlib.contextmanager
    def batch_then_signal(self):
        with original_batch(self):
            yield
        os.kill(os.getpid(), signum)  # sbatch has returned: the array is queued

    monkeypatch.setattr(FakeExecutor, "batch", batch_then_signal)
    try:
        with pytest.raises(Interrupted):
            slurm.submit(tasks)
    finally:
        signal.signal(signum, previous)

    assert len(fake_submitit) == 1, "stopped after the first array"
    statuses = [(t["status"], t["slurm_job_id"]) for t in json.loads(tasks.read_text())["tasks"]]
    assert statuses == [
        ("submitted", "100_0"),
        ("submitted", "100_1"),
        ("pending", None),
        ("pending", None),
    ]
    assert signal.pthread_sigmask(signal.SIG_BLOCK, []) == set(), "signals unblocked again"


def test_a_failed_write_after_sbatch_is_kept_and_settled_by_the_next_submit(
    tmp_path, monkeypatch, fake_submitit
):
    """tasks.json cannot be written (home over quota, an NFS error) after sbatch
    accepted the array: its job ids go into a small file of their own, and the
    next submit records them instead of submitting those tasks again."""
    tasks = _sleeper(tmp_path)
    monkeypatch.setattr(slurm, "CHUNK", 2)
    from scut.submit.common import persist as real_persist

    def full_disk(*_a):
        raise OSError(122, "Disk quota exceeded")

    monkeypatch.setattr(slurm, "persist", full_disk)
    with pytest.raises(ScutError, match=r"job 100.*next `scut submit` records them"):
        slurm.submit(tasks)
    assert len(fake_submitit) == 1
    assert {t["status"] for t in json.loads(tasks.read_text())["tasks"]} == {"pending"}
    (kept,) = (tasks.parent / "unrecorded").iterdir()

    monkeypatch.setattr(slurm, "persist", real_persist)
    assert slurm.submit(tasks) == 0
    recorded = [(t["status"], t["slurm_job_id"]) for t in json.loads(tasks.read_text())["tasks"]]
    assert recorded[:2] == [("submitted", "100_0"), ("submitted", "100_1")]
    assert [a["size"] for a in fake_submitit] == [2, 2], "only the other two were submitted"
    assert not kept.exists()


def test_when_nothing_can_be_written_the_error_names_the_jobs(tmp_path, monkeypatch, fake_submitit):
    tasks = _sleeper(tmp_path)
    monkeypatch.setattr(slurm, "CHUNK", 2)

    def full_disk(*_a, **_k):
        raise OSError(122, "Disk quota exceeded")

    monkeypatch.setattr(slurm, "persist", full_disk)
    monkeypatch.setattr(slurm, "write_json", full_disk)
    with pytest.raises(ScutError, match=r"scancel 100") as e:
        slurm.submit(tasks)
    assert "100_0" in str(e.value)
