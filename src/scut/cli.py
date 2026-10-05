"""``scut`` -- the command line.

Verbs, in the order a campaign uses them::

    scut build  sweep.toml -Dproject_dir=$PWD    # config -> a numbered tasks.json
    scut plan                                    # what it will run, without running it
    scut submit                                  # into the queue, within quota
    scut status                                  # how far along
    scut nodes                                   # which node ran what
    scut replay --root experiments/latest        # re-parse captured output

``build``/``plan``/``submit``/``status``/``nodes`` default to
``<experiment_root>/latest/tasks.json`` when given no path, because that is the
one you almost always mean.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from loguru import logger

from . import __version__, config, nodes, submit as submit_mod, tasks as tasks_mod, version
from .config import die


def _setup_logging(verbose: bool) -> None:
    logger.remove()
    logger.add(sys.stderr, level="DEBUG" if verbose else "INFO")


def _default_tasks_path(explicit) -> Path:
    if explicit:
        return Path(explicit)
    for candidate in (Path("experiments/latest/tasks.json"),
                      Path("latest/tasks.json"), Path("tasks.json")):
        if candidate.exists():
            return candidate
    die("no tasks.json given and none found at experiments/latest/tasks.json — "
        "pass the path explicitly, or run `scut build` first")


def _source_commit() -> str | None:
    """``git describe`` of the checkout scut is imported from, or ``None``.

    In an editable checkout (``uv run scut`` on a branch) ``__version__`` is
    frozen at the last ``uv sync`` and goes stale as commits land; this is the
    ground truth for what code built a campaign.  An installed (non-editable)
    scut is not a work tree, and its ``__version__`` is already exact.
    """
    pkg = Path(__file__).resolve().parent

    def git(*argv: str) -> str | None:
        try:
            done = subprocess.run(["git", "-C", str(pkg), *argv],
                                  capture_output=True, text=True, check=False)
        except FileNotFoundError:           # no git on this machine
            return None
        return done.stdout.strip() if done.returncode == 0 else None

    toplevel = git("rev-parse", "--show-toplevel")
    # Installed inside *someone else's* repo (a project .venv): their commit,
    # not ours, so record nothing rather than something wrong.
    if toplevel is None or Path(toplevel).resolve() / "src" / "scut" != pkg:
        return None
    return git("describe", "--tags", "--dirty", "--always")


def cmd_build(args) -> int:
    cfg, variables = config.load(args.config, args.defines)

    experiment_root = Path(cfg["experiment_root"])
    experiment_root.mkdir(parents=True, exist_ok=True)
    version_dir = version.next_version_dir(experiment_root)

    task_list, per_instance = tasks_mod.build_tasks(cfg, version_dir / "experiments")
    wrapper = tasks_mod.wrapper_invocation()

    tasks_path = version_dir / "tasks.json"
    tasks_path.write_text(json.dumps({
        "source_config": str(args.config),
        "scut_version": __version__,
        "scut_source": _source_commit(),
        "variables": variables,
        "slurm": cfg["slurm"],
        "resource_limits": cfg["resource_limits"],
        "factors": cfg.get("factors", {}),
        # Size of one input's block of adjacent tasks.  `submit` keeps array
        # chunks a multiple of this so an input's arms are never split across
        # two job arrays -- which would reintroduce the confound the ordering
        # exists to remove.
        "variants_per_instance": per_instance,
        **wrapper,
        "tasks": task_list,
    }, indent=2))

    version.update_latest_symlink(experiment_root, version_dir)
    logger.success(f"wrote {len(task_list)} tasks to {tasks_path}  "
                   f"(experiment_root/latest -> {version_dir.name})")
    return 0


def cmd_plan(args) -> int:
    """What would run, without running it.

    A six-thousand-task array is far too large to eyeball, and the failure mode
    is not a crash -- it is a campaign that runs the wrong thing 6 000 times.
    So: the counts, the factor grid, and one **fully resolved** command line.
    """
    path = _default_tasks_path(args.tasks_path)
    data = json.loads(path.read_text())
    task_list = data["tasks"]
    wrapper = {"wrapper_python": data["wrapper_python"],
               "wrapper_path": data["wrapper_path"]}

    print(f"{path}")
    print(f"  scut            {data.get('scut_version', '?')}")
    if data.get("scut_source"):
        print(f"  scut source     {data['scut_source']}")
    print(f"  tasks           {len(task_list)}")
    print(f"  per input       {data.get('variants_per_instance', '?')} variants")
    inputs = len(task_list) // max(1, data.get("variants_per_instance", 1))
    print(f"  inputs          {inputs}")
    if data.get("factors"):
        print("  factors         " + ", ".join(
            f"{k}({len(v)})" for k, v in data["factors"].items()))
        print("                  rightmost varies fastest, so its levels are adjacent")
    print(f"  wrapper         {data['wrapper_python']} {data['wrapper_path']}")

    idx = args.index if args.index is not None else 0
    if not 0 <= idx < len(task_list):
        die(f"--index {idx} out of range (0..{len(task_list) - 1})")
    t = task_list[idx]
    print(f"\n  task {idx}: {t['id']}")
    print(f"    run_dir   {t['run_dir']}")
    if t.get("factors"):
        print(f"    factors   {t['factors']}")
    print(f"    parser    {t.get('parser') or '(none)'}")
    if t.get("output_envs"):
        print("    env.txt   yes")
    print("    argv      " + " ".join(tasks_mod.task_argv(t, wrapper)))
    return 0


def cmd_submit(args) -> int:
    return submit_mod.submit(_default_tasks_path(args.tasks_path),
                             local=args.local, limit=args.limit)


def cmd_status(args) -> int:
    return submit_mod.status(_default_tasks_path(args.tasks_path))


def cmd_nodes(args) -> int:
    return nodes.collect(_default_tasks_path(args.tasks_path),
                         output=args.output, sacct_file=args.sacct_file)


def cmd_run(args) -> int:
    """Run one command under the wrapper, by hand.  Debugging aid."""
    from . import wrap
    argv = ["run"]
    if args.parser:
        argv += ["--parser", args.parser]
    if args.redir:
        argv += ["--redir"]
    if args.output_envs:
        argv += ["--output-envs"]
    if args.run_dir:
        argv += ["--run-dir", args.run_dir]
    return wrap.main(argv + ["--"] + args.cmd)


def cmd_replay(args) -> int:
    from . import wrap
    argv = ["replay", "--parser", args.parser]
    argv += ["--root", args.root] if args.root else ["--run-dir", args.run_dir]
    return wrap.main(argv)


def build_argparser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="scut", description=(
        "A tool for researchers whose CV shouldn't read "
        "'expert in sbatch flags.'"))
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("-V", "--version", action="version", version=f"scut {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="config -> a new numbered tasks.json")
    b.add_argument("config", type=Path)
    b.add_argument("-D", dest="defines", action="append", default=[],
                   metavar="KEY=VALUE", help="substitute ${KEY} in the config")
    b.set_defaults(func=cmd_build)

    pl = sub.add_parser("plan", help="what will run, without running it")
    pl.add_argument("tasks_path", nargs="?")
    pl.add_argument("--index", type=int, help="show this task instead of the first")
    pl.set_defaults(func=cmd_plan)

    s = sub.add_parser("submit", help="submit pending tasks within quota")
    s.add_argument("tasks_path", nargs="?")
    s.add_argument("--local", action="store_true",
                   help="run serially here instead of submitting (smoke tests)")
    s.add_argument("--limit", type=int, help="submit at most this many tasks")
    s.set_defaults(func=cmd_submit)

    st = sub.add_parser("status", help="task counts by status")
    st.add_argument("tasks_path", nargs="?")
    st.set_defaults(func=cmd_status)

    n = sub.add_parser("nodes", help="join sacct: which node ran each task")
    n.add_argument("tasks_path", nargs="?")
    n.add_argument("-o", "--output", type=Path, default=None)
    n.add_argument("--sacct-file", type=Path, default=None,
                   help="read sacct output from a file instead of invoking it")
    n.set_defaults(func=cmd_nodes)

    r = sub.add_parser("run", help="run one command under the wrapper (debugging)")
    r.add_argument("--parser")
    r.add_argument("--redir", action="store_true")
    r.add_argument("--output-envs", action="store_true",
                   help="also dump the environment to env.txt")
    r.add_argument("--run-dir")
    r.add_argument("cmd", nargs=argparse.REMAINDER)
    r.set_defaults(func=cmd_run)

    rp = sub.add_parser("replay", help="re-parse already-captured output")
    rp.add_argument("--parser", required=True)
    rp.add_argument("--run-dir")
    rp.add_argument("--root")
    rp.set_defaults(func=cmd_replay)

    return p


def main(argv=None) -> int:
    args = build_argparser().parse_args(argv)
    _setup_logging(args.verbose)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
