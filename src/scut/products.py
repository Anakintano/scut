"""Declared products: whether a task made its files, and getting them out.

``done`` means exit 0.  A program that treats a timeout or a rejection as data
exits 0 without its output, so "made the thing" is a separate fact, recorded
next to ``status`` as ``produced``:

    produced = exit 0, no forwarded signal, every declared product non-empty

The wrapper decides it after the run has exited and writes it to the run's
``outcome.json`` (see ``wrap.py``).  It is never decided from what happens to
be lying in a run dir, so a killed task is never ``produced``.

``scut collect`` places each produced task's product at
``DIR/<run name><suffix>``.  The run name is the task id minus the program and
the variant when the campaign has only one of each, so it keeps the run dirs'
no-collision guarantee (invariant 2) instead of re-deriving names by stem.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path

from .config import Refusal
from .tasks import variant_slug
from .wrap import OUTCOME_FILE

LINK_MODES = ("hard", "sym", "copy")


def read_outcome(run_dir) -> dict | None:
    try:
        return json.loads((Path(run_dir) / OUTCOME_FILE).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def is_produced(task: dict) -> bool:
    return task.get("produced") is True


def produced_from(code: int | None, outcome: dict | None) -> bool:
    """A runner's verdict: the wrapper's, but only for the exit it just saw."""
    return bool(code == 0 and outcome and outcome.get("produced")
                and outcome.get("exit_code") == 0)


def reconcile(data: dict) -> bool:
    """Settle ``submitted`` tasks whose wrapper has written its outcome.

    Slurm runs never report back into ``tasks.json``; their ``outcome.json``
    does.  Changes `data` in place; the caller decides whether to persist (only
    ``submit``, which holds the lock, does).  -> whether anything changed.
    """
    changed = False
    for t in data["tasks"]:
        if t["status"] != "submitted":
            continue
        out = read_outcome(t["run_dir"])
        if out is None:
            continue
        code = out.get("exit_code")
        t["status"] = "done" if code == 0 and out.get("signal") is None else "failed"
        t["exit_code"] = code
        if out.get("signal") is not None:
            t["killed_by"] = out["signal"]
        if t.get("products"):
            t["produced"] = produced_from(code, out)
        changed = True
    return changed


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def run_names(tasks: list[dict]) -> dict[str, str]:
    """Task id -> collected name: the id minus a prefix that every task shares."""
    single_program = len({t["program"] for t in tasks}) == 1
    single_variant = len({variant_slug(t.get("factors") or {}) for t in tasks}) == 1
    names = {}
    for t in tasks:
        parts = t["id"].split("/")
        if single_program:
            parts = parts[1:]
        slug = variant_slug(t.get("factors") or {})
        if single_variant and slug and parts and parts[0] == slug:
            parts = parts[1:]
        names[t["id"]] = "/".join(parts)
    return names


def _place(src: Path, target: Path, link: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.scut-tmp")
    tmp.unlink(missing_ok=True)
    try:
        if link == "hard":
            os.link(src, tmp)
        elif link == "sym":
            tmp.symlink_to(src.resolve())
        else:
            shutil.copy2(src, tmp)
    except OSError as e:
        if link == "hard" and e.errno == 18:          # EXDEV: across file systems
            raise Refusal(f"cannot hard-link {src} into {target.parent}: different "
                          f"file systems", "pass --link copy (or --link sym)") from e
        raise
    os.replace(tmp, target)


def collect(tasks_path: Path, *, into: Path, product: str | None = None,
            suffix: str = "", link: str = "hard", replace: bool = False) -> dict:
    """Place every produced task's `product` under `into`.  Read-only on the
    campaign, so it is safe while the campaign runs."""
    data = json.loads(tasks_path.read_text())
    tasks = data["tasks"]
    reconcile(data)                       # in memory only
    declared = sorted({p for t in tasks for p in t.get("products", [])})
    if product is None:
        if len(declared) != 1:
            raise Refusal(f"{tasks_path} declares {len(declared)} products "
                          f"{declared}; say which one",
                          "pass --product NAME")
        product = declared[0]
    name: str = product
    if name not in declared:
        raise Refusal(f"no task in {tasks_path} declares product {name!r}",
                      f"declared products: {declared}" if declared else
                      "add `products = [...]` to the [program] block and rebuild")

    names = run_names(tasks)
    plan, not_produced, changed, claimed = [], [], [], {}
    for t in tasks:
        if name not in t.get("products", []):
            continue
        out = read_outcome(t["run_dir"]) if is_produced(t) else None
        rec = (out or {}).get("products", {}).get(name)
        if not (out and out.get("produced") and rec):
            # Includes a forced rerun in flight: its outcome is gone already.
            not_produced.append({"id": t["id"], "file": t["file"],
                                 "status": t["status"],
                                 "exit_code": t.get("exit_code", t.get("last_exit_code"))})
            continue
        target = into / (names[t["id"]] + suffix)
        if target in claimed:
            raise Refusal(f"{claimed[target]} and {t['id']} would both be collected "
                          f"to {target}", "use distinct inputs or a different --suffix")
        claimed[target] = t["id"]
        src = Path(t["run_dir"]) / name
        if not src.is_file() or _sha256(src) != rec["sha256"]:
            changed.append(t["id"])
            continue
        if target.exists() or target.is_symlink():
            if (target.exists() and target.samefile(src)) or \
                    (target.exists() and _sha256(target) == rec["sha256"]):
                plan.append((src, target, "skip"))
                continue
            if not replace:
                raise Refusal(f"{target} already holds a different {name} than "
                              f"{t['id']} produced; a rerun changed a product that "
                              f"may already have been consumed",
                              "pass --replace if that is intended")
        plan.append((src, target, "place"))

    # Every refusal has happened above, before anything was touched.
    collected = skipped = 0
    for src, target, action in plan:
        if action == "skip":
            skipped += 1
        else:
            _place(src, target, link)
            collected += 1
    return {"tasks_path": str(tasks_path), "into": str(into), "product": name,
            "collected": collected, "skipped": skipped,
            "changed_since_outcome": changed, "not_produced": not_produced}
