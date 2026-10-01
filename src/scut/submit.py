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
* **The quota is read, not assumed.**  Submitting past ``MaxSubmitPU`` fails the
  whole ``sbatch``, so ``scut submit`` is designed to be run repeatedly: each
  run drains as much of the backlog as the quota allows.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from loguru import logger

from .config import die
from .tasks import task_argv

CHUNK = 1000            # per-sbatch-array cap (MaxArraySize), not a per-run cap
FALLBACK_QUOTA = 500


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
    Path(run_dir).mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["EXPERIMENT_RUN_DIR"] = run_dir
    return subprocess.run([os.path.expanduser(argv[0])] + list(argv[1:]),
                          env=env).returncode


def submit(tasks_path: Path, *, local: bool = False, limit: int | None = None) -> int:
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

    if local:
        return _run_locally(data, tasks_path, remaining, wrapper)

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


def _run_locally(data, tasks_path, remaining, wrapper) -> int:
    """No scheduler: run the tasks here, in order.

    For smoke-testing a config end to end before spending an array on it, and
    for running the test suite anywhere.  Deliberately serial -- this is a
    correctness check, not a way to get results.
    """
    logger.info(f"running {len(remaining)} task(s) locally, serially")
    failures = 0
    for t in remaining:
        argv = task_argv(t, wrapper)
        logger.debug(f"{t['id']}: {' '.join(argv)}")
        code = run_one(argv, t["run_dir"])
        t["status"] = "done" if code == 0 else "failed"
        t["exit_code"] = code
        failures += code != 0
        _persist(data, tasks_path)
    if failures:
        logger.warning(f"{failures} of {len(remaining)} task(s) exited non-zero")
    else:
        logger.success(f"all {len(remaining)} task(s) exited 0")
    return 1 if failures else 0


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
