"""Local runs now and later: time parsing, unit files, state, and the runner.

Nothing here touches the real systemd: every ``systemctl``/``loginctl`` call
goes through ``schedule._run``, which these tests replace.  The real thing is
exercised by ``test_schedule_systemd.py``, opt-in.  The local runs below are
real, though, against the fixture program in ``tests/fixtures/sleeper``.
"""
from __future__ import annotations

import json
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scut import agent_help, cli, schedule, submit
from scut.schedule import Refusal

SLEEPER = Path(__file__).parent / "fixtures" / "sleeper"
PARSER = Path(__file__).parent.parent / "src" / "scut" / "parsers" / "loguru_evt.py"
TZ = timezone(timedelta(hours=2))
BASE = datetime(2026, 10, 2, 20, 15, 0, tzinfo=TZ)


def build_sleeper(root: Path, seconds: float = 0.5, exp: str | None = None) -> Path:
    exp = exp or f"t{uuid.uuid4().hex[:8]}"
    assert cli.main(["build", str(SLEEPER / "sweep.toml"), f"-Dhere={SLEEPER}",
                     f"-Droot={root}", f"-Dexp={exp}", f"-Dseconds={seconds}",
                     f"-Dparser={PARSER}"]) == 0
    return (root / "experiments" / "latest" / "tasks.json").resolve()


def tasks_of(path: Path) -> list[dict]:
    return json.loads(path.read_text())["tasks"]


def events_of(task: dict) -> list[dict]:
    files = sorted((Path(task["run_dir"]) / "events").glob("*.jsonl"))
    return [json.loads(l) for f in files for l in f.read_text().splitlines() if l]


# --------------------------------------------------------------------------
# times
# --------------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("+30s", BASE + timedelta(seconds=30)),
    ("+1h30m", BASE + timedelta(hours=1, minutes=30)),
    ("+1d", BASE + timedelta(days=1)),
    ("22:00", BASE.replace(hour=22, minute=0)),               # still ahead: today
    ("07:30", BASE.replace(hour=7, minute=30) + timedelta(days=1)),   # passed: tomorrow
    ("20:15", BASE + timedelta(days=1)),                      # exactly now: tomorrow
    ("2026-10-03T01:00:00+02:00", datetime(2026, 10, 3, 1, 0, tzinfo=TZ)),
])
def test_parse_when(text, expected):
    assert schedule.parse_when(text, base=BASE) == expected


def test_parse_when_naive_iso_is_local():
    assert schedule.parse_when("2030-01-01T00:00").utcoffset() is not None


@pytest.mark.parametrize("bad", ["tomorrow", "+5x", "25:00", "+"])
def test_parse_when_refuses_nonsense(bad):
    with pytest.raises(Refusal):
        schedule.parse_when(bad, base=BASE)


def test_parse_duration():
    assert schedule.parse_duration("0s") == timedelta(0)
    assert schedule.parse_duration("15m") == timedelta(minutes=15)
    with pytest.raises(Refusal):
        schedule.parse_duration("15 minutes")


# --------------------------------------------------------------------------
# units
# --------------------------------------------------------------------------

