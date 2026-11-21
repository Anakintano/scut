"""The postprocess hook: one command, run once the campaign has finished.

A campaign ends with a script that reads every run's files and writes one
table; on a large campaign that takes hours, which is too long for a login
node and a chore to start by hand.  ``[postprocess]`` in the config names the
command, and scut runs it where the tasks ran: as one more Slurm job, or after
the last task of a local run.  This module is what both ways share: where the
hook's files go, what its command is, and what to say about it.  Starting it is
`submit.slurm` (the job) and `submit.local` (the process).

* **The hook is a job that waits for the arrays** (``--dependency=afterany``)
  and is attached by the ``scut submit`` that leaves nothing pending, so the
  queue itself starts it, and nothing of scut waits or polls.  ``afterany``,
  since a campaign whose tasks failed or timed out is still one to report on.
* **Work after the hook was attached replaces it.**  A rerun or an extension
  makes tasks pending again; the next ``scut submit`` then cancels a hook that
  has not finished (it would read an unfinished campaign) and attaches a new
  one after the new tasks.  A hook that has finished is left alone.
* **Every start is a generation**, ``postprocess/<n>/``, and the hook is given
  that directory (``${postprocess_dir}``) to write into: a rerun never
  overwrites what an earlier one made.  ``postprocess/latest`` points at the
  newest generation that succeeded, so what reads the result need not know
  which one that is.  It is repointed by the hook that succeeded, on the node,
  atomically, and never backwards.
* **It runs through the wrapper**, like a task: its own process group, SIGTERM
  forwarded with a grace period, ``stdout``, ``stderr`` and ``outcome.json`` in
  its directory.  It is not a task: it is not in ``tasks.json``'s list, so no
  count, array or ordering invariant knows of it.
* **A halted or cancelled campaign gets no hook.**  A halt means the setup
  that made the results is not the one that was declared; a cancelled campaign
  is not wanted.  The wrapper refuses to start while ``HALTED.json`` exists,
  and the job refuses when a task has no outcome (`unsettled`), which is what
  a cancelled task leaves.  Either way ``outcome.json`` says so (``skipped``
  or ``halted``) and the hook's command never runs.
* **What is recorded is in ``tasks.json``**, written by ``scut submit`` or the
  local runner under the lock (``postprocess_runs``, ``postprocess_due``);
  what happened to a generation is in its own ``outcome.json``, so a status
  never asks Slurm.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from . import clock, halt
from .config import PLACEHOLDER
from .model import PostprocessRun, PostprocessTable, ResourceLimits, TasksFile
from .products import read_outcome, reconcile

DIR = "postprocess"
LATEST = "latest"
#: The ``--task-id`` the wrapper is given for the hook, in a halt record it writes.
TASK_ID = "postprocess"


def hook_dir(tasks_path: Path) -> Path:
    """``<campaign>/postprocess/``."""
    return tasks_path.parent / DIR


def generation_dir(tasks_path: Path, generation: int) -> Path:
    return hook_dir(tasks_path) / str(generation)


def is_declared(data: TasksFile) -> bool:
    return "postprocess" in data


def is_due(data: TasksFile) -> bool:
    """Whether the hook is declared and has yet to be started for the work
    submitted so far.  A file without the flag has never started one."""
    return is_declared(data) and data.get("postprocess_due", True)


def live_arrays(data: TasksFile) -> list[str]:
    """The Slurm arrays of the tasks still ``submitted``, in order, once each.

    What a hook waits for.  Arrays of settled tasks are left out: they have
    ended, and the list stays as short as the work that is left.
    """
    arrays: dict[str, None] = {}
    for t in data["tasks"]:
        job = t.get("slurm_job_id")
        if t["status"] == "submitted" and job:
            arrays[job.partition("_")[0]] = None
    return list(arrays)


def unsettled(data: TasksFile) -> int:
    """How many tasks are still ``pending`` or ``submitted``, once every
    outcome that exists has been read; `data` is settled in memory, as ``scut
    status`` does it, and not written."""
    reconcile(data)
    return sum(1 for t in data["tasks"] if t["status"] in ("pending", "submitted"))


def values(tasks_path: Path, generation: int) -> dict[str, str]:
    """What the hook's placeholders stand for."""
    resolved = tasks_path.resolve()  # `latest` -> its number
    return {
        "tasks_json": str(resolved),
        "campaign_dir": str(resolved.parent),
        "postprocess_dir": str(generation_dir(resolved, generation)),
    }


def command(table: PostprocessTable, tasks_path: Path, generation: int) -> list[str]:
    """The hook's argv for one generation.

    Only the hook's own placeholders are filled in: the config pass has
    already turned every ``$$`` into ``$``, and reading the tokens again for
    every other ``${...}`` would undo an escape (as in `tasks._resolve`).
    """
    known = values(tasks_path, generation)

    def one(m: re.Match[str]) -> str:
        return known.get(m.group("braced") or "", m.group())

    return [PLACEHOLDER.sub(one, token) for token in table["command"]]


def wrapper_argv(data: TasksFile, tasks_path: Path, generation: int) -> list[str]:
    """The exact argv a runner starts for one generation: the wrapper, which
    refuses to start while the campaign is halted, and the hook's command."""
    assert is_declared(data)  # noqa: S101 -- narrowing: callers ask `is_due` first
    table = data["postprocess"]
    return [
        data["wrapper_python"],
        data["wrapper_path"],
        "run",
        "--redir",
        "--halt-file",
        str(halt.path(tasks_path).resolve()),
        "--task-id",
        TASK_ID,
        "--",
        *command(table, tasks_path, generation),
    ]


