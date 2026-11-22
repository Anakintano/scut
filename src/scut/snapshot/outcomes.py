"""Reading the ``outcome.json`` of every started task, as rarely as possible.

The first read of a large campaign is one file per task, and on a busy cluster
filesystem that took more than 90 seconds for one user.  So the reader is an
iterator: each step it yields says how far reading has got, and between steps
the caller may show what has been read so far (`OutcomeReader.outcomes`).

The files are read `READERS` at a time.  Each read is a round trip to the
filesystem's metadata server, spent waiting rather than working: on
DelftBlue's ``/scratch``, one at a time read 6 files a second, and 8 at a
time read 46.  The load on the server is the same number of requests, sent
sooner.  `READERS` stays small all the same: many more in flight from one
login node is the kind of I/O pattern HPC staff ask about.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Generator, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from itertools import islice
from typing import Any, TypeAlias

from scut.model import Task

from .model import Loading

#: Seconds between the steps an `OutcomeReader` yields while it reads.
PROGRESS_EVERY = 2.0

#: What reading one task's ``outcome.json`` finds: its contents, or None if there is none.
Found: TypeAlias = dict[str, Any] | None

#: How many ``outcome.json`` files are read at once (see the module docstring).
READERS = 8


@dataclass(frozen=True, slots=True)
class Hit:
    """The cache has looked at this task before.  `value` is what it found, or None
    if the task had no ``outcome.json`` then."""

    value: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class Miss:
    """The cache has not looked at this task (or must look again)."""


class OutcomeCache:
    """What has been read of each task's ``outcome.json``, for the session.

    A task is known by its id *and* its Slurm job id, so a resubmitted task is
    read afresh.  What is kept depends on the task: a ``submitted`` task with no
    file yet may still get one, so that is not remembered; a task that is
    settled and has none never will, so that is (and is not asked about again).
    """

    def __init__(self) -> None:
        self._found: dict[tuple[str, str | None], dict[str, Any] | None] = {}

    def lookup(self, task: Task) -> Hit | Miss:
        key = (task["id"], task.get("slurm_job_id"))
        if key not in self._found:
            return Miss()
        return Hit(self._found[key])

    def remember(self, task: Task, found: dict[str, Any] | None) -> None:
        if found is not None or task["status"] != "submitted":
            self._found[(task["id"], task.get("slurm_job_id"))] = found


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

    The reads run on up to `readers` threads, ahead of the steps, but their
    results are taken in task order and only on the iterating thread: the
    outcomes, the cache and every `Loading` are as they were when one thread
    read everything, a prefix of the tasks at a time.  With ``readers=1``
    nothing is read ahead: each file is read when its turn comes, on the
    iterating thread (tests with a fake clock rely on that).  A reader dropped
    half way (an error while drawing, Ctrl-C under ``--watch``) waits only for
    the few reads already handed out.
    """

    def __init__(
        self,
        tasks: list[Task],
        cache: OutcomeCache,
        monotonic: Callable[[], float],
        readers: int = READERS,
    ) -> None:
        #: Task id -> its ``outcome.json``.  A task with none (yet) has no key:
        #: nothing in scut tells "not looked for" apart from "not there", except
        #: `unread`.
        self.outcomes: dict[str, dict[str, Any]] = {}
        #: The ids of the tasks whose file has not been looked for yet.
        self.unread: set[str] = set()
        self._cache = cache
        self._monotonic = monotonic
        self._readers = readers
        self._todo: list[Task] = []
        for t in tasks:
            if t["status"] == "pending":
                continue
            match cache.lookup(t):
                case Miss():
                    self._todo.append(t)
                case Hit(value=None):
                    pass  # looked, and nothing was there
                case Hit(value=found):
                    assert found is not None  # noqa: S101 -- narrowing: `Hit(value=None)` is above
                    self.outcomes[t["id"]] = found
        self.unread = {t["id"] for t in self._todo}

    def __iter__(self) -> Generator[Loading]:
        total = len(self._todo)
        yield Loading(0, total)
        if self._readers == 1:
            yield from self._take(map(_read, self._todo))
            return
        with ThreadPoolExecutor(self._readers, thread_name_prefix="scut-outcome") as pool:
            yield from self._take(self._read_ahead(pool))

    def _read_ahead(self, pool: ThreadPoolExecutor) -> Iterator[Found]:
        """Each task's ``outcome.json`` in task order, read on `pool` a few ahead.

        Never more than two reads per thread are handed to the pool, rather
        than all of them at once (``pool.map``): at exit, Python lets a pool's
        threads finish everything queued, so quitting the viewer half way
        through 6000 reads would wait for the rest, minutes on ``/scratch``.
        """
        window: deque[Future[Found]] = deque()
        todo = iter(self._todo)
        for t in islice(todo, 2 * self._readers):
            window.append(pool.submit(_read, t))
        while window:
            found = window.popleft().result()
            following = next(todo, None)
            if following is not None:
                window.append(pool.submit(_read, following))
            yield found

    def _take(self, found_in_order: Iterable[Found]) -> Iterator[Loading]:
        """Keep each result, in task order; yield a `Loading` when one is due."""
        total = len(self._todo)
        due, every = self._monotonic(), PROGRESS_EVERY
        for n, (t, found) in enumerate(zip(self._todo, found_in_order, strict=True), 1):
            if found is not None:
                self.outcomes[t["id"]] = found
            self.unread.discard(t["id"])
            self._cache.remember(t, found)
            if n < total and self._monotonic() - due >= every:
                yielded = self._monotonic()
                yield Loading(n, total)
                due = self._monotonic()
                every = max(PROGRESS_EVERY, 9 * (due - yielded))


def _read(task: Task) -> Found:
    """One task's ``outcome.json``; run on a reader thread, so it only reads."""
    from scut.products import read_outcome  # lazily: `scut --help` need not import it

    return read_outcome(task["run_dir"])