def test_render_units():
    tasks = Path("/data/my exp/experiments/3/tasks.json")
    at = BASE.replace(hour=22, minute=0)
    argv = schedule.exec_argv(tasks, "scut-x-v3-20261002T220000", jobs=4,
                              until=at + timedelta(hours=8), not_after=at + timedelta(minutes=15),
                              python="/venv/bin/python")
    service, timer = schedule.render_units(
        "scut-x-v3-20261002T220000", tasks, at=at, argv=argv,
        until=at + timedelta(hours=8), wake=True, cwd="/data/my exp",
        path_env="/venv/bin:/usr/bin:/odd%dir")
    lines = service.splitlines()
    assert lines[0] == schedule.MARKER
    assert ('ExecStart=/venv/bin/python -m scut.cli submit --local '
            '"/data/my exp/experiments/3/tasks.json" --jobs 4 '
            '--schedule-id scut-x-v3-20261002T220000 '
            '--until 2026-10-03T06:00:00+02:00 '
            '--not-after 2026-10-02T22:15:00+02:00') in lines
    assert 'WorkingDirectory="/data/my exp"' in lines
    assert "Environment=PATH=/venv/bin:/usr/bin:/odd%%dir" in lines   # % escaped
    assert "X-ScutTasks=/data/my exp/experiments/3/tasks.json" in lines
    assert "X-ScutScheduledFor=2026-10-02T22:00:00+02:00" in lines
    assert "KillMode=mixed" in lines
    assert f"RuntimeMaxSec={8 * 3600 + 120}" in lines
    assert ("StandardOutput=append:/data/my exp/experiments/3/schedules/"
            "scut-x-v3-20261002T220000.log") in lines

    tl = timer.splitlines()
    assert "OnCalendar=2026-10-02 20:00:00 UTC" in tl              # DST-proof
    assert "Persistent=false" in tl                                # missed = skipped
    assert "WakeSystem=true" in tl
    assert "Unit=scut-x-v3-20261002T220000.service" in tl
    assert "WantedBy=timers.target" in tl


def test_make_id_is_unit_name_safe():
    sid = schedule.make_id("my exp/1.2", Path("/e/7/tasks.json"), BASE)
    assert sid == "scut-my_exp_1_2-v7-20261002T201500"


# --------------------------------------------------------------------------
# state, and talking to a fake systemd
# --------------------------------------------------------------------------

@pytest.mark.parametrize("outcome, service, timer, state", [
    (None, {}, {"NextElapseUSecRealtime": "Fri 2026-10-02 22:00:00 CEST"}, "scheduled"),
    (None, {"ActiveState": "active"}, {}, "running"),
    ({"outcome": "running"}, {"ActiveState": "active"}, {}, "running"),
    ({"outcome": "running"}, {"ActiveState": "inactive"}, {}, "lost"),
    ({"outcome": "done"}, {"ActiveState": "inactive"}, {}, "done"),
    ({"outcome": "missed"}, {}, {}, "missed"),
    (None, {"ActiveState": "inactive"}, {"NextElapseUSecRealtime": ""}, "missed"),
])
def test_derive_state(outcome, service, timer, state):
    assert schedule.derive_state(outcome, service, timer) == state


class FakeSystemd:
    """Records calls; answers ``show`` from a table; lingering configurable."""

    def __init__(self, linger="yes", next_elapse="Fri 2026-10-02 22:00:00 CEST"):
        self.calls, self.linger, self.next_elapse = [], linger, next_elapse
        self.active: set[str] = set()

    def __call__(self, argv):
        self.calls.append(argv)
        out = ""
        if argv[0] == "loginctl":
            out = self.linger + "\n"
        elif "show" in argv:
            unit = argv[3]
            if unit.endswith(".timer"):
                out = f"NextElapseUSecRealtime={self.next_elapse}\n"
            else:
                out = f"ActiveState={'active' if unit in self.active else 'inactive'}\n"
        return subprocess.CompletedProcess(argv, 0, out, "")


@pytest.fixture
def fake_systemd(tmp_path, monkeypatch):
    fake = FakeSystemd()
    monkeypatch.setattr(schedule, "_run", fake)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return fake


def _plan(tasks, **kw):
    at = schedule.now() + timedelta(hours=1)
    return schedule.plan(tasks, at=at, until=None, jobs=1,
                         grace=timedelta(minutes=15), wake=False, **kw)


def test_install_list_cancel_roundtrip(tmp_path, fake_systemd):
    tasks = build_sleeper(tmp_path)
    info = schedule.install(_plan(tasks))
    assert (schedule.unit_dir() / f"{info['id']}.timer").exists()
    assert ["systemctl", "--user", "enable", "--now", f"{info['id']}.timer"] \
        in fake_systemd.calls

    [s] = schedule.list_schedules()
    assert s["id"] == info["id"] and s["state"] == "scheduled"
    assert s["tasks_path"] == str(tasks) and s["counts"] == {"pending": 4}

    assert schedule.cancel([info["id"]])[0]["removed"]
    assert not list(schedule.unit_dir().glob("scut-*"))


