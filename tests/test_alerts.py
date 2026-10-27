"""The alert store: one file per alert, emitted once, acknowledged, pruned."""

from __future__ import annotations

import json
import multiprocessing
from datetime import timedelta
from pathlib import Path

import pytest
from test_schedule import build_sleeper

from scut import agent_help, alerts, clock
from scut.config import Refusal
from scut.model import Alert, CampaignRef
from scut.submit import local, slurm
from scut.wrap import OUTCOME_FILE


def _emit(key: str = "k", kind: str = "campaign.finished", what: str = "finished"):
    return alerts.emit(kind, what, key=key)


def _emit_new(*keys: str) -> list[Alert]:
    out = [_emit(key) for key in keys]
    assert None not in out, "an alert was not created"
    return [a for a in out if a is not None]


def test_store_follows_xdg_state_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert alerts.store_dir() == tmp_path / "scut" / "alerts"


def test_emitting_a_key_twice_gives_one_alert():
    first = _emit()
    assert first is not None
    assert first["id"] == alerts.alert_id("k")
    assert first["severity"] == "info"
    assert _emit() is None
    assert [a["id"] for a in alerts.load_all()] == [first["id"]]
    assert not list(alerts.store_dir().glob(".*.tmp")), "a temporary file was left behind"


def _emit_in_child(state_home: str, barrier) -> bool:  # pragma: no cover -- runs in a child
    import os

    os.environ["XDG_STATE_HOME"] = state_home
    barrier.wait()
    return alerts.emit("campaign.finished", "finished", key="race") is not None


