"""Quota accounting: a pending array remainder is one squeue row but many jobs."""

from __future__ import annotations

import subprocess

import pytest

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


def _capture_die(monkeypatch):
    messages = []

    def fake_die(message):
        messages.append(message)
        raise SystemExit(1)

    monkeypatch.setattr(slurm, "die", fake_die)
    return messages


def test_submitted_count_squeue_missing(monkeypatch):
    """No Slurm on this machine: a one-line error, not a traceback."""
    _fake_squeue(monkeypatch, missing=True)
    messages = _capture_die(monkeypatch)
    with pytest.raises(SystemExit):
        current_submitted_count()
    assert messages == ["squeue not found; please check your Slurm configuration"]


def test_submitted_count_squeue_fails(monkeypatch):
    _fake_squeue(
        monkeypatch,
        returncode=1,
        stderr="slurm_load_jobs error: Unable to contact slurm controller\n",
    )
    messages = _capture_die(monkeypatch)
    with pytest.raises(SystemExit):
        current_submitted_count()
    assert messages == ["squeue failed: slurm_load_jobs error: Unable to contact slurm controller"]


def test_run_one_is_picklable():
    """submitit ships `run_one` to the compute node; a closure would not survive."""
    import pickle

    assert pickle.loads(pickle.dumps(slurm.run_one)) is slurm.run_one
