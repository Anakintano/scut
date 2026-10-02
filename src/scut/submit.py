"""Submitting a task set: quota-aware, chunked, and block-aligned.

Three behaviours worth knowing about, because they are what stop a submission
from quietly corrupting a comparison:

* **Batches are rounded down to whole per-input blocks.**  ``tasks.py`` emits an
  input's variants adjacently so both arms of a comparison share a job array and
  a node pool; chunking at an arbitrary boundary would split some inputs back
  across two arrays and reintroduce exactly the confound that ordering removes.
* **State is persisted after every batch**, not at the end.  A crash during
  batch 3 of 5 must not lose the record of batches 1-2 -- those jobs are already
  queued, and a lost record means resubmitting them on top.
* **One run per task set at a time.**  A local run holds ``tasks.json.lock``
  throughout, a Slurm submission around its batches; a second finds it locked
  and does nothing.
* **The quota is read, not assumed.**  Submitting past ``MaxSubmitPU`` fails the
  whole ``sbatch``, so ``scut submit`` is designed to be run repeatedly: each
  run drains as much of the backlog as the quota allows.
"""
from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from loguru import logger

from .config import die
from .tasks import task_argv

CHUNK = 1000            # per-sbatch-array cap (MaxArraySize), not a per-run cap
FALLBACK_QUOTA = 500
LOCKED = 3              # exit code: another scut run holds this task set
KILL_GRACE = 30         # seconds between SIGTERM and SIGKILL for a local run
POLL_SECONDS = 0.2


def get_submit_quota() -> int | None:
    """``sacctmgr show qos format=MaxSubmitPU``, first non-blank value.

    Fragile by construction (it breaks if a second QOS ever sets this field),
    but this is the actual mechanism, and it matches what is observed working.
    """
    try:
        r = subprocess.run(
            ["sacctmgr", "show", "qos", "format=MaxSubmitPU", "--parsable2", "--noheader"],
            capture_output=True, text=True)
        for token in r.stdout.split():
            try:
                return int(token)
            except ValueError:
                continue
    except FileNotFoundError:
        die("sacctmgr not found; please check your Slurm configuration")
    return None


def _array_task_count(job_id) -> int:
    """How many submitted jobs one squeue row stands for, as MaxSubmitPU counts them.

    A pending array remainder is a single row (``662100_[352-467%256]``) but
    every task in it counts against the quota; everything else is one job.
    """
    if not isinstance(job_id, str) or "[" not in job_id:
        return 1
    spec = job_id[job_id.index("[") + 1:job_id.rindex("]")].split("%")[0]
    count = 0
    for part in spec.split(","):
        lo, _, rest = part.partition("-")
        hi, _, step = rest.partition(":")
        count += len(range(int(lo), int(hi or lo) + 1, int(step or 1)))
    return count


def current_submitted_count() -> int:
    from simple_slurm import Slurm
    slurm = Slurm()
    slurm.squeue.update_squeue()
    return sum(_array_task_count(j) for j in slurm.squeue.jobs)


def run_one(argv, run_dir) -> int:
    """Executed on the compute node.  Must stay picklable and dependency-light."""
    return _start_one(argv, run_dir).wait()


def _start_one(argv, run_dir, stdout=None) -> subprocess.Popen:
    Path(run_dir).mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["EXPERIMENT_RUN_DIR"] = run_dir
    return subprocess.Popen([os.path.expanduser(argv[0])] + list(argv[1:]),
                            env=env, stdout=stdout)


