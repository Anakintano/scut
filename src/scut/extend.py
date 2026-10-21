"""``scut build --extend``: more inputs for an existing campaign.

The config is expanded again and only the tasks whose identity (program,
factor values, input file) is new are appended, as ``pending``.  Existing
tasks keep their id, status, run dir and history, so the next ``submit`` runs
exactly the new ones and the corpus stays one campaign rather than N batches.

Extending is for "more inputs", not for "a different experiment", so it
refuses when anything that defines an existing task has changed.  A changed
``-D`` therefore passes exactly when it changes no existing task -- one that
only widens a glob does not.  A different experiment is a new ``build``, and
invariant 3 is untouched.

New *arms* of an old input are refused unless asked for: they would run at
another time, in another submission, maybe on other nodes than the old arms,
which is the confound invariant 1 exists to prevent.  New inputs carry no such
risk; all of their arms are new together.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import clock
from .config import Refusal
from .submit.common import persist, task_lock
from .tasks import build_tasks

#: What defines a task.  Status, timestamps and job ids are its history.
DEFINING = ("program", "factors", "file", "kind", "command", "parser", "redirect",
            "output_envs", "wrapped", "products")


def _definition(t: dict) -> dict:
    d = {k: t.get(k) for k in DEFINING}
    d["products"] = t.get("products", [])
    d["run_dir"] = str(Path(t["run_dir"]).resolve())
    return d


def extend(tasks_path: Path, cfg: dict, variables: dict, config_path: Path,
           *, allow_new_arms: bool = False) -> dict:
    tasks_path = tasks_path.resolve()          # `latest` -> its number
    version_dir = tasks_path.parent
    with task_lock(tasks_path) as held:
        if not held:
            raise Refusal(f"{tasks_path} is locked by a running scut run",
                          "extend it after that run finishes (scut schedule list)")
        data = json.loads(tasks_path.read_text())

        root = Path(cfg["experiment_root"])
        if root.resolve() != version_dir.parent:
            raise Refusal(f"this config's experiment_root is {root}, but {tasks_path} "
                          f"lives under {version_dir.parent}",
                          "pass the -D values the campaign was built with")
        for key in ("slurm", "resource_limits"):
            if cfg[key] != data.get(key):
                raise Refusal(f"[{key}] differs from the campaign's: {cfg[key]} vs "
                              f"{data.get(key)}",
                              "extending is for more inputs; a different experiment "
                              "is a new `scut build` without --extend")

        rebuilt, per_instance = build_tasks(cfg, root / version_dir.name / "experiments")
        by_id = {t["id"]: t for t in rebuilt}
        for old in data["tasks"]:
            new = by_id.get(old["id"])
            if new is None:
                raise Refusal(f"task {old['id']} ({old['file']}) is not in the rebuilt "
                              f"task list: an input was removed or a glob narrowed",
                              "extending only adds inputs; restore the input, or "
                              "make a new campaign")
            a, b = _definition(old), _definition(new)
            diff = next((k for k in a if a[k] != b[k]), None)
            if diff is not None:
                raise Refusal(f"task {old['id']} changed its {diff}: {a[diff]!r} -> "
                              f"{b[diff]!r}",
                              "extending is for more inputs; a changed experiment "
                              "is a new `scut build` without --extend")

        old_ids = {t["id"] for t in data["tasks"]}
        old_files = {t["file"] for t in data["tasks"]}
        added = [t for t in rebuilt if t["id"] not in old_ids]
        new_arms = [t for t in added if t["file"] in old_files]
        if new_arms and not allow_new_arms:
            raise Refusal(f"{len(new_arms)} new task(s) are new arms of inputs the "
                          f"campaign already has, e.g. {new_arms[0]['id']}. They would "
                          f"run at a different time, in a different submission, maybe "
                          f"on different nodes from the old arms: the confound "
                          f"instance-major ordering exists to prevent",
                          "make a new campaign, or pass --allow-new-arms if a "
                          "comparison across that boundary is acceptable")

        data["tasks"].extend(added)
        data["factors"] = cfg.get("factors", {})
        data["variants_per_instance"] = per_instance
        data.setdefault("extensions", []).append({
            "at": clock.iso(clock.now()),
            "config": str(config_path),
            "config_sha256": hashlib.sha256(Path(config_path).read_bytes()).hexdigest(),
            "variables": variables,
            "added": len(added),
            "new_arms": len(new_arms),
            "allow_new_arms": allow_new_arms,
        })
        persist(data, tasks_path)
    return {"tasks_path": str(tasks_path), "added": len(added),
            "new_arms": len(new_arms), "total": len(data["tasks"])}
