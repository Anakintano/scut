"""Which kind of machine this is: a Slurm cluster's, or your own.

Each kind gets one way of running tasks, and the other is refused before any
other logic runs:

* **No Slurm here** (no ``sbatch`` on PATH): every Slurm command would fail,
  so ``scut submit`` and ``scut nodes`` (without ``--sacct-file``) are refused
  up front, naming ``--local``.
* **Slurm here**: this is a shared login node, which is a bad place for local
  runs -- they compete with everyone's interactive work, and a smoke test is
  more faithful as a tiny campaign submitted to the queue anyway.  So
  ``scut submit --local`` and ``scut run`` are refused.

Neither changes what a command does once it is allowed; reading commands
(``plan``, ``status``, ``collect``, ``replay``, ...) are allowed everywhere.
There is deliberately no override: detection is ``sbatch`` on PATH, and
nothing else.
"""

from __future__ import annotations

import shutil

from .config import Refusal


def has_slurm() -> bool:
    """Whether this machine can submit to Slurm: ``sbatch`` is on PATH."""
    return shutil.which("sbatch") is not None


def require_slurm(what: str, *, local_alternative: str | None = None) -> None:
    """Refuse `what` (a Slurm command) on a machine without Slurm."""
    if has_slurm():
        return
    raise Refusal(
        f"{what} needs Slurm, and this machine has none (no `sbatch` on PATH)",
        f"run it on the cluster's login node, or {local_alternative} here"
        if local_alternative
        else "run it on the cluster's login node",
    )


def require_no_slurm(what: str) -> None:
    """Refuse `what` (a local run) on a machine with Slurm, i.e. a login node."""
    if not has_slurm():
        return
    raise Refusal(
        f"{what} runs tasks on this machine, which has Slurm (`sbatch` is on PATH): "
        f"a shared login node is no place for local runs",
        "to smoke-test, build the campaign over a tiny glob and `scut submit` it; "
        "to run locally, build and run it on your own machine",
    )
