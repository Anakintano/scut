"""Did a requeued task keep its first attempt, say it restarted, and report once?

Run as ``python3 check.py <campaign dir> [<sacct file>]`` once the job has left
the queue.  Two tasks (see ``sweep.toml``) requeue themselves on
their first attempt, ``requeue-once`` and ``requeue-traced``, so the campaign
must show all of these for each of them:

* ``attempts/0/stdout`` says "first attempt" and ``attempts/0/outcome.json``
  has ``signal`` 15: what the first attempt left was moved aside, not
  truncated or deleted by the second;
* the run dir's own ``stdout`` says "second attempt" and its ``outcome.json``
  has ``exit_code`` 0 and ``restarts`` 1;
and for the array:

* ``finished/arrays/<id>/`` holds exactly three tickets, all exit code 0: the
  plain task's and the second attempts of the two requeued tasks.  An attempt
  that was sent back to the queue took none, so the array was not reported
  finished while a task was still to run (a fourth or fifth ticket is such an
  attempt's).  The sweep has three tasks so that it is an array: a single task
  is submitted as a plain job, with no array id and so no array tickets.

On master the second attempt truncates ``stdout`` and removes the first
``outcome.json``, so ``attempts/`` does not exist and ``stdout`` has only the
second attempt's line; and the first attempt takes a ticket too, so there are
five.  Whatever fails here says which of these is missing.

What ``requeue-traced`` saw is printed, not judged (``scontrol-trace`` in its
run dir): how many times ``scontrol show job`` answered in the second after its
SIGTERM, how many times it failed, and the ``JobState`` and ``PreemptTime``
that it showed, with the milliseconds since the first line.  Slurm's
documentation does not say what a job being requeued shows, so this is what
tells us.

When a sacct file is given, its rows are printed, not judged: the first
attempt's row (``REQUEUED``, if Slurm keeps one) is Slurm's to show.

Stdlib-only and Python 3.9, like the wrapper.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path


def read_text(path: Path) -> str:
    return path.read_text() if path.is_file() else ""


def read_json(path: Path) -> dict:
    return json.loads(path.read_text()) if path.is_file() else {}


def trace_lines(path: Path) -> list[str]:
    """What the traced task's ``scontrol-trace`` shows, as short lines (not judged)."""
    lines = read_text(path).splitlines()
    if not lines:
        return ["trace: no samples (no trace file, or the task was killed before its first)"]
    shown = []
    first = None
    for line in lines:
        stamp = re.match(r"T=(\d+) rc=(\d+) ?(.*)", line)
        if stamp is None:
            shown.append(f"unparsed: {line[:100]}")
            continue
        at = int(stamp.group(1)) // 1_000_000
        first = at if first is None else first
        code, text = int(stamp.group(2)), stamp.group(3)
        if code != 0:
            shown.append(f"+{at - first} ms: scontrol exit {code}: {text[:100]!r}")
            continue
        fields = dict(re.findall(r"(?:^|\s)(JobState|PreemptTime|Restarts|Reason)=(\S*)", text))
        shown.append(f"+{at - first} ms: {fields or text[:100]!r}")
    answered = sum(1 for s in shown if "scontrol exit" not in s and "unparsed" not in s)
    # Only the changes, else fifteen near-equal lines.
    changes = [
        s
        for i, s in enumerate(shown)
        if i == 0 or s.split(": ", 1)[1:] != shown[i - 1].split(": ", 1)[1:]
    ]
    summary = f"trace: {len(shown)} samples, {answered} answered, {len(shown) - answered} not"
    return [summary, *changes]


def check_task(task: dict) -> tuple[bool, list[str]]:
    """Checks 1 and 2 for one requeued task.  -> whether they hold, and what was found."""
    run = Path(task["run_dir"])
    name = task["program"]
    kept = run / "attempts" / "0"
    ok = True

    first = read_json(kept / "outcome.json")
    has_first = "first attempt" in read_text(kept / "stdout")
    found = [
        f"{name}: attempts/0: stdout {'kept' if has_first else 'missing'}"
        f", outcome signal {first.get('signal')}"
    ]
    ok = ok and has_first and first.get("signal") == 15

    outcome = read_json(run / "outcome.json")
    last_ok = (
        "second attempt" in read_text(run / "stdout")
        and outcome.get("exit_code") == 0
        and outcome.get("restarts") == 1
    )
    found.append(
        f"{name}: last attempt: exit {outcome.get('exit_code')}, restarts {outcome.get('restarts')}"
        f", {read_text(run / 'stdout').strip().splitlines()[-1:] or 'no stdout'}"
    )
    return ok and last_ok, found


def main(argv: list[str]) -> int:
    campaign = Path(argv[1]).resolve()
    tasks = json.loads((campaign / "tasks.json").read_text())["tasks"]
    ok = True
    found = []
    for name in ("requeue-once", "requeue-traced"):
        [task] = [t for t in tasks if t["program"] == name]
        task_ok, said = check_task(task)
        ok = ok and task_ok
        found += said

    tickets = sorted(p for p in (campaign / "finished" / "arrays").glob("*/*") if p.is_file())
    exits = [read_json(t).get("exit_code") for t in tickets]
    found.append(f"{len(tickets)} array ticket(s), exit codes {exits}")
    ok = ok and exits == [0, 0, 0]

    if len(argv) > 2:
        rows = [r.split("|") for r in Path(argv[2]).read_text().splitlines()[1:] if r]
        found.append("sacct " + ", ".join(f"{r[0]} {r[1]}" for r in rows if len(r) > 1))
    print(("PASS" if ok else "FAIL") + ": " + "; ".join(found))
    [traced] = [t for t in tasks if t["program"] == "requeue-traced"]
    for line in trace_lines(Path(traced["run_dir"]) / "scontrol-trace"):
        print("  " + line)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
