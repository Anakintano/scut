"""Did a requeued task keep its first attempt, say it restarted, and report once?

Run as ``python3 check.py <campaign dir> [<sacct file>]`` once the job has left
the queue.  The task (see ``sweep.toml``) requeues itself on its first attempt,
so the campaign must show all of:

* ``attempts/0/stdout`` says "first attempt" and ``attempts/0/outcome.json``
  has ``signal`` 15: what the first attempt left was moved aside, not
  truncated or deleted by the second;
* the run dir's own ``stdout`` says "second attempt" and its ``outcome.json``
  has ``exit_code`` 0 and ``restarts`` 1;
* the array's ``finished/arrays/<id>/`` holds exactly two tickets, both exit
  code 0: the plain task's and the requeued task's second attempt.  The attempt
  that was sent back to the queue took none, so the array was not reported
  finished while the task was still to run (a third ticket is that attempt's).
  The sweep has two tasks so that it is an array: a single task is submitted as
  a plain job, with no array id and so no array tickets.

On master the second attempt truncates ``stdout`` and removes the first
``outcome.json``, so ``attempts/`` does not exist and ``stdout`` has only the
second attempt's line; and the first attempt takes a ticket too, so there are
three.  Whatever fails here says which of the three is missing.

When a sacct file is given, its rows are printed, not judged: the first
attempt's row (``REQUEUED``, if Slurm keeps one) is Slurm's to show.

Stdlib-only and Python 3.9, like the wrapper.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def read_text(path: Path) -> str:
    return path.read_text() if path.is_file() else ""


def read_json(path: Path) -> dict:
    return json.loads(path.read_text()) if path.is_file() else {}


def main(argv: list[str]) -> int:
    campaign = Path(argv[1]).resolve()
    [task] = [
        t
        for t in json.loads((campaign / "tasks.json").read_text())["tasks"]
        if t["program"] == "requeue-once"
    ]
    run = Path(task["run_dir"])
    kept = run / "attempts" / "0"
    found = []
    ok = True

    first = read_json(kept / "outcome.json")
    has_first = "first attempt" in read_text(kept / "stdout")
    found.append(
        f"attempts/0: stdout {'kept' if has_first else 'missing'}"
        f", outcome signal {first.get('signal')}"
    )
    ok = ok and has_first and first.get("signal") == 15

    outcome = read_json(run / "outcome.json")
    last_ok = (
        "second attempt" in read_text(run / "stdout")
        and outcome.get("exit_code") == 0
        and outcome.get("restarts") == 1
    )
    found.append(
        f"last attempt: exit {outcome.get('exit_code')}, restarts {outcome.get('restarts')}"
        f", {read_text(run / 'stdout').strip().splitlines()[-1:] or 'no stdout'}"
    )
    ok = ok and last_ok

    tickets = sorted(p for p in (campaign / "finished" / "arrays").glob("*/*") if p.is_file())
    exits = [read_json(t).get("exit_code") for t in tickets]
    found.append(f"{len(tickets)} array ticket(s), exit codes {exits}")
    ok = ok and exits == [0, 0]

    if len(argv) > 2:
        rows = [r.split("|") for r in Path(argv[2]).read_text().splitlines()[1:] if r]
        found.append("sacct " + ", ".join(f"{r[0]} {r[1]}" for r in rows if len(r) > 1))
    print(("PASS" if ok else "FAIL") + ": " + "; ".join(found))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