def test_duplicate_schedule_is_refused(tmp_path, fake_systemd):
    tasks = build_sleeper(tmp_path)
    info = _plan(tasks)
    schedule.install(dict(info))
    with pytest.raises(Refusal, match="already exists"):
        schedule.install(dict(info))


def test_no_linger_is_refused_with_remedy(tmp_path, fake_systemd):
    fake_systemd.linger = "no"
    tasks = build_sleeper(tmp_path)
    with pytest.raises(Refusal) as e:
        schedule.install(_plan(tasks))
    assert "enable-linger" in (e.value.remedy or "")
    assert not list(schedule.unit_dir().glob("scut-*"))
    schedule.install(_plan(tasks), check_linger=False)       # explicit override works


def test_cancel_refuses_a_running_schedule_without_stop(tmp_path, fake_systemd):
    tasks = build_sleeper(tmp_path)
    info = schedule.install(_plan(tasks))
    fake_systemd.active.add(f"{info['id']}.service")
    with pytest.raises(Refusal) as e:
        schedule.cancel([info["id"]])
    assert "--stop" in (e.value.remedy or "")
    schedule.cancel([info["id"]], stop=True)
    assert ["systemctl", "--user", "stop", f"{info['id']}.service"] in fake_systemd.calls


def test_plan_refuses_the_past_and_an_inverted_window(tmp_path):
    tasks = build_sleeper(tmp_path)
    t = schedule.now()
    with pytest.raises(Refusal, match="not in the future"):
        schedule.plan(tasks, at=t - timedelta(seconds=1), until=None, jobs=1,
                      grace=None, wake=False)
    with pytest.raises(Refusal, match="not after"):
        schedule.plan(tasks, at=t + timedelta(hours=1), until=t + timedelta(minutes=5),
                      jobs=1, grace=None, wake=False)


def test_plan_targets_the_numbered_dir_not_latest(tmp_path):
    build_sleeper(tmp_path)
    info = _plan(tmp_path / "experiments" / "latest" / "tasks.json")
    assert "/latest/" not in info["tasks_path"]
    assert info["tasks_path"].endswith("/experiments/1/tasks.json")


def test_json_refusal_is_one_object_on_stdout(tmp_path, capsys):
    tasks = build_sleeper(tmp_path)
    capsys.readouterr()
    code = cli.main(["submit", "--local", str(tasks), "--json",
                     "--at", "2000-01-01T00:00"])
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    assert set(out) == {"error", "remedy"} and "future" in out["error"]


