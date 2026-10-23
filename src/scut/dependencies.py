"""Declared dependencies: fingerprinted at ``build``, checked before anything runs.

A campaign's command rarely names everything it runs.  ``main.py`` calls
``minizinc``, and ``minizinc`` finds the solver through its own registry; a
campaign once ran against a solver build other than the one intended, and
nothing in scut could have noticed, because nothing in the config said which
build that was.  So a dependency is **declared**, in ``[dependency.<name>]``,
and scut never guesses one from ``PATH``: a guess would be unreliable, and
hard to review.

Three kinds of fingerprint, any of which a declaration may combine:

* ``git``: the work tree's ``HEAD``, ``git describe``, and whether tracked
  files have uncommitted changes.  It says which *source* you had.
* ``file``: the sha256 of a file.  It says what actually *runs*: a commit does
  not prove the binary was rebuilt from it, hence the advice to use both.
* ``command``: the sha256 of an argv's stdout, for indirection such as
  MiniZinc's solver registry.  It runs where ``build`` and ``submit`` run,
  never on a compute node.

`record` runs at ``build``: it refuses a pin (``expect``) that ``HEAD`` does not
match, or a dirty pinned tree, since that cannot be the pinned commit.
`changes` runs at ``submit`` (both runners, and an ``--at`` timer when it
fires) and at ``build --extend``, which refuse if anything differs from the
record.  There is no override: a rebuild is cheap and never overwrites, and one
campaign should mean one set of dependencies.
"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

from loguru import logger

from .config import Refusal, ScutError
from .model import DependencyRecord, DependencySpec, GitFingerprint, TasksFile


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _last_line(stderr: bytes) -> str:
    """The line of a tool's stderr that usually says why, for a one-line error."""
    lines = stderr.decode(errors="replace").strip().splitlines()
    return f": {lines[-1]}" if lines else ""


def _git(name: str, path: str, *argv: str, what: str | None = None) -> bytes:
    """stdout of ``git -C path argv...``.  An error names the dependency, `what`
    went wrong (by default, which git command failed) and git's reason."""
    try:
        done = subprocess.run(["git", "-C", path, *argv], capture_output=True, check=False)
    except FileNotFoundError:
        raise ScutError(f"[dependency.{name}]: git is not on PATH") from None
    if done.returncode != 0:
        what = what or f"`git {' '.join(argv)}` failed in {path}"
        raise ScutError(f"[dependency.{name}].git: {what}{_last_line(done.stderr)}")
    return done.stdout


def _fingerprint_git(name: str, path: str) -> GitFingerprint:
    if not Path(path).is_dir():
        raise ScutError(f"[dependency.{name}].git: {path} is not a directory")
    # git's reason matters here: on a cluster it is often "dubious ownership"
    # (a repo owned by someone else), which a `safe.directory` entry fixes.
    not_a_tree = f"{path} is not a git work tree"
    if _git(name, path, "rev-parse", "--is-inside-work-tree", what=not_a_tree).strip() != b"true":
        raise ScutError(f"[dependency.{name}].git: {not_a_tree}")
    head = _git(name, path, "rev-parse", "--verify", "HEAD").decode().strip()
    describe = _git(name, path, "describe", "--tags", "--dirty", "--always").decode().strip()
    # Tracked files only, as `describe --dirty` counts them: an untracked build
    # artifact does not make the source something other than HEAD.
    dirty = bool(_git(name, path, "status", "--porcelain", "--untracked-files=no").strip())
    fp: GitFingerprint = {"path": path, "head": head, "describe": describe, "dirty": dirty}
    if dirty:
        fp["diff_sha256"] = _sha256(_git(name, path, "diff", "HEAD", "--binary"))
    return fp


def _fingerprint_file(name: str, path: str) -> str:
    p = Path(path)
    if not p.is_file():
        raise ScutError(f"[dependency.{name}].file: {path} does not exist or is not a file")
    with p.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _fingerprint_command(name: str, argv: list[str]) -> str:
    try:
        done = subprocess.run(argv, capture_output=True, check=False)
    except FileNotFoundError:
        raise ScutError(f"[dependency.{name}].command: {argv[0]} not found") from None
    if done.returncode != 0:
        raise ScutError(
            f"[dependency.{name}].command: `{' '.join(argv)}` exited {done.returncode}"
            + _last_line(done.stderr)
        )
    return _sha256(done.stdout)


def _absolute(path: str) -> str:
    """Absolute, so that ``submit`` from another directory checks the same thing.
    Not resolved: a symlink that is repointed must count as a change."""
    return str(Path(path).absolute())


def fingerprint(name: str, spec: DependencySpec) -> DependencyRecord:
    """Fingerprint one dependency now.  Raises `ScutError` if there is nothing to record."""
    rec: DependencyRecord = {}
    if spec.git is not None:
        rec["git"] = _fingerprint_git(name, _absolute(spec.git))
        if spec.expect is not None:
            rec["git"]["expect"] = spec.expect
    if spec.file is not None:
        path = _absolute(spec.file)
        rec["file"] = {"path": path, "sha256": _fingerprint_file(name, path)}
    if spec.command is not None:
        rec["command"] = {"argv": spec.command, "sha256": _fingerprint_command(name, spec.command)}
    return rec


