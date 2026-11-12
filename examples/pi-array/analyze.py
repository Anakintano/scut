"""Analyse a copied pi-array campaign, away from the cluster that ran it.

    python3 analyze.py <campaign dir> <collected dir>

<campaign dir> is the unpacked numbered dir (it holds tasks.json);
<collected dir> is what `scut collect <campaign dir>/tasks.json --into DIR`
placed.  Passes (exit 0) when the campaign is readable where it now is and its
results make sense:

- tasks.json's recorded paths point at the cluster (so they were really
  moved), and campaign_dir is recorded, which is what lets scut re-root them;
- every task has a run dir under <campaign dir> with result.json;
- the collected dir has one result per task, every seed exactly once;
- the pooled estimate of pi is within 4 standard errors of math.pi;
- nodes.tsv, if present, names a node for every task.

Stdlib only.
"""

import csv
import json
import math
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    campaign, collected = Path(argv[1]).resolve(), Path(argv[2])
    data = json.loads((campaign / "tasks.json").read_text())
    tasks = data["tasks"]
    problems = []

    built_in = data.get("campaign_dir")
    if built_in is None:
        problems.append("tasks.json has no campaign_dir: built by a scut without it")
    elif Path(built_in) == campaign:
        problems.append(
            f"campaign_dir is {built_in}, here: it was not moved, so this tests nothing"
        )

    # Re-rooted the way scut does it: the run dir relative to where it was built.
    missing = []
    for t in tasks:
        rel = Path(t["run_dir"]).relative_to(built_in) if built_in else None
        if rel is None or not (campaign / rel / "result.json").is_file():
            missing.append(t["id"])
    if missing:
        problems.append(f"{len(missing)} task(s) without result.json here, e.g. {missing[0]}")

    # collect names each file by its run: corpus/seed=N/<input path>.
    results = [json.loads(p.read_text()) for p in sorted(collected.rglob("*")) if p.is_file()]
    seeds = sorted(r["seed"] for r in results)
    wanted = sorted(int(t["factors"]["seed"]) for t in tasks)
    if seeds != wanted:
        problems.append(f"collected seeds {seeds} != the campaign's {wanted}")

    hits = sum(r["hits"] for r in results)
    samples = sum(r["samples"] for r in results)
    if samples:
        p = hits / samples
        pi = 4 * p
        stderr = 4 * math.sqrt(p * (1 - p) / samples)
        off = abs(pi - math.pi) / stderr
        print(
            f"pi ~ {pi:.6f} +- {stderr:.6f} ({samples:,} points, {len(results)} tasks); "
            f"math.pi is {off:.1f} standard errors away"
        )
        if off > 4:
            problems.append("the pooled estimate is more than 4 standard errors from pi")
        hosts = sorted({r["host"] for r in results})
        print(f"ran on {len(hosts)} host(s): {', '.join(hosts)}")
    else:
        problems.append("nothing collected")

    nodes_tsv = campaign / "nodes.tsv"
    if nodes_tsv.is_file():
        with nodes_tsv.open(newline="") as f:
            rows = list(csv.DictReader(f, delimiter="\t"))
        empty = [r["task_id"] for r in rows if not r["node"]]
        kinds = sorted({r["features"] for r in rows if r["features"]})
        print(f"nodes.tsv: {len(rows)} rows, feature sets: {kinds or 'none'}")
        if len(rows) != len(tasks) or empty:
            problems.append(
                f"nodes.tsv: {len(rows)} rows for {len(tasks)} tasks, {len(empty)} without a node"
            )

    for problem in problems:
        print(f"FAIL: {problem}")
    print("OK: the campaign is readable here" if not problems else "")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