@contextmanager
def task_lock(tasks_path: Path):
    """Yield whether this process holds the task set's lock.

    Held for the whole of a local run, and around a Slurm submission, so a
    scheduled run and a manual ``scut submit`` can never both claim a task.
    """
    lock = tasks_path.with_name(tasks_path.name + ".lock")
    with open(lock, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def submit(tasks_path: Path, *, limit: int | None = None) -> int:
    with task_lock(tasks_path) as held:
        if not held:
            logger.error(f"{tasks_path} is locked by a running local scut run; "
                         f"not submitting")
            return LOCKED
        return _submit(tasks_path, limit=limit)


def _submit(tasks_path: Path, *, limit: int | None = None) -> int:
    data = json.loads(tasks_path.read_text())
    slurm_cfg, limits, tasks = data["slurm"], data["resource_limits"], data["tasks"]
    wrapper = {"wrapper_python": data["wrapper_python"],
               "wrapper_path": data["wrapper_path"]}

    remaining = [t for t in tasks if t["status"] == "pending"]
    if limit is not None:
        remaining = remaining[:limit]
    if not remaining:
        logger.info("nothing submitted this run (no pending tasks)")
        return 0

    quota = get_submit_quota()
    if quota is None:
        logger.warning(f"MaxSubmitJobsPU not found — using fallback of {FALLBACK_QUOTA}")
        quota = FALLBACK_QUOTA
    queued = current_submitted_count()
    budget = max(0, quota - queued)

    # Older tasks.json files predate the field and get 1 (no alignment).
    group = max(1, int(data.get("variants_per_instance", 1)))
    logger.debug(f"pending={len(remaining)} queued/running={queued} "
                 f"budget={budget} chunk-cap={CHUNK} block={group}")

    if budget == 0:
        logger.info("nothing submitted this run (no quota headroom)")
    else:
        import submitit
        executor = submitit.AutoExecutor(folder=str(tasks_path.parent / "slurmlogs"))
        executor.update_parameters(
            slurm_partition=slurm_cfg["partition"],
            slurm_account=slurm_cfg["account"],
            timeout_min=limits["time_limit_minutes"],
            cpus_per_task=limits["cpus"],
            slurm_additional_parameters={"mem-per-cpu": str(limits["mem_per_cpu"]),
                                         "ntasks": 1},
            name=slurm_cfg["experiment_name"])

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

            with executor.batch():
                jobs = [executor.submit(run_one, task_argv(t, wrapper), t["run_dir"])
                        for t in chunk]
            for t, job in zip(chunk, jobs):
                t["status"], t["slurm_job_id"] = "submitted", job.job_id
                logger.debug(f"{t['id']} -> job {job.job_id}")

            _persist(data, tasks_path)
            budget -= batch_size
            submitted += batch_size
            logger.info(f"submitted batch of {batch_size} (budget remaining: {budget}, "
                        f"pending remaining: {len(remaining)})")

    n_pending = sum(1 for t in tasks if t["status"] == "pending")
    n_submitted = sum(1 for t in tasks if t["status"] == "submitted")
    logger.success(f"still-pending={n_pending}  total-submitted-so-far={n_submitted}")
    return 0


class _Stop:
    """Why a local run stopped early, if it did; set from a signal handler."""
    reason: str | None = None


def run_local(tasks_path: Path, *, limit: int | None = None, jobs: int = 1,
              until=None, not_after=None, schedule_id: str | None = None,
              json_out: bool = False) -> int:
    """No scheduler: run the pending tasks here, `jobs` at a time.

    Used both to smoke-test a config before spending an array on it and, with
    ``scut submit --local --at``, to get real results out of an idle machine.
    A run cut off by `until` or by SIGTERM puts its in-flight tasks back to
    ``pending`` (flagged ``interrupted``), so the next run picks them up rather
    than counting them as failures.

    `schedule_id` is set when systemd started this run; the outcome then also
    goes to ``<version_dir>/schedules/<id>.json`` for ``scut schedule list``.
    """
    from . import schedule

    out_file = schedule.outcome_path(tasks_path, schedule_id) if schedule_id else None
    started = schedule.now()
    summary = {"tasks_path": str(tasks_path), "started_at": schedule.iso(started)}
    if schedule_id:
        summary["id"] = schedule_id

    if not_after is not None and started > not_after:
        logger.warning(f"started at {schedule.iso(started)}, past the not-after time "
                       f"{schedule.iso(not_after)}: skipping, recorded as missed")
        _report({**summary, "outcome": "missed"}, out_file, json_out)
        return 0

    with task_lock(tasks_path) as held:
        if not held:
            logger.error(f"{tasks_path} is locked by another scut run; not starting")
            _report({**summary, "outcome": "locked"}, out_file, json_out)
            return LOCKED

        data = json.loads(tasks_path.read_text())
        wrapper = {"wrapper_python": data["wrapper_python"],
                   "wrapper_path": data["wrapper_path"]}
        remaining = [t for t in data["tasks"] if t["status"] == "pending"]
        if limit is not None:
            remaining = remaining[:limit]
        if out_file:
            _write_json(out_file, {**summary, "outcome": "running"})

        result = _run_locally(data, tasks_path, remaining, wrapper, jobs=jobs,
                              until=until, # fd 2: the programs' stdout must not corrupt the JSON on ours.
                              child_stdout=2 if json_out else None)

    summary.update(result, finished_at=schedule.iso(schedule.now()))
    _report(summary, out_file, json_out)
    return 1 if result["failed"] else 0


def _report(summary: dict, out_file: Path | None, json_out: bool) -> None:
    if out_file:
        _write_json(out_file, summary)
    if json_out:
        print(json.dumps(summary, indent=2))


def _write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    tmp.replace(path)


def _now_iso() -> str:
    from .schedule import iso, now
    return iso(now())


def _run_locally(data, tasks_path, remaining, wrapper, *, jobs: int = 1,
                 until=None, child_stdout=None) -> dict:
    """Run `remaining` in list order, at most `jobs` at once.

    List order is instance-major, so with ``jobs > 1`` an input's arms run side
    by side, as they would share an array on the cluster.  State is persisted
    after every task, from this thread only.
    """
    from .schedule import now

    stop = _Stop()

    def on_signal(signum, _frame):
        stop.reason = signal.Signals(signum).name

    previous = {s: signal.signal(s, on_signal) for s in (signal.SIGTERM, signal.SIGINT)}
    logger.info(f"running {len(remaining)} task(s) locally, {jobs} at a time"
                + (f", until {until.isoformat()}" if until else ""))
    queue = list(remaining)
    running: dict[subprocess.Popen, dict] = {}
    counts = {"ran": 0, "done": 0, "failed": 0, "interrupted": 0, "not_started": 0}
    terminated_at = None
    try:
        while queue or running:
            if stop.reason is None and until is not None and now() >= until:
                stop.reason = "deadline"
            if stop.reason and terminated_at is None:
                counts["not_started"], queue = len(queue), []
                logger.warning(f"stopping ({stop.reason}): terminating {len(running)} "
                               f"running task(s); {counts['not_started']} not started")
                for proc in running:
                    if proc.poll() is None:
                        proc.terminate()      # the wrapper forwards it to the program
                terminated_at = time.monotonic()
            if terminated_at and time.monotonic() - terminated_at > KILL_GRACE:
                for proc in running:
                    if proc.poll() is None:
                        proc.kill()

            while queue and len(running) < jobs:
                t = queue.pop(0)
                argv = task_argv(t, wrapper)
                logger.debug(f"{t['id']}: {' '.join(argv)}")
                t["started_at"] = _now_iso()
                running[_start_one(argv, t["run_dir"], child_stdout)] = t
                counts["ran"] += 1

            finished = [p for p in running if p.poll() is not None]
            for proc in finished:
                t = running.pop(proc)
                code = proc.returncode
                t["finished_at"] = _now_iso()
                if stop.reason is not None and code != 0:
                    # Cut off, not broken: back in the queue for the next run.
                    t["status"], t["interrupted"] = "pending", True
                    t["last_exit_code"] = code
                    counts["interrupted"] += 1
                else:
                    t["status"] = "done" if code == 0 else "failed"
                    t["exit_code"] = code
                    t.pop("interrupted", None)
                    counts["done" if code == 0 else "failed"] += 1
                _persist(data, tasks_path)
            if not finished:
                time.sleep(POLL_SECONDS)
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)

    if stop.reason and (counts["interrupted"] or counts["not_started"]):
        outcome = "interrupted"
    else:
        outcome = "failed" if counts["failed"] else "done"
    counts["pending_left"] = sum(1 for t in data["tasks"] if t["status"] == "pending")
    if counts["failed"]:
        logger.warning(f"{counts['failed']} of {counts['ran']} task(s) exited non-zero")
    if outcome == "interrupted":
        logger.warning(f"interrupted ({stop.reason}); {counts['pending_left']} task(s) "
                       f"still pending, rerun to finish them")
    elif not counts["failed"]:
        logger.success(f"all {counts['ran']} task(s) exited 0")
    return {"outcome": outcome, "stop_reason": stop.reason, **counts}


def _persist(data, tasks_path: Path) -> None:
    """Atomic replace: a crash mid-write must not truncate the task set."""
    tmp = tasks_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(tasks_path)


def status(tasks_path: Path) -> int:
    data = json.loads(tasks_path.read_text())
    counts: dict[str, int] = {}
    for t in data["tasks"]:
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    total = len(data["tasks"])
    print(f"{tasks_path}  ({total} tasks, "
          f"{data.get('variants_per_instance', '?')} variants per input)")
    for k in sorted(counts):
        print(f"  {k:12s} {counts[k]:6d}")
    return 0
