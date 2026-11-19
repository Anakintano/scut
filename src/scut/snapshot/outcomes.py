"""Reading the ``outcome.json`` of every started task, as rarely as possible.

The first read of a large campaign is one file per task, and on a busy cluster
filesystem that took more than 90 seconds for one user.  So the reader is an
iterator: each step it yields says how far reading has got, and between steps
the caller may show what has been read so far (`OutcomeReader.outcomes`).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

from scut.model import Task

from .model import Loading

#: Seconds between the steps an `OutcomeReader` yields while it reads.
PROGRESS_EVERY = 2.0


class OutcomeReader:
    """Each started task's ``outcome.json``, read in task order, and kept.

    A ``submitted`` task's is looked for on every refresh until it appears.
    A settled task's is read once per session, found or not: it only adds the
    node and the run time, but that is what the co-location count needs without
    asking ``sacct`` about every finished task.

    One reader is made per refresh, and iterated once: it yields a `Loading`
    before the first read and then roughly every `PROGRESS_EVERY` seconds, so
    that the top of a table can be drawn at once and filled in as the rest
    arrives.  The time the caller spends between two steps is measured, and
    the steps are spaced to keep it under a tenth of the total: building a
    partial snapshot goes over every task (0.3 s for 20 000 of them on a
    laptop), and the viewer then draws it on the same interpreter.
    """

    def __init__(
        self,
        tasks: list[Task],
        cache: dict[tuple[str, str | None], dict[str, Any] | None],
        monotonic: Callable[[], float],
    ) -> None:
        #: Task id -> its ``outcome.json``.  A task with none (yet) has no key:
        #: nothing in scut tells "not looked for" apart from "not there", except
        #: `unread`.
        self.outcomes: dict[str, dict[str, Any]] = {}
        #: The ids of the tasks whose file has not been looked for yet.
        self.unread: set[str] = set()
        #: (task id, Slurm job id) -> what was found, None if nothing.  A task
        #: that has no key was not looked at; one whose value is None was, and
        #: is not looked at again (the session's, shared by every reader).
        self._cache = cache
        self._monotonic = monotonic
        self._todo: list[Task] = []
        for t in tasks:
            if t["status"] == "pending":
                continue
            key = (t["id"], t.get("slurm_job_id"))
            if key not in cache:
                self._todo.append(t)
                continue
            found = cache[key]
            if found is not None:
                self.outcomes[t["id"]] = found
        self.unread = {t["id"] for t in self._todo}

    def __iter__(self) -> Iterator[Loading]:
        from scut.products import read_outcome  # lazily: `scut --help` need not import it

        total = len(self._todo)
        yield Loading(0, total)
        due, every = self._monotonic(), PROGRESS_EVERY
        for n, t in enumerate(self._todo, 1):
            found = read_outcome(t["run_dir"])
            if found is not None:
                self.outcomes[t["id"]] = found
            self.unread.discard(t["id"])
            if found is not None or t["status"] != "submitted":
                self._cache[(t["id"], t.get("slurm_job_id"))] = found
            if n < total and self._monotonic() - due >= every:
                yielded = self._monotonic()
                yield Loading(n, total)
                due = self._monotonic()
                every = max(PROGRESS_EVERY, 9 * (due - yielded))