def _check_pin(name: str, expect: str, git: GitFingerprint) -> None:
    """Refuse unless the work tree is exactly the pinned commit."""
    path = git["path"]
    try:
        pinned = _git(name, path, "rev-parse", "--verify", f"{expect}^{{commit}}").decode().strip()
    except ScutError:
        raise Refusal(
            f"[dependency.{name}].expect = {expect!r} names no commit in {path}",
            f"fetch it into {path}, or correct the pin",
        ) from None
    remedy = f"check out {expect} in {path} (and rebuild what is built from it), or change the pin"
    if pinned != git["head"]:
        raise Refusal(
            f"[dependency.{name}]: {path} is at {git['describe']} ({git['head'][:12]}), "
            f"but expect = {expect!r} is {pinned[:12]}",
            remedy,
        )
    if git["dirty"]:
        raise Refusal(
            f"[dependency.{name}]: {path} is at the pinned commit {expect!r} but has "
            f"uncommitted changes, so what runs is not that commit",
            f"commit or stash the changes in {path}, or {remedy}",
        )


def record(specs: dict[str, DependencySpec]) -> dict[str, DependencyRecord]:
    """At ``build``: fingerprint every dependency and enforce the pins."""
    records = {}
    for name, spec in specs.items():
        rec = fingerprint(name, spec)
        git = rec.get("git")
        if git is not None and spec.expect is not None:
            _check_pin(name, spec.expect, git)
        elif git is not None and git["dirty"]:
            logger.warning(
                f"[dependency.{name}]: {git['path']} has uncommitted changes; recorded as "
                f"{git['describe']}, but that name alone will not reproduce it"
            )
        logger.debug(f"[dependency.{name}] {summary(rec)}")
        records[name] = rec
    return records


def declared(rec: DependencyRecord) -> DependencySpec:
    """The declaration a record was made from, with its paths made absolute."""
    git, file, command = rec.get("git"), rec.get("file"), rec.get("command")
    return DependencySpec(
        git=git["path"] if git else None,
        file=file["path"] if file else None,
        command=command["argv"] if command else None,
        expect=git.get("expect") if git else None,
    )


def as_declared(spec: DependencySpec) -> DependencySpec:
    """`spec` with its paths made absolute, to compare with `declared`."""
    return DependencySpec(
        git=_absolute(spec.git) if spec.git is not None else None,
        file=_absolute(spec.file) if spec.file is not None else None,
        command=spec.command,
        expect=spec.expect,
    )


def _differences(name: str, old: DependencyRecord, new: DependencyRecord) -> list[str]:
    found = []
    og, ng = old.get("git"), new.get("git")
    if og and ng:
        if og["head"] != ng["head"]:
            found.append(
                f"{name}: {og['path']} was at {og['describe']} ({og['head'][:12]}), "
                f"now {ng['describe']} ({ng['head'][:12]})"
            )
        elif og["dirty"] != ng["dirty"]:
            was, now = ("clean", "dirty") if ng["dirty"] else ("dirty", "clean")
            found.append(f"{name}: {og['path']} was {was}, now {now}")
        elif og.get("diff_sha256") != ng.get("diff_sha256"):
            found.append(f"{name}: the uncommitted changes in {og['path']} are not the same")
    of, nf = old.get("file"), new.get("file")
    if of and nf and of["sha256"] != nf["sha256"]:
        found.append(
            f"{name}: {of['path']} had sha256 {of['sha256'][:12]}, now {nf['sha256'][:12]}"
        )
    oc, nc = old.get("command"), new.get("command")
    if oc and nc and oc["sha256"] != nc["sha256"]:
        found.append(
            f"{name}: the output of `{' '.join(oc['argv'])}` had sha256 "
            f"{oc['sha256'][:12]}, now {nc['sha256'][:12]}"
        )
    return found


def changes(recorded: dict[str, DependencyRecord]) -> list[str]:
    """Fingerprint the recorded dependencies again; -> one line per difference.

    A dependency that cannot be fingerprinted any more (a deleted binary, a
    command that now fails) is a difference too, not an error: the campaign
    would run against something other than the record either way.
    """
    found = []
    for name, old in recorded.items():
        try:
            new = fingerprint(name, declared(old))
        except ScutError as e:
            found.append(f"{name}: {e}")
            continue
        found.extend(_differences(name, old, new))
    return found


def check(data: TasksFile, tasks_path: Path) -> None:
    """Before anything of `data` runs: refuse if a dependency changed since ``build``.

    A ``tasks.json`` from before dependencies were recorded has none, and passes.
    """
    found = changes(data.get("dependencies", {}))
    if found:
        raise Refusal(
            f"{tasks_path} was built against other dependencies than are here now:\n  "
            + "\n  ".join(found),
            "restore the recorded version, or `scut build` a new campaign",
        )


def summary(rec: DependencyRecord) -> str:
    """One line for ``scut plan``: describe, short hashes, and dirty if so."""
    parts = []
    git = rec.get("git")
    if git:
        parts.append(
            f"git {git['describe']} ({git['head'][:12]})"
            + (" dirty" if git["dirty"] else "")
            + (f", pinned {git['expect']}" if "expect" in git else "")
        )
    if "file" in rec:
        parts.append(f"file {rec['file']['sha256'][:12]}")
    if "command" in rec:
        parts.append(f"command {rec['command']['sha256'][:12]}")
    return ", ".join(parts)
