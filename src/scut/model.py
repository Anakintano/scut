"""The shapes scut reads and writes, as types.

Two kinds, deliberately different:

* **On-disk records** (``tasks.json``) are ``TypedDict``\\s.  They round-trip
  through ``json`` with no conversion code, and their fields are mutated in
  place (``status``, ``slurm_job_id``, ...) as a campaign runs.  Fields that
  older files lack are ``NotRequired``, so those files stay readable; the
  golden test is the arbiter of the format.
* **A parsed config** is a tree of frozen dataclasses.  ``config.validate`` is
  the one place where the ``dict[str, Any]`` from ``tomllib`` becomes a
  `Config`, so everything downstream of it is typed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, NotRequired, TypedDict

TaskStatus = Literal["pending", "submitted", "done", "failed"]


class Task(TypedDict):
    """One cell of the campaign: a program, one factor combination, one input."""

    id: str
    program: str
    factors: dict[str, Any]
    command: list[str]
    parser: str | None
    kind: str
    file: str
    run_dir: str
    status: TaskStatus
    slurm_job_id: str | None
    # Older files predate these; readers default them (see `tasks.task_argv`).
    redirect: NotRequired[bool]
    output_envs: NotRequired[bool]
    wrapped: NotRequired[bool]
    # Only present when the program declares products.
    products: NotRequired[list[str]]
    produced: NotRequired[bool]
    # The history of a run, written by the runners.
    started_at: NotRequired[str | None]
    finished_at: NotRequired[str | None]
    exit_code: NotRequired[int | None]
    last_exit_code: NotRequired[int]
    interrupted: NotRequired[bool]
    killed_by: NotRequired[int]


class WrapperInvocation(TypedDict):
    """How the array starts the wrapper; resolved once, at build time."""

    wrapper_python: str
    wrapper_path: str
    #: ``major.minor.micro`` of `wrapper_python`, probed at build time.
    wrapper_python_version: NotRequired[str]


class SlurmTable(TypedDict, total=False):
    """``[slurm]`` as written, kept verbatim in ``tasks.json``.

    Nothing is required at build time: a campaign that only ever runs locally
    needs none of it.  ``scut submit`` turns it into a `SlurmSpec`, and that is
    where a missing key is refused.
    """

    experiment_name: str
    partition: str
    account: str


class ResourceLimitsTable(TypedDict, total=False):
    """``[resource_limits]`` as written; like `SlurmTable`, checked at submission."""

    time_limit_minutes: int
    cpus: int
    mem_per_cpu: int


class ExtensionRecord(TypedDict):
    """One ``scut build --extend``, appended to ``TasksFile.extensions``."""

    at: str
    config: str
    config_sha256: str
    variables: dict[str, str]
    variable_sources: dict[str, str]
    added: int
    new_arms: int
    allow_new_arms: bool


class GitFingerprint(TypedDict):
    """A ``git`` dependency at build time: which source was checked out."""

    path: str
    head: str
    describe: str
    #: Uncommitted changes to tracked files; untracked files do not count.
    dirty: bool
    #: sha256 of ``git diff HEAD --binary``, only when dirty: a tree that was
    #: already dirty at build and was edited since must still count as changed.
    diff_sha256: NotRequired[str]
    #: The pin as written in the config, if there was one.
    expect: NotRequired[str]


class FileFingerprint(TypedDict):
    """A ``file`` dependency at build time: what actually runs."""

    path: str
    sha256: str


class CommandFingerprint(TypedDict):
    """A ``command`` dependency at build time: the sha256 of its stdout."""

    argv: list[str]
    sha256: str


class DependencyRecord(TypedDict, total=False):
    """One ``[dependency.<name>]``, fingerprinted; it has at least one of the three."""

    git: GitFingerprint
    file: FileFingerprint
    command: CommandFingerprint


class TasksFile(TypedDict):
    """``tasks.json``: one campaign, and the record of how it was built."""

    wrapper_python: str
    wrapper_path: str
    tasks: list[Task]
    slurm: SlurmTable
    resource_limits: ResourceLimitsTable
    source_config: NotRequired[str]
    scut_version: NotRequired[str]
    # `git describe` of an editable checkout; None for an installed scut.
    scut_source: NotRequired[str | None]
    wrapper_python_version: NotRequired[str]
    variables: NotRequired[dict[str, str]]
    variable_sources: NotRequired[dict[str, str]]
    factors: NotRequired[dict[str, list[Any]]]
    variants_per_instance: NotRequired[int]
    extensions: NotRequired[list[ExtensionRecord]]
    # Only present when the config declares dependencies; a file without it is
    # not checked at submit (see `scut.dependencies`).
    dependencies: NotRequired[dict[str, DependencyRecord]]


@dataclass(frozen=True, slots=True)
class ProgramSpec:
    """One ``[program.<name>]``, either schema, normalised (see `config.program_spec`)."""

    command: list[str]
    parser: str | None
    redirect: bool
    output_envs: bool
    #: Files the run must leave in its run dir to count as ``produced``.
    products: list[str]
    #: False for the legacy schema, whose command already invokes a wrapper.
    wrapped: bool


@dataclass(frozen=True, slots=True)
class DependencySpec:
    """One ``[dependency.<name>]`` as written; at least one of `git`, `file`, `command`."""

    #: A work tree: its ``HEAD``, ``git describe``, and whether it is dirty.
    git: str | None
    #: A file whose sha256 is recorded.
    file: str | None
    #: An argv whose stdout's sha256 is recorded.
    command: list[str] | None
    #: A commit-hash prefix or tag that `git`'s ``HEAD`` must be; only with `git`.
    expect: str | None


@dataclass(frozen=True, slots=True)
class Config:
    """A validated experiment config."""

    experiment_root: str
    #: ``[input.<name>].arguments``: a kind, then ``path|<glob>``.
    inputs: dict[str, list[str]]
    #: In file order, which is the order of a block's arms.
    programs: dict[str, ProgramSpec]
    slurm: SlurmTable
    resource_limits: ResourceLimitsTable
    factors: dict[str, list[Any]]
    #: ``[dependency.<name>]``, in file order; empty when none are declared.
    dependencies: dict[str, DependencySpec]


@dataclass(frozen=True, slots=True)
class SlurmSpec:
    """What a Slurm submission needs from ``[slurm]``; see `submit.slurm.slurm_spec`."""

    experiment_name: str
    partition: str
    account: str


@dataclass(frozen=True, slots=True)
class ResourceLimits:
    """What a Slurm submission needs from ``[resource_limits]``, per array task."""

    time_limit_minutes: int
    cpus: int
    mem_per_cpu: int