def test_dry_run_json_changes_nothing(tmp_path, capsys, fake_systemd):
    tasks = build_sleeper(tmp_path)
    capsys.readouterr()
    assert cli.main(["submit", "--local", str(tasks), "--json", "--dry-run",
                     "--at", "+1h", "--until", "+2h", "--jobs", "2"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] and "OnCalendar=" in out["units"]["timer"]
    at = datetime.fromisoformat(out["scheduled_for"])
    # --until counts from --at, not from now.
    assert datetime.fromisoformat(out["until"]) - at == timedelta(hours=2)
    assert out["exec_start"][-4:-2] == ["--until", out["until"]]
    assert fake_systemd.calls == []


@pytest.mark.parametrize("argv", [
    ["submit", "--at", "+1h"],                       # --at without --local
    ["submit", "--jobs", "2"],                       # local-only flag for Slurm
    ["submit", "--local", "--wake"],                 # --at-only flag without --at
])
def test_flag_combinations_are_refused(tmp_path, argv):
    tasks = build_sleeper(tmp_path)
    assert cli.main(argv + [str(tasks)]) == 1


# --------------------------------------------------------------------------
# the local runner, for real, against the fixture program
# --------------------------------------------------------------------------

def test_local_run_records_done_failed_and_timestamps(tmp_path, capsys):
    tasks = build_sleeper(tmp_path, seconds=0.2)
    capsys.readouterr()
    assert cli.main(["submit", "--local", str(tasks), "--json"]) == 1   # one cell fails
    out = json.loads(capsys.readouterr().out)          # child stdout kept off stdout
    assert out["outcome"] == "failed" and (out["done"], out["failed"]) == (3, 1)
    by_id = {t["id"]: t for t in tasks_of(tasks)}
    assert by_id["sleep/arm=y/cases/b"]["status"] == "failed"
    assert all(t["started_at"] and t["finished_at"] for t in by_id.values())


def test_jobs_run_in_parallel(tmp_path):
    tasks = build_sleeper(tmp_path, seconds=2)
    t0 = time.monotonic()
    submit.run_local(tasks, jobs=4)
    elapsed = time.monotonic() - t0
    assert elapsed < 5, f"4 x 2 s tasks with --jobs 4 took {elapsed:.1f} s: not parallel"


def test_until_cuts_off_tasks_back_to_pending(tmp_path):
    tasks = build_sleeper(tmp_path, seconds=30)
    code = submit.run_local(tasks, jobs=2, until=schedule.now() + timedelta(seconds=4))
    assert code == 0
    ts = tasks_of(tasks)
    assert [t["status"] for t in ts] == ["pending"] * 4
    cut = [t for t in ts if t.get("interrupted")]
    assert len(cut) == 2                          # the two in flight; two never started
    assert_terminated_cleanly(cut)


def assert_terminated_cleanly(cut: list[dict]) -> None:
    """Invariant 4 through the local runner: a program that got going logged
    that it was terminated.  (One signalled before its handler was even
    installed has nothing to keep, and is still back in ``pending``.)"""
    started = [t for t in cut if any(e.get("type") == "start" for e in events_of(t))]
    assert started, "no cut-off task had even started; the deadline was too tight"
    for t in started:
        assert any(e.get("type") == "terminated" for e in events_of(t)), t["id"]


def test_not_after_in_the_past_records_missed_and_runs_nothing(tmp_path):
    tasks = build_sleeper(tmp_path)
    code = submit.run_local(tasks, not_after=schedule.now() - timedelta(seconds=1),
                            schedule_id="scut-test-missed")
    assert code == 0
    out = json.loads(schedule.outcome_path(tasks, "scut-test-missed").read_text())
    assert out["outcome"] == "missed"
    assert not (tmp_path / "markers").exists()
    assert all(t["status"] == "pending" for t in tasks_of(tasks))


def test_a_locked_task_set_is_not_run(tmp_path):
    tasks = build_sleeper(tmp_path)
    with submit.task_lock(tasks) as held:
        assert held
        code = submit.run_local(tasks, schedule_id="scut-test-locked")
    assert code == submit.LOCKED
    out = json.loads(schedule.outcome_path(tasks, "scut-test-locked").read_text())
    assert out["outcome"] == "locked"
    assert not (tmp_path / "markers").exists()


# --------------------------------------------------------------------------
# agent-help
# --------------------------------------------------------------------------

def test_agent_help_documents_every_state():
    text = agent_help.text()
    missing = [s for s in schedule.STATES if f"`{s}`" not in text]
    assert not missing, f"agent_help.md does not document state(s) {missing}"


def test_install_skill_is_thin_idempotent_and_polite(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    p = agent_help.install_skill()
    assert p == tmp_path / "skills" / "scut" / "SKILL.md"
    first = p.read_text()
    assert "scut agent-help" in first and first.startswith("---\nname: scut\n")
    assert agent_help.install_skill().read_text() == first
    p.write_text("someone else's skill")
    with pytest.raises(Refusal):
        agent_help.install_skill()
