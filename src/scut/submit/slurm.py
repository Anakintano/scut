"""Submitting a task set to Slurm: quota-aware, chunked, and block-aligned.

Behaviours worth knowing about, because they are what stop a submission from
quietly corrupting a comparison:

* **Batches are rounded down to whole per-input blocks.**  ``tasks.py`` emits an
  input's variants adjacently so both arms of a comparison share a job array and
  a node pool; chunking at an arbitrary boundary would split some inputs back
  across two arrays and reintroduce exactly the confound that ordering removes.
* **State is persisted after every batch**, not at the end.  A crash during
  batch 3 of 5 must not lose the record of batches 1-2 -- those jobs are already
  queued, and a lost record means resubmitting them on top.
* **Nor is a batch lost between sbatch and that record.**  Once sbatch has
  accepted an array, its tasks are queued whatever happens to scut, so until
  ``tasks.json`` says so: Ctrl-C, a dropped ssh session (SIGHUP) and SIGTERM
  are held (`signals_deferred`) and act once the record is written; and a
  write that fails (home over quota, a filesystem error) leaves the job ids in
  ``<campaign>/unrecorded/<array>.json``, which the next ``scut submit``
  records before it submits anything (`UnrecordedBatch`).  Without this, the
  next submit would queue the same tasks again, and two runs of one task would
  share a run directory.  SIGKILL, the OOM killer or a crashed login node
  still lose the record; they are rare, and the remedy would be looking the
  array up in Slurm by its name before submitting again.
* **One run per task set at a time:** the submission holds ``tasks.json.lock``
  around its batches; a second finds it locked and does nothing.
* **Nothing is submitted against changed dependencies.**  Every declared one is
  fingerprinted again, under the lock, and compared with the build's record
  (see `scut.dependencies`): a campaign submitted in rounds over days must not
  run its later rounds against another build.
* **Nor does anything run against them later.**  Each run checks the ``file``
  dependencies and the wrapper again, before and after it runs, and
  `run_one` checks the scut that the node imported against the one that
  submitted; a change halts the campaign (`scut.halt`).  A halted run raises
  in `run_one`, so Slurm records it ``FAILED``; ``reconcile`` puts its task
  back to ``pending``, and a halted campaign is resumed here, once what
  halted it is restored, or refused.
* **A finished campaign is noticed here**: once ``reconcile`` has settled the
  last ``submitted`` task, ``campaign.finished`` is emitted (`scut.alerts`).
* **Each array is named after its campaign and its range of tasks**, and mails
  on failure (or always) when the user's alerts.toml asks for it: Slurm's job
  mail is the push that needs no network on the nodes.
* **The last task of an array, and of the campaign, says so from the node**
  (`run_one`, `scut.tally`): ``array.finished`` and ``campaign.finished``
  alerts, which the user's ``[mail]`` channel sends at once.
* **A failed run fails in Slurm too**: `run_one` raises when the wrapper exits
  nonzero, so ``sacct`` says ``FAILED`` and Slurm's FAIL mail fires.
* **The quota is read, not assumed.**  Submitting past ``MaxSubmitPU`` fails the
  whole ``sbatch``, so ``scut submit`` is designed to be run repeatedly: each
  run drains as much of the backlog as the quota allows.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from loguru import logger

from scut import alerts, clock, halt
from scut.config import Refusal, ScutError
from scut.model import ResourceLimits, SlurmSpec, Task, TaskRef, TasksFile, WrapperInvocation
from scut.products import read_outcome, reconcile
from scut.tasks import task_argv
from scut.wrap import HALT_EXIT

from .common import (
    LOCKED,
    check_wrapper_python,
    pending_tasks,
    persist,
    start_one,
    task_lock,
    write_json,
)

#: What stops ``scut submit`` from outside: Ctrl-C, a dropped ssh session, a
#: kill.  Held from sbatch until the batch is recorded (`signals_deferred`).
DEFERRED_SIGNALS = (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)


@contextmanager
def signals_deferred() -> Iterator[None]:
    """Hold `DEFERRED_SIGNALS` for the block; one that arrives meanwhile acts
    as soon as it ends, as it would have (Ctrl-C raises, SIGHUP kills).

    Blocked, not ignored: the signal stays pending in the kernel, so nothing
    the user asked for is dropped, only delayed until the batch is on record.
    sbatch, started inside, inherits the mask: a Ctrl-C does not cut it off
    half-way either.
    """
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, DEFERRED_SIGNALS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


@dataclass(frozen=True, slots=True)
class UnrecordedBatch:
    """``<campaign>/unrecorded/<array>.json``: an array sbatch accepted when
    ``tasks.json`` could not be written.  The next ``scut submit`` records its
    job ids and deletes it (`settle_unrecorded`)."""

    #: The array's job id, and the file's name.
    array: str
    #: Its name, as ``squeue`` shows it (`array_name`).
    name: str
    #: When it was submitted, ``clock.iso``.
    at: str
    #: Task id -> its job id, in submission order.
    jobs: dict[str, str]

    def to_json(self) -> dict[str, Any]:
        return {"array": self.array, "name": self.name, "at": self.at, "jobs": self.jobs}

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> UnrecordedBatch:
        return cls(
            array=str(record["array"]),
            name=str(record.get("name", "")),
            at=str(record.get("at", "")),
            jobs={str(k): str(v) for k, v in record["jobs"].items()},
        )


def unrecorded_dir(tasks_path: Path) -> Path:
    return tasks_path.parent / "unrecorded"


def settle_unrecorded(data: TasksFile, tasks_path: Path) -> None:
    """Record the job ids of arrays a failed write left out of ``tasks.json``,
    then delete their files.  Under the lock, before anything is submitted."""
    found = sorted(unrecorded_dir(tasks_path).glob("*.json"))
    if not found:
        return
    by_id = {t["id"]: t for t in data["tasks"]}
    for path in found:
        batch = UnrecordedBatch.from_json(json.loads(path.read_text()))
        for task_id, job_id in batch.jobs.items():
            task = by_id.get(task_id)
            if task is not None and task["status"] == "pending":
                task["status"], task["slurm_job_id"] = "submitted", job_id
        logger.warning(
            f"recorded array {batch.name} (job {batch.array}, submitted {batch.at}), "
            f"which an earlier `scut submit` could not write to {tasks_path}"
        )
    persist(data, tasks_path)
    for path in found:
        path.unlink()


def record_batch(data: TasksFile, tasks_path: Path, batch: UnrecordedBatch) -> None:
    """Persist after sbatch accepted `batch`; if ``tasks.json`` cannot be
    written, keep the job ids where the next submit finds them, and stop."""
    try:
        persist(data, tasks_path)
        return
    except OSError as e:
        failure = e
    kept = unrecorded_dir(tasks_path) / f"{batch.array}.json"
    try:
        write_json(kept, batch.to_json())
    except OSError as e:
        ids = ", ".join(f"{t}={j}" for t, j in batch.jobs.items())
        raise ScutError(
            f"sbatch accepted array {batch.name} (job {batch.array}), but neither "
            f"{tasks_path} ({failure}) nor {kept} ({e}) could be written. Its tasks are "
            f"queued while tasks.json says pending, so do not run `scut submit` on this "
            f"campaign until that is resolved: free space, then cancel the array "
            f"(`scancel {batch.array}`) and submit again. Job ids: {ids}"
        ) from e
    raise ScutError(
        f"sbatch accepted array {batch.name} (job {batch.array}), but {tasks_path} "
        f"could not be written ({failure}); its job ids are kept in {kept}, and the "
        f"next `scut submit` records them before submitting anything"
    ) from failure


CHUNK = 1000  # per-sbatch-array cap (MaxArraySize), not a per-run cap
FALLBACK_QUOTA = 500


def get_submit_quota() -> int | None:
    """``sacctmgr show qos format=MaxSubmitPU``, first non-blank value.

    Fragile by construction (it breaks if a second QOS ever sets this field),
    but this is the actual mechanism, and it matches what is observed working.
    """
    try:
        r = subprocess.run(
            ["sacctmgr", "show", "qos", "format=MaxSubmitPU", "--parsable2", "--noheader"],
            capture_output=True,
            text=True,
            check=False,
        )
        for token in r.stdout.split():
            try:
                return int(token)
            except ValueError:
                continue
    except FileNotFoundError:
        raise ScutError("sacctmgr not found; please check your Slurm configuration") from None
    return None


def _array_task_count(job_id: str) -> int:
    """How many submitted jobs one squeue row stands for, as MaxSubmitPU counts them.

    A pending array remainder is a single row (``662100_[352-467%256]``) but
    every task in it counts against the quota; everything else is one job.
    """
    if "[" not in job_id:
        return 1
    spec = job_id[job_id.index("[") + 1 : job_id.rindex("]")].split("%", maxsplit=1)[0]
    count = 0
    for part in spec.split(","):
        lo, _, rest = part.partition("-")
        hi, _, step = rest.partition(":")
        count += len(range(int(lo), int(hi or lo) + 1, int(step or 1)))
    return count


def current_submitted_count() -> int:
    """Jobs of ours that count against ``MaxSubmitPU``: one ``squeue --me`` row each,
    except pending array remainders, which count as their whole task range."""
    try:
        out = subprocess.run(
            ["squeue", "--me", "--noheader", "--format=%i"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except FileNotFoundError:
        raise ScutError("squeue not found; please check your Slurm configuration") from None
    except subprocess.CalledProcessError as e:
        raise ScutError(f"squeue failed: {e.stderr.strip()}") from e
    return sum(_array_task_count(j) for j in out.split())


def slurm_spec(data: TasksFile, tasks_path: Path) -> tuple[SlurmSpec, ResourceLimits]:
    """``[slurm]`` and ``[resource_limits]`` as recorded in `data`, checked.

    Checked here, not at build: a campaign that only ever runs locally needs
    neither table filled in.  Keys are checked for presence only; the values
    go to submitit as they were written, as they always have.
    """
    where = data.get("source_config", str(tasks_path))
    slurm, limits = data["slurm"], data["resource_limits"]
    missing = [f"[slurm].{f.name}" for f in fields(SlurmSpec) if f.name not in slurm] + [
        f"[resource_limits].{f.name}" for f in fields(ResourceLimits) if f.name not in limits
    ]
    if missing:
        raise Refusal(
            f"{tasks_path} cannot be submitted to Slurm: {where} has no {', '.join(missing)}",
            f"add {'them' if len(missing) > 1 else 'it'} to {where} and run `scut build` again",
        )
    return (
        SlurmSpec(
            experiment_name=slurm["experiment_name"],
            partition=slurm["partition"],
            account=slurm["account"],
        ),
        ResourceLimits(
            time_limit_minutes=limits["time_limit_minutes"],
            cpus=limits["cpus"],
            mem_per_cpu=limits["mem_per_cpu"],
        ),
    )


class RunFailedError(Exception):
    """A run's wrapper exited nonzero.

    Raised by `run_one` so that Slurm records the task as ``FAILED``: submitit
    fails a task only on an exception and treats any return as success, so
    without it ``sacct`` showed failed runs as ``COMPLETED`` and
    ``--mail-type=FAIL`` never fired.  Its only argument is the exit code, so
    it pickles back to the submitting side as it was raised.
    """

    def __init__(self, exit_code: int) -> None:
        super().__init__(exit_code)
        self.exit_code = exit_code

    def __str__(self) -> str:
        return f"the run's wrapper exited {self.exit_code}; see its run dir's stderr"


class CampaignHaltedError(Exception):
    """Raised by `run_one` for a halted run, so that Slurm records the task
    ``FAILED`` rather than ``COMPLETED``; the next ``scut submit`` puts it back
    to ``pending`` from its ``outcome.json``."""


def run_one(
    argv: list[str], run_dir: str, ref: TaskRef | None = None, scut_sha256: str | None = None
) -> int:
    """Executed on the compute node.  Must stay picklable and dependency-light.

    With `ref` and `scut_sha256`, the scut the node imported must first be the
    one that submitted (`halt.scut_fingerprint`); otherwise the campaign halts
    and the wrapper is not started.  Both are plain values, not dataclasses: a
    class would have to exist under the same name in whatever scut the node
    imports, days later, for the job to unpickle at all.  Both have defaults
    because jobs queued by an older scut are unpickled and called by this one;
    those are not checked, and do not report their end.

    A halted run raises `CampaignHaltedError` and takes no tally tickets: its
    task goes back to ``pending`` and runs again.  Any other run reports its
    end (`report_end`), so the last task of an array, or of the campaign, can
    say so, and then raises `RunFailedError` on a nonzero exit.  The wrapper
    has finished and written its ``outcome.json`` by then, which stays the
    record of what happened.
    """
    tasks = Path(ref["tasks_path"]) if ref is not None else None
    task_id = ref["task_id"] if ref is not None else None
    if tasks is not None and scut_sha256 is not None:
        found = halt.scut_fingerprint()
        if found != scut_sha256:
            halt.halt_for_scut(tasks, scut_sha256, found, task_id=task_id, run_dir=run_dir)
            _alert_halt(tasks, run_dir)
            raise CampaignHaltedError(f"scut changed since this task was submitted: {tasks}")
    code = start_one(argv, run_dir).wait()
    if tasks is not None and code == HALT_EXIT and halt.halted_outcome(read_outcome(run_dir)):
        _alert_halt(tasks, run_dir)
        raise CampaignHaltedError(f"the campaign is halted: {halt.path(tasks)}")
    if ref is not None:
        report_end(ref, run_dir, code)
    if code != 0:
        raise RunFailedError(code)
    return code


def _alert_halt(tasks_path: Path, run_dir: str) -> None:
    """``campaign.halted``, from the run that halted the campaign.  The rest of a
    draining array leave it be: it exists, and the store is on a shared disk."""
    record = halt.read(tasks_path)
    if record is not None and record.run_dir == Path(run_dir):
        alerts.campaign_halted(tasks_path, record)


def report_end(ref: TaskRef, run_dir: str, code: int) -> None:
    """Take this run's tickets (`scut.tally`); the last of an array or campaign alerts.

    Under ``<version_dir>/finished/``: ``arrays/<array job id>/`` has one
    ticket per task of this array, ``tasks/<position>`` marks a task that has
    finished at least once, and ``campaign/`` has one ticket per task's first
    finish, so a task that runs again is not counted twice.  Never raises:
    alerting must not fail a run that has already happened.
    """
    import socket

    from scut import tally

    tasks_path = Path(ref["tasks_path"])
    finished = tasks_path.parent / "finished"
    run = tally.FinishedRun(
        position=ref["position"], exit_code=code, host=socket.gethostname(), run_dir=run_dir
    )
    try:
        array_id = os.environ.get("SLURM_ARRAY_JOB_ID")
        size = int(os.environ.get("SLURM_ARRAY_TASK_COUNT") or 0)
        if array_id and size:
            arrays = finished / "arrays" / array_id
            if tally.take_ticket(arrays, run) == size:
                runs = tally.read_tickets(arrays, size)
                alerts.array_finished(tasks_path, array_id, runs, ref["total"])
        first_finish = tally.claim(finished / "tasks" / str(ref["position"]))
        if first_finish and tally.take_ticket(finished / "campaign", run) == ref["total"]:
            _campaign_finished_here(tasks_path)
    except Exception as e:  # the run's result is safe; only the report of it is lost
        logger.warning(f"could not report the end of {run_dir}: {e!r}")


def _campaign_finished_here(tasks_path: Path) -> None:
    """The last task's view of the campaign: settled in memory from the runs'
    ``outcome.json``, as ``scut submit`` would, but never written back (only
    ``submit`` holds the lock).  Emits the same alert ``submit`` would, so the
    two converge on one."""
    data: TasksFile = json.loads(tasks_path.read_text())
    reconcile(data)
    alerts.campaign_finished(data, tasks_path)


def array_name(experiment_name: str, tasks_path: Path, first: int, last: int, total: int) -> str:
    """``<experiment>-v<version>:<first>-<last>/<total>``, 1-based task positions.

    Slurm's mail for an array carries its name as given at submission (a
    rename while it runs does not reach the mail; #10, E2), so the name is what
    says which campaign, and which part of it, a mail is about.  It avoids
    characters that sbatch would need quoted (``#``, spaces).
    """
    return f"{experiment_name}-v{tasks_path.parent.name}:{first}-{last}/{total}"


def mail_parameters(tasks_path: Path) -> dict[str, str]:
    """sbatch's mail options from ``[slurm] mail`` in the user's alerts.toml;
    none for a muted campaign (`alerts.mute`).

    Decided per submission: Slurm keeps the mail type an array was submitted
    with, so muting or unmuting later changes the arrays submitted after it.
    """
    if alerts.is_muted(tasks_path):
        return {}
    from scut import notify

    cfg = notify.load()
    if cfg is None or cfg.slurm_mail is None:
        return {}
    return {"mail-type": notify.SLURM_MAIL_TYPES[cfg.slurm_mail]}


def submit(tasks_path: Path, *, limit: int | None = None) -> int:
    with task_lock(tasks_path) as held:
        if not held:
            logger.error(f"{tasks_path} is locked by a running local scut run; not submitting")
            return LOCKED
        return _submit(tasks_path, limit=limit)


def _submit_batch(
    executor: Any,
    data: TasksFile,
    tasks_path: Path,
    chunk: list[Task],
    *,
    name: str,
    run_one_args: Callable[[Task], tuple[Any, ...]],
) -> None:
    """One ``sbatch --array`` of `chunk`, then its record in ``tasks.json``.

    From sbatch until the record is written, nothing may stop scut: the array
    is queued either way, and a lost record means submitting its tasks again
    (see the module docstring)."""
    with signals_deferred():
        with executor.batch():
            jobs = [executor.submit(run_one, *run_one_args(t)) for t in chunk]
        job_ids = {t["id"]: str(job.job_id) for t, job in zip(chunk, jobs, strict=True)}
        for t in chunk:
            t["status"], t["slurm_job_id"] = "submitted", job_ids[t["id"]]
            logger.debug(f"{t['id']} -> job {job_ids[t['id']]}")
        batch = UnrecordedBatch(
            array=job_ids[chunk[0]["id"]].partition("_")[0],
            name=name,
            at=clock.iso(clock.now()),
            jobs=job_ids,
        )
        record_batch(data, tasks_path, batch)


def _submit(tasks_path: Path, *, limit: int | None = None) -> int:
    data: TasksFile = json.loads(tasks_path.read_text())
    tasks = data["tasks"]
    wrapper: WrapperInvocation = {
        "wrapper_python": data["wrapper_python"],
        "wrapper_path": data["wrapper_path"],
    }

    # First, arrays an interrupted submit queued but could not record.
    settle_unrecorded(data, tasks_path)
    # Tasks whose wrapper has finished leave `submitted` here, from their
    # outcome.json.  (One whose wrapper was SIGKILLed has none, and stays.)
    if reconcile(data):
        persist(data, tasks_path)
    alerts.campaign_finished(data, tasks_path)

    remaining = pending_tasks(data, limit)
    if not remaining:
        logger.info("nothing submitted this run (no pending tasks)")
        return 0
    check_wrapper_python(data, remaining)
    halt.check(data, tasks_path)
    slurm_cfg, limits = slurm_spec(data, tasks_path)

    quota = get_submit_quota()
    if quota is None:
        logger.warning(f"MaxSubmitJobsPU not found — using fallback of {FALLBACK_QUOTA}")
        quota = FALLBACK_QUOTA
    queued = current_submitted_count()
    budget = max(0, quota - queued)

    # Older tasks.json files predate the field and get 1 (no alignment).
    group = max(1, int(data.get("variants_per_instance", 1)))
    logger.debug(
        f"pending={len(remaining)} queued/running={queued} "
        f"budget={budget} chunk-cap={CHUNK} block={group}"
    )

    if budget == 0:
        logger.info("nothing submitted this run (no quota headroom)")
    else:
        import submitit

        executor = submitit.AutoExecutor(folder=str(tasks_path.parent / "slurmlogs"))
        executor.update_parameters(
            slurm_partition=slurm_cfg.partition,
            slurm_account=slurm_cfg.account,
            timeout_min=limits.time_limit_minutes,
            cpus_per_task=limits.cpus,
            slurm_additional_parameters={
                "mem-per-cpu": str(limits.mem_per_cpu),
                "ntasks": 1,
                **mail_parameters(tasks_path),
            },
        )
        position = {t["id"]: i for i, t in enumerate(tasks, 1)}

        checks = halt.node_checks(data, tasks_path)
        scut_sha256 = halt.scut_fingerprint()
        campaign = str(tasks_path.resolve())
        submitted = 0
        while remaining and budget > 0:
            batch_size = min(CHUNK, budget, len(remaining))
            if batch_size < len(remaining):
                # Only a partial batch can split a block; the final batch takes
                # the rest.  If headroom is too small for even one whole block,
                # submit unaligned rather than stalling on a budget that will
                # never fit.
                batch_size = (batch_size // group) * group or min(budget, len(remaining))
            chunk, remaining = remaining[:batch_size], remaining[batch_size:]

            name = array_name(
                slurm_cfg.experiment_name,
                tasks_path,
                position[chunk[0]["id"]],
                position[chunk[-1]["id"]],
                len(tasks),
            )
            executor.update_parameters(name=name)
            _submit_batch(
                executor,
                data,
                tasks_path,
                chunk,
                name=name,
                run_one_args=lambda t: (
                    task_argv(t, wrapper, checks),
                    t["run_dir"],
                    TaskRef(
                        tasks_path=campaign,
                        task_id=t["id"],
                        position=position[t["id"]],
                        total=len(tasks),
                    ),
                    scut_sha256,
                ),
            )
            budget -= batch_size
            submitted += batch_size
            logger.info(
                f"submitted batch of {batch_size} (budget remaining: {budget}, "
                f"pending remaining: {len(remaining)})"
            )

    n_pending = sum(1 for t in tasks if t["status"] == "pending")
    n_submitted = sum(1 for t in tasks if t["status"] == "submitted")
    logger.success(f"still-pending={n_pending}  total-submitted-so-far={n_submitted}")
    return 0
