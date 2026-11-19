"""`Poller`: reads a campaign over and over, as cheaply as it can.

The bounds on the load it puts on a cluster are in `scut.snapshot`'s docstring.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from collections import Counter
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import Any

from scut import clock
from scut.model import TasksFile
from scut.tui import MIN_INTERVAL

from . import views
from .model import (
    AcctRow,
    ArmProgress,
    Backlog,
    Colocation,
    Loading,
    Placement,
    QueueRow,
    Snapshot,
)

#: Seconds between partial snapshots while outcomes are read (`Poller.refresh`).
PROGRESS_EVERY = 2.0

SQUEUE_FORMAT = "%i|%T|%r|%N|%M"
SACCT_FIELDS = ("JobID", "State", "NodeList", "Elapsed", "ExitCode")


def parse_squeue(text: str) -> dict[str, QueueRow]:
    """Job id (``662100_17``) -> its row, from ``squeue --format`` `SQUEUE_FORMAT`."""
    out = {}
    for line in text.splitlines():
        parts = line.strip().split("|")
        if len(parts) < 5:
            continue
        job_id, state, reason, node, elapsed = parts[:5]
        # Only a waiting job's reason means anything; a running one says "None".
        out[job_id] = QueueRow(state, "" if reason == "None" else reason, node, elapsed)
    return out


def parse_sacct(text: str) -> dict[str, AcctRow]:
    """Job id -> its row, from ``sacct --parsable2`` with `SACCT_FIELDS`.

    As in `scut.nodes.parse_sacct`, step rows (``<id>.batch``) are dropped:
    they would overwrite the job's own State with the step's.
    """
    out = {}
    for line in text.splitlines():
        parts = line.split("|")
        if len(parts) < len(SACCT_FIELDS) or "." in parts[0]:
            continue
        out[parts[0]] = AcctRow(state=parts[1], node=parts[2], elapsed=parts[3], exit_code=parts[4])
    return out


Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]
#: How far reading has got, the outcomes read so far, the task ids not read yet.
PartialReport = Callable[[Loading, Mapping[str, Mapping[str, Any] | None], Collection[str]], None]


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, check=False)


def read_running(tasks_path: Path) -> dict[str, str]:
    """A local run's tasks in flight, from its ``running.json``, if that run is alive.

    A run on another machine (a shared home directory) cannot be checked, and
    is believed; one on this machine whose pid is gone was killed, and is not.
    """
    from scut.submit.local import running_path

    try:
        rec = json.loads(running_path(tasks_path).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    if rec.get("host") == socket.gethostname():
        try:
            os.kill(int(rec["pid"]), 0)
        except ProcessLookupError:
            return {}
        except (PermissionError, KeyError, ValueError):
            pass
    return dict(rec.get("running") or {})


class Poller:
    """Reads a campaign over and over, as cheaply as it can; see the package docstring.

    Not thread-safe: one thread calls `refresh`.  `slurm` says whether to ask
    Slurm at all; `runner` runs ``squeue``/``sacct``/``sacctmgr`` (tests fake it).
    """

    def __init__(
        self,
        tasks_path: Path,
        *,
        slurm: bool,
        runner: Runner = _run,
        schedules: bool = False,
        min_interval: float = MIN_INTERVAL,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.tasks_path = tasks_path
        self.slurm = slurm
        self.runner = runner
        self.schedules = schedules
        self.min_interval = min_interval
        self.monotonic = monotonic
        self._data: TasksFile | None = None
        self._stamp: tuple[int, int] | None = None
        #: (task id, job id) -> its outcome; only found ones are kept.
        self._outcomes: dict[tuple[str, str | None], dict[str, Any] | None] = {}
        self._acct: dict[str, AcctRow] = {}
        self._queue: dict[str, QueueRow] | None = None
        self._queue_at: float | None = None
        self._slurm_state = "off"
        self._quota: int | None = None
        self._quota_read = False
        #: How many times each Slurm command ran; tests and the footer read it.
        self.calls: Counter[str] = Counter()

    def data(self) -> TasksFile:
        """``tasks.json``, re-read only when it changed (writes are atomic replaces)."""
        st = self.tasks_path.stat()
        stamp = (st.st_mtime_ns, st.st_size)
        data = self._data
        if data is None or stamp != self._stamp:
            data = self._data = json.loads(self.tasks_path.read_text())
            self._stamp = stamp
        return data

    def _outcomes_for(
        self, data: TasksFile, partial: PartialReport | None = None
    ) -> dict[str, dict[str, Any] | None]:
        """Each started task's ``outcome.json``, read as rarely as possible.

        A ``submitted`` task's is looked for on every refresh until it appears.
        A settled task's is read once per session, found or not: it only adds
        the node and the run time, but that is what the co-location count needs
        without asking ``sacct`` about every finished task.

        The files are read in task order, so the top of a table fills first.
        `partial`, if given, is called before the first read and then every
        `PROGRESS_EVERY` seconds or so, with how far reading has got, what was
        read so far, and the ids not looked for yet.
        """
        from scut.products import read_outcome

        out: dict[str, dict[str, Any] | None] = {}
        todo = []
        for t in data["tasks"]:
            if t["status"] == "pending":
                continue
            key = (t["id"], t.get("slurm_job_id"))
            if key in self._outcomes:
                out[t["id"]] = self._outcomes[key]
            else:
                todo.append(t)
        unread = {t["id"] for t in todo}
        if partial is not None:
            partial(Loading(0, len(todo)), out, unread)
        due, every = self.monotonic(), PROGRESS_EVERY
        for n, t in enumerate(todo, 1):
            found = read_outcome(t["run_dir"])
            out[t["id"]] = found
            unread.discard(t["id"])
            if found is not None or t["status"] != "submitted":
                self._outcomes[(t["id"], t.get("slurm_job_id"))] = found
            if partial is not None and n < len(todo) and self.monotonic() - due >= every:
                start = self.monotonic()
                partial(Loading(n, len(todo)), out, unread)
                due = self.monotonic()
                # Spend at most a tenth of the time on partial snapshots: each
                # goes over every task, 0.3 s for 20 000 of them on a laptop,
                # and the viewer then draws it on the same interpreter.
                every = max(PROGRESS_EVERY, 9 * (due - start))
        return out

    def _squeue(self) -> dict[str, QueueRow] | None:
        now = self.monotonic()
        if self._queue_at is not None and now - self._queue_at < self.min_interval:
            return self._queue  # too soon: the last answer stands
        self._queue_at = now
        argv = ["squeue", "--me", "-r", "--noheader", f"--format={SQUEUE_FORMAT}"]
        self.calls["squeue"] += 1
        try:
            r = self.runner(argv)
        except FileNotFoundError:
            self._slurm_state, self._queue = "unavailable: no squeue on PATH", None
            return None
        if r.returncode != 0:
            self._slurm_state = f"unavailable: squeue failed: {r.stderr.strip()[:200]}"
            self._queue = None
            return None
        self._slurm_state, self._queue = "ok", parse_squeue(r.stdout)
        return self._queue

    def _sacct(self, job_ids: list[str]) -> None:
        """Ask about `job_ids` (none cached yet) in one call; keep the terminal rows."""
        if not job_ids:
            return
        argv = [
            "sacct",
            "-j",
            ",".join(sorted(job_ids)),
            f"--format={','.join(SACCT_FIELDS)}",
            "--parsable2",
            "--noheader",
        ]
        self.calls["sacct"] += 1
        try:
            r = self.runner(argv)
        except FileNotFoundError:
            return
        if r.returncode != 0:
            return
        for jid, row in parse_sacct(r.stdout).items():
            if row.state not in ("PENDING", "RUNNING", "REQUEUED", "SUSPENDED"):
                self._acct[jid] = row

    def _read_quota(self) -> int | None:
        """``MaxSubmitPU``, once per session: it changes when the admins say so."""
        if not self._quota_read:
            self._quota_read = True
            self.calls["sacctmgr"] += 1
            try:
                r = self.runner(
                    ["sacctmgr", "show", "qos", "format=MaxSubmitPU", "--parsable2", "--noheader"]
                )
            except FileNotFoundError:
                return None
            for token in r.stdout.split():
                if token.isdigit():
                    self._quota = int(token)
                    break
        return self._quota

    def refresh(self, progress: Callable[[Snapshot], None] | None = None) -> Snapshot:
        """The campaign now.  With `progress`, partial snapshots (`Snapshot.loading`
        set) go to it while the outcomes are read; see `_outcomes_for`.

        ``squeue`` is asked before the outcomes are read, not after: a task that
        ends in between is then running in one and done in the other, and the
        outcome wins, where the other order made it ``missing`` for a refresh.
        """
        data = self.data()
        queue = quota = None
        if self.slurm:
            queue = self._squeue()
            if queue is not None:
                quota = self._read_quota()
        local_running = read_running(self.tasks_path)
        schedules: list[dict[str, Any]] = []
        if self.schedules:
            schedules = _schedules(self.tasks_path)

        now = clock.now()

        def snapshot(
            outcomes: Mapping[str, Mapping[str, Any] | None],
            unread: Collection[str] = (),
            loading: Loading | None = None,
        ) -> Snapshot:
            task_views = [
                views.task_view(
                    i,
                    t,
                    outcome=outcomes.get(t["id"]),
                    queue=queue,
                    acct=self._acct,
                    local_running=local_running,
                    now=now,
                    read=t["id"] not in unread,
                )
                for i, t in enumerate(data["tasks"])
            ]
            effective = Counter(v.state for v in task_views)
            missing = Counter(v.detail.split(" ")[0] for v in task_views if v.state == "missing")
            per_arm: dict[str, Counter[str]] = {}
            for v in task_views:
                per_arm.setdefault(v.arm, Counter())[v.state] += 1
            arms = [ArmProgress(arm, sum(c.values()), dict(c)) for arm, c in per_arm.items()]
            produced = None
            if any(t.get("products") for t in data["tasks"]):
                produced = sum(
                    1
                    for t in data["tasks"]
                    if t.get("produced") is True
                    or (
                        t["status"] == "submitted" and (outcomes.get(t["id"]) or {}).get("produced")
                    )
                )
            backlog = None
            if queue is not None:
                not_submitted = effective["pending"] + effective["interrupted"]
                backlog = Backlog(not_submitted=not_submitted, quota=quota, in_use=len(queue))
            return Snapshot(
                tasks_path=str(self.tasks_path),
                taken_at=clock.iso(now),
                tasks=task_views,
                # ``tasks.json``'s own statuses, as ``status`` has always counted them.
                recorded=dict(Counter(t["status"] for t in data["tasks"])),
                effective=dict(effective),
                missing=dict(missing),
                arms=arms,
                inputs=len({v.input for v in task_views}),
                colocation=Colocation.of(Placement(v.input, v.arm, v.node) for v in task_views),
                backlog=backlog,
                slurm=self._slurm_state if self.slurm else "off",
                produced=produced,
                started=any(v.state != "pending" for v in task_views),
                schedules=schedules,
                loading=loading,
            )

        partial: PartialReport | None = None
        if progress is not None:
            report = progress

            def partial(
                loading: Loading,
                outcomes: Mapping[str, Mapping[str, Any] | None],
                unread: Collection[str],
            ) -> None:
                report(snapshot(outcomes, unread, loading))

        outcomes = self._outcomes_for(data, partial)
        if queue is not None:
            # Missing now, and not asked about before.
            newly = [
                str(t["slurm_job_id"])
                for t in data["tasks"]
                if t["status"] == "submitted"
                and t.get("slurm_job_id")
                and outcomes.get(t["id"]) is None
                and str(t["slurm_job_id"]) not in queue
                and str(t["slurm_job_id"]) not in self._acct
            ]
            self._sacct(newly)
        return snapshot(outcomes)


def _schedules(tasks_path: Path) -> list[dict[str, Any]]:
    """This campaign's local schedules; none where there is no systemd to ask."""
    from scut import systemd

    try:
        return systemd.list_schedules(tasks_path)
    except (OSError, subprocess.SubprocessError):
        return []