def test_two_processes_emitting_at_once_converge_on_one_alert(tmp_path, monkeypatch):
    """The point of link-not-rename: exactly one emitter creates the alert."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    ctx = multiprocessing.get_context("spawn")
    n = 4
    with ctx.Manager() as manager:
        barrier = manager.Barrier(n)
        with ctx.Pool(n) as pool:
            created = pool.starmap(_emit_in_child, [(str(tmp_path), barrier)] * n)
    assert sorted(created) == [False] * (n - 1) + [True]
    assert len(list(alerts.store_dir().glob("*.json"))) == 1


def test_an_existing_alert_is_never_overwritten():
    [first] = _emit_new("k")
    alerts.ack([first["id"]])
    _emit()
    [stored] = alerts.load_all()
    assert stored.get("acked_at"), "a second emit undid the acknowledgement"


def test_an_unknown_kind_is_a_programming_error():
    with pytest.raises(ValueError, match="CATALOGUE"):
        alerts.emit("campaign.exploded", "boom", key="x")


def test_an_unwritable_store_is_a_warning_not_an_error(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setenv("XDG_STATE_HOME", str(blocker))
    assert _emit() is None


def test_subject_names_the_campaign_and_stays_one_short_line():
    ref: CampaignRef = {"tasks_path": "/x/3/tasks.json", "experiment_name": "lift", "version": "3"}
    assert alerts.subject(ref, "finished") == "lift#3: finished"
    long = alerts.subject(ref, "a\nb " + "x" * 200)
    assert "\n" not in long
    assert len(long) == alerts.SUBJECT_MAX


def test_ack_by_prefix_and_all():
    a, b, c = _emit_new("a", "b", "c")
    assert [x["id"] for x in alerts.ack([a["id"][:8]])] == [a["id"]]
    assert {x["id"] for x in alerts.unacknowledged()} == {b["id"], c["id"]}
    assert {x["id"] for x in alerts.ack([], every=True)} == {b["id"], c["id"]}
    assert alerts.unacknowledged() == []


def test_ack_refuses_an_unknown_or_ambiguous_id_and_writes_nothing():
    a, _ = _emit_new("a", "b")
    with pytest.raises(Refusal, match="matches 0 alerts"):
        alerts.ack([a["id"], "nope"])
    with pytest.raises(Refusal, match="matches 2 alerts"):
        alerts.ack([""])
    assert len(alerts.unacknowledged()) == 2


def test_prune_removes_only_old_acknowledged_alerts():
    old, recent, open_ = _emit_new("old", "recent", "open")
    alerts.ack([old["id"], recent["id"]])
    now = clock.now()
    stale = json.loads((alerts.store_dir() / f"{old['id']}.json").read_text())
    stale["acked_at"] = clock.iso(now - alerts.PRUNE_AFTER - timedelta(days=1))
    alerts.rewrite(stale)
    assert alerts.prune(now) == 1
    assert {a["id"] for a in alerts.load_all()} == {recent["id"], open_["id"]}


def test_agent_help_documents_every_alert_kind():
    text = agent_help.text()
    missing = [k for k in alerts.CATALOGUE if f"`{k}`" not in text]
    assert not missing, f"agent_help.md does not document alert kind(s) {missing}"


# --------------------------------------------------------------------------
# who emits what
# --------------------------------------------------------------------------


def _kinds() -> list[tuple[str, str]]:
    return [(a["kind"], a["severity"]) for a in alerts.load_all()]


def test_a_local_run_that_finishes_the_campaign_emits_campaign_finished(tmp_path):
    tasks = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks, limit=2)
    assert _kinds() == [], "a campaign with pending tasks is not finished"
    local.run_local(tasks, jobs=2)
    [a] = alerts.load_all()
    assert (a["kind"], a["severity"]) == ("campaign.finished", "warning")  # b, arm y fails
    assert a["subject"].endswith(": finished, 3 of 4 done, 1 failed")
    assert a["campaign"]["tasks_path"] == str(tasks)
    assert a["detail"]["counts"] == {"done": 3, "failed": 1}


def test_a_timed_local_run_emits_its_schedule_alert(tmp_path):
    tasks = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks, jobs=4, schedule_id="scut-t-1")
    assert sorted(_kinds()) == [("campaign.finished", "warning"), ("schedule.failed", "error")]
    [failed] = [a for a in alerts.load_all() if a["kind"] == "schedule.failed"]
    assert failed["key"] == "schedule.failed:scut-t-1"
    assert "1 of 4 failed" in failed["subject"]


def test_a_missed_timed_run_emits_schedule_missed(tmp_path):
    tasks = build_sleeper(tmp_path)
    local.run_local(tasks, not_after=clock.now() - timedelta(seconds=1), schedule_id="scut-t-2")
    assert _kinds() == [("schedule.missed", "warning")]


def test_an_interrupted_timed_run_emits_schedule_interrupted(tmp_path):
    tasks = build_sleeper(tmp_path, seconds=30)
    local.run_local(tasks, until=clock.now() + timedelta(seconds=1), schedule_id="scut-t-3")
    assert _kinds() == [("schedule.interrupted", "warning")]


def test_a_refused_timed_run_emits_schedule_failed_with_the_reason(tmp_path):
    tasks = build_sleeper(tmp_path)
    data = json.loads(tasks.read_text())
    data["wrapper_python"] = str(tmp_path / "gone" / "python3")
    tasks.write_text(json.dumps(data))
    with pytest.raises(Refusal):
        local.run_local(tasks, schedule_id="scut-t-4")
    [a] = alerts.load_all()
    assert a["kind"] == "schedule.failed"
    assert "refused to start" in a["subject"]
    assert "no longer exists" in a["detail"]["error"]


def test_an_untimed_local_run_emits_no_schedule_alert(tmp_path):
    tasks = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks, limit=1)
    assert _kinds() == []


def test_slurm_submit_emits_campaign_finished_once_reconcile_settles_the_last_task(tmp_path):
    """No Slurm is asked anything: with nothing pending, submit stops after reconcile."""
    tasks = build_sleeper(tmp_path)
    data = json.loads(tasks.read_text())
    for i, t in enumerate(data["tasks"]):
        t["status"], t["slurm_job_id"] = "submitted", f"7_{i}"
    tasks.write_text(json.dumps(data))
    [first, *rest] = data["tasks"]
    for t in rest:
        Path(t["run_dir"]).mkdir(parents=True)
        (Path(t["run_dir"]) / OUTCOME_FILE).write_text(json.dumps({"exit_code": 0}))
    assert slurm.submit(tasks) == 0
    assert _kinds() == [], "one task is still submitted"
    Path(first["run_dir"]).mkdir(parents=True)
    (Path(first["run_dir"]) / OUTCOME_FILE).write_text(json.dumps({"exit_code": 0}))
    assert slurm.submit(tasks) == 0
    assert slurm.submit(tasks) == 0
    assert _kinds() == [("campaign.finished", "info")]
