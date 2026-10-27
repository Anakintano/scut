"""The alert store: one file per alert, emitted once, acknowledged, pruned."""

from __future__ import annotations

import json
import multiprocessing
from datetime import timedelta

import pytest

from scut import agent_help, alerts, clock
from scut.config import Refusal
from scut.model import Alert, CampaignRef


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