def resources(table: PostprocessTable, limits: ResourceLimits) -> ResourceLimits:
    """What the hook's own job asks Slurm for: its time, one CPU unless it says
    more, and the campaign's memory per CPU unless it says another."""
    return ResourceLimits(
        time_limit_minutes=table["time_limit_minutes"],
        cpus=table.get("cpus", 1),
        mem_per_cpu=table.get("mem_per_cpu", limits.mem_per_cpu),
    )


def begin(data: TasksFile, tasks_path: Path) -> int:
    """Take the next generation's number and make its directory.

    The next after every generation recorded and every directory there is, so
    a hook that was queued but never recorded cannot have its directory taken
    again.  ``exist_ok=False``: a collision is loud.
    """
    taken = [r["generation"] for r in data.get("postprocess_runs", [])]
    root = hook_dir(tasks_path)
    if root.is_dir():
        taken += [int(p.name) for p in root.iterdir() if p.name.isdigit()]
    generation = max(taken, default=0) + 1
    generation_dir(tasks_path, generation).mkdir(parents=True)
    return generation


def record(
    data: TasksFile, generation: int, *, job_id: str | None, after: list[str]
) -> PostprocessRun:
    """Note in `data` that `generation` has been started; the caller persists."""
    run: PostprocessRun = {
        "generation": generation,
        "job_id": job_id,
        "at": clock.iso(clock.now()),
        "after": after,
    }
    data.setdefault("postprocess_runs", []).append(run)
    data["postprocess_due"] = False
    return run


def in_flight(data: TasksFile, tasks_path: Path) -> PostprocessRun | None:
    """The newest generation if it has not ended and is not already cancelled."""
    runs = data.get("postprocess_runs", [])
    if not runs or runs[-1].get("cancelled"):
        return None
    run = runs[-1]
    if read_outcome(generation_dir(tasks_path, run["generation"])) is not None:
        return None
    return run


def supersede(data: TasksFile, tasks_path: Path) -> PostprocessRun | None:
    """Mark the newest generation cancelled if it is in flight, and the next one
    due; -> the generation marked.  The caller persists, and ends the job if
    there is one (`submit.slurm.cancel_stale_postprocess`)."""
    run = in_flight(data, tasks_path)
    if run is not None:
        run["cancelled"] = True
        data["postprocess_due"] = True
    return run


def repoint_latest(tasks_path: Path, generation: int) -> bool:
    """Make ``postprocess/latest`` point at `generation`, unless it points at a
    newer one.  -> whether it was changed.

    A symlink made under another name and renamed over the old one: atomic on
    NFS, so a reader sees one generation or the other and never none.  Two
    generations that finish together may both read the old target, and the
    older may then win; a hook is cancelled when a newer one is attached, so
    that takes a cancel that arrives after the hook has finished.
    """
    root = hook_dir(tasks_path)
    root.mkdir(exist_ok=True)
    latest = root / LATEST
    try:
        current = int(latest.readlink().name)
    except (OSError, ValueError):
        current = 0
    if current >= generation:
        return False
    tmp = root / f".{LATEST}.{generation}.{os.getpid()}.tmp"
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(str(generation))  # relative: survives a copy of the campaign
    tmp.replace(latest)
    return True


class Phase(StrEnum):
    """Where the hook stands, in the words of ``scut status``."""

    #: The config declares none.
    NONE = "none"
    #: Declared, and not started: the campaign has work left, or has not been submitted.
    WAITING = "waiting for the campaign to finish"
    #: Started, and no outcome yet: queued or running.
    IN_FLIGHT = "in flight"
    LANDED = "landed"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class HookStatus:
    """What `status` found: a phase, and for a started hook, which generation."""

    phase: Phase
    generation: int | None = None
    #: What went wrong, for ``failed``, or why it did not run, for ``skipped``.
    why: str | None = None

    def line(self) -> str:
        """One fragment for ``scut status``'s header."""
        if self.generation is None:
            return f"postprocess: {self.phase}"
        why = f" ({self.why})" if self.why else ""
        return f"postprocess: generation {self.generation} {self.phase}{why}"

    def to_json(self) -> dict[str, object]:
        return {"phase": str(self.phase), "generation": self.generation, "why": self.why}


def status(data: TasksFile, tasks_path: Path) -> HookStatus:
    """The hook's state, from ``tasks.json`` and the newest generation's
    ``outcome.json``; it never asks Slurm, so a hook someone cancelled by hand
    reads as in flight."""
    if not is_declared(data):
        return HookStatus(Phase.NONE)
    runs = data.get("postprocess_runs", [])
    if is_due(data) or not runs or runs[-1].get("cancelled"):
        return HookStatus(Phase.WAITING)
    generation = runs[-1]["generation"]
    outcome = read_outcome(generation_dir(tasks_path, generation))
    if outcome is None:
        return HookStatus(Phase.IN_FLIGHT, generation)
    return _ended(generation, outcome)


def _ended(generation: int, outcome: dict[str, Any]) -> HookStatus:
    """A generation's ``outcome.json``, as a status."""
    if outcome.get("skipped"):
        return HookStatus(Phase.SKIPPED, generation, str(outcome["skipped"]))
    if halt.halted_outcome(outcome):
        return HookStatus(Phase.SKIPPED, generation, "the campaign is halted")
    signal = outcome.get("signal")
    if signal is not None:
        return HookStatus(Phase.FAILED, generation, f"killed by signal {signal}")
    if outcome.get("exit_code") == 0:
        return HookStatus(Phase.LANDED, generation)
    return HookStatus(Phase.FAILED, generation, f"exit code {outcome.get('exit_code')}")
