"""Reading an experiment config: ``${}`` substitution, then validation.

Two program schemas are accepted, and the split is deliberate rather than
transitional:

**Current** -- the config describes the *experiment's own command*, and the
wrapper is the tool's business::

    [program.solve]
    command     = ["uv", "run", "python", "main.py", "--solver", "${solver}"]
    parser      = "parsers/mine.py"  # optional
    redirect    = true               # optional, default true
    output_envs = false              # optional, default false

**Legacy** -- ``binary`` + ``arguments``, where the caller was expected to
spell ``runwrap.py run --parser ... --redir`` themselves and bury the real
command inside it.  Still read, so a config written against the old harness
keeps working (and so the golden test in ``tests/`` can prove the extraction
changed nothing), but it is not what the README documents.

``[factors]`` come in two forms.  A **list** factor's level is a value
substituted inside a token (``"--seed=${seed}"``).  A **table** factor
(``[factors.<name>]``) names each level and maps it to a list of tokens, which
replace a token that is exactly ``${name}``: that is how an arm differing in
more than one token, or in a flag being absent, is written once rather than as
one program per cell.  `Config.factors` holds level *names* for both forms, so
everything that combines, names or counts arms reads one shape;
`Config.factor_levels` holds the tokens.
"""

from __future__ import annotations

import re
import string
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from loguru import logger

from .model import Config, DependencySpec, ProgramSpec


class ScutError(Exception):
    """scut cannot carry on; the message says why, in a line.

    Raised by library code and reported by ``cli.main``, which logs it and
    exits 1 -- so ``config``, ``tasks`` and the runners can be called (and
    tested) without anything calling ``sys.exit`` underneath them.  A request
    scut *declines*, with a remedy, is a `Refusal` instead.
    """


def parse_defines(raw_defines: list[str]) -> dict[str, str]:
    variables = {}
    for item in raw_defines:
        if "=" not in item:
            raise ScutError(f"-D{item!r} is not in KEY=VALUE form")
        key, _, value = item.partition("=")
        if not value:
            raise ScutError(
                f"-D{key} was given an empty value — "
                f"if this came from an unset shell variable, that's the bug to fix"
            )
        variables[key] = value
        logger.debug(f"-D{key}={value}")
    return variables


def substitute(raw_toml: str, variables: dict[str, str], config_path: Path) -> str:
    """Resolve ``${name}`` against `variables`.

    ``${name}`` rather than ``{name}`` specifically to avoid colliding with
    TOML's own inline-table syntax.  Factor placeholders are *not* resolved
    here -- they are resolved per task, after the product is expanded, so they
    are left alone by pre-seeding them as literals.
    """
    template = string.Template(raw_toml)
    passthrough = {f: f"${{{f}}}" for f in deferred_names(raw_toml)}

    try:
        return template.substitute(**{**passthrough, **variables})
    except KeyError as e:
        missing = e.args[0]
        raise ScutError(
            f"{config_path} references ${{{missing}}}, but no -D{missing}=... was "
            f"supplied, no [factors] entry declares it, and it is not one of "
            f"the per-task placeholders {TASK_PLACEHOLDERS}"
        ) from None


#: Resolved per task in `tasks.py`, not per config: the input file, its kind
#: (the first token of the [input] arguments) and its glob-relative run name.
TASK_PLACEHOLDERS = ("input", "kind", "name")


def referenced_names(raw_toml: str) -> dict[str, int]:
    """Every ``${name}``/``$name`` in the document -> the 1-based line it first
    appears on, in order of first appearance."""
    pattern = string.Template.pattern
    first: dict[str, int] = {}
    for m in pattern.finditer(raw_toml):
        name = m.group("named") or m.group("braced")
        if name and name not in first:
            first[name] = raw_toml.count("\n", 0, m.start()) + 1
    return first


def deferred_names(raw_toml: str) -> list[str]:
    """Per-task placeholders are legitimate ${...} that must survive the config
    pass intact: they are resolved once per task, after the product is
    expanded.  Factor names, plus the built-ins every task carries."""
    return _declared_factor_names(raw_toml) + list(TASK_PLACEHOLDERS)


def missing_names(raw_toml: str, variables: dict[str, str]) -> list[str]:
    """Referenced, not deferred, not supplied -- in order of first appearance."""
    deferred = set(deferred_names(raw_toml))
    return [n for n in referenced_names(raw_toml) if n not in deferred and n not in variables]


#: ``[factors.<name>]``, the header of a table factor (see `factor_levels`).
_TABLE_FACTOR_HEADER = re.compile(r"\[\s*factors\s*\.\s*([A-Za-z0-9_-]+)\s*\]\s*(#.*)?")


def _declared_factor_names(raw_toml: str) -> list[str]:
    """The keys of ``[factors]`` and the names of ``[factors.<name>]`` tables,
    read before substitution.

    Chicken-and-egg: substitution must leave factor placeholders alone, but the
    factor names live in the document being substituted.  A line-level scan is
    enough -- the names are plain identifiers, and getting this wrong fails
    loudly at substitution rather than silently.  The keys *inside* a
    ``[factors.<name>]`` table are level names, not factors, so they are skipped.
    """
    names: list[str] = []
    in_factors = False
    for line in raw_toml.splitlines():
        s = line.strip()
        if s.startswith("["):
            in_factors = s in ("[factors]", "[ factors ]")
            header = _TABLE_FACTOR_HEADER.fullmatch(s)
            if header:
                names.append(header.group(1))
            continue
        if in_factors and "=" in s and not s.startswith("#"):
            names.append(s.split("=", 1)[0].strip())
    return names


class CannotAsk(Exception):  # noqa: N818 -- names the outcome, read as `except CannotAsk`
    """Raised by an `ask` callback that cannot reach anyone; says why."""


#: `ask(names, context, defaults)` in `load`: context maps a name to
#: (``file:line``, line); defaults maps a name to the value to offer, if any.
AskFn = Callable[[list[str], dict[str, tuple[str, str]], dict[str, str]], dict[str, str]]


def load(
    config_path: Path,
    defines: list[str],
    *,
    ask: AskFn | None = None,
    forget: tuple[str, ...] = (),
    reprompt: bool = False,
) -> tuple[Config, dict[str, str], dict[str, str], dict[str, str]]:
    """-> (the validated config, the variables that produced it, where each came from,
    the values `ask` supplied this time -- for the caller to store unless the
    build fails with an error; see `scut.variables`).

    Each variable is resolved ``-D`` -> stored -> `ask` -> error; see
    `scut.variables`.  `ask(names, context, defaults)` gets the missing names in
    file order and, per name, (``file:line``, that line) where it is first used;
    it returns a value for every name, or raises `CannotAsk`.  `forget` names
    stored values to ignore.  With `reprompt`, every stored value is asked again,
    offered as the default.
    """
    from . import variables as vars_mod

    defined = parse_defines(defines)
    raw = config_path.read_text()
    referenced = referenced_names(raw)

    unused = set(defined) - set(referenced)
    if unused:
        logger.warning(
            f"-D value(s) {sorted(unused)} were supplied but never "
            f"referenced in {config_path} — check for a typo'd placeholder name"
        )

    variables = dict(defined)
    sources = dict.fromkeys(defined, "define")

    stored = vars_mod.load_stored(config_path)
    stored = {k: v for k, v in stored.items() if k not in forget}
    store_file = vars_mod.store_path(config_path)
    # Offered, not used: the operator confirms each one or corrects it.
    defaults = stored if reprompt else {}
    for name in missing_names(raw, variables):
        if name in stored and not reprompt:
            variables[name], sources[name] = stored[name], "stored"
            vars_mod.check_recollected(name, stored[name], store_file)
    stale = sorted(set(stored) - set(referenced))
    if stale:
        logger.debug(
            f"stored value(s) {stale} in {store_file} are not referenced "
            f"by {config_path}; left in place"
        )

    prompted: dict[str, str] = {}
    missing = missing_names(raw, variables)
    why_not = None
    if missing and ask is not None:
        lines = raw.splitlines()
        context = {
            n: (f"{config_path.name}:{referenced[n]}", lines[referenced[n] - 1].strip())
            for n in missing
        }
        try:
            prompted = ask(missing, context, {n: defaults[n] for n in missing if n in defaults})
        except CannotAsk as e:
            why_not = str(e)
        else:
            variables.update(prompted)
            sources.update(dict.fromkeys(prompted, "prompt"))
            missing = []
    if missing:
        raise ScutError(
            f"{config_path} references variable(s) with no value: "
            + ", ".join(f"${{{n}}} (line {referenced[n]})" for n in missing)
            + "\nsupply "
            + " ".join(f"-D{n}=..." for n in missing)
            + (f" ({why_not})" if why_not else "")
        )

    raw_cfg = tomllib.loads(substitute(raw, variables, config_path))
    cfg = validate(raw_cfg, config_path)

    # The factor scan in `_declared_factor_names` is line-based; a factor it
    # misses (dotted key, inline table) would be treated as a config variable,
    # and its value would replace every level.  Refuse rather than run that.
    shadowed = sorted(set(variables) & set(cfg.factors))
    if shadowed:
        raise ScutError(
            f"{shadowed} are [factors] in {config_path} but were also given a value "
            f"({', '.join(sources[n] for n in shadowed)}) — that would replace every "
            f"level; declare factors as plain `name = [...]` lines under [factors], "
            f"or as [factors.<name>] tables"
        )
    return cfg, variables, sources, prompted


REQUIRED_SECTIONS = ("experiment_root", "input", "program", "slurm", "resource_limits")


def validate(cfg: dict[str, Any], config_path: Path | str) -> Config:
    """The one place a ``tomllib`` dict becomes a `Config`; dies if it can't."""
    for key in REQUIRED_SECTIONS:
        if key not in cfg:
            raise ScutError(f"{config_path} has no {key!r} — required")

    for pname, pcfg in cfg["program"].items():
        legacy = "binary" in pcfg or "arguments" in pcfg
        current = "command" in pcfg
        if legacy and current:
            raise ScutError(
                f"[program.{pname}] mixes the current schema (`command`) with the "
                f"legacy one (`binary`/`arguments`) — pick one"
            )
        if not legacy and not current:
            raise ScutError(f"[program.{pname}] has neither `command` nor `binary`/`arguments`")
        if current and not isinstance(pcfg["command"], list):
            raise ScutError(
                f"[program.{pname}].command must be a list of tokens, not a string — "
                f"scut never runs anything through a shell"
            )
        products = pcfg.get("products", [])
        if not isinstance(products, list) or not all(
            isinstance(p, str) and p and not Path(p).is_absolute() and ".." not in Path(p).parts
            for p in products
        ):
            raise ScutError(
                f"[program.{pname}].products must be a list of file names relative "
                f"to the run dir (no absolute paths, no `..`)"
            )
        if legacy and products:
            raise ScutError(
                f"[program.{pname}] declares `products` with the legacy schema; scut "
                f"does not run that wrapper, so it cannot check them — use `command`"
            )
        if legacy:
            logger.warning(
                f"[program.{pname}] uses the legacy `binary`/`arguments` schema. "
                f"The current form is `command = [...]` plus an optional "
                f'`parser = "..."`; scut runs the wrapper itself.'
            )

    factors, levels_of = factor_tables(cfg.get("factors", {}), cfg["program"])

    return Config(
        experiment_root=cfg["experiment_root"],
        inputs={name: list(icfg["arguments"]) for name, icfg in cfg["input"].items()},
        programs={name: program_spec(pcfg) for name, pcfg in cfg["program"].items()},
        slurm=cfg["slurm"],
        resource_limits=cfg["resource_limits"],
        factors=factors,
        factor_levels=levels_of,
        dependencies={
            name: dependency_spec(name, dcfg) for name, dcfg in cfg.get("dependency", {}).items()
        },
    )


def factor_tables(
    raw: dict[str, Any], programs: dict[str, Any]
) -> tuple[dict[str, list[Any]], dict[str, dict[str, list[str]]]]:
    """``[factors]`` -> (name -> levels, table factor -> level name -> tokens).

    A table factor's levels in the first are its level names, so that every
    reader of `Config.factors` sees one shape whatever the form.
    """
    factors: dict[str, list[Any]] = {}
    levels_of: dict[str, dict[str, list[str]]] = {}
    for fname, levels in raw.items():
        if isinstance(levels, dict):
            levels_of[fname] = factor_levels(fname, levels)
            factors[fname] = list(levels_of[fname])
        elif isinstance(levels, list) and levels:
            factors[fname] = levels
        else:
            raise ScutError(
                f"[factors].{fname} must be a non-empty list of levels, "
                f"or a [factors.{fname}] table of named levels"
            )
    _check_table_references(levels_of, list(factors), programs)
    return factors, levels_of


#: A level name becomes a path component of every run dir of its arm.
LEVEL_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


def factor_levels(fname: str, table: dict[str, Any]) -> dict[str, list[str]]:
    """One ``[factors.<name>]``, checked: level name -> the tokens it contributes.

    The name, not the tokens, is the level's identity (in the variant slug, the
    run dir and ``task["factors"]``), so it must be safe as a path component;
    a name starting with ``-`` or ``.`` would read as a flag or hide the dir.
    """
    where = f"[factors.{fname}]"
    if not table:
        raise ScutError(f"{where} must name at least one level")
    for level, tokens in table.items():
        if not LEVEL_NAME.fullmatch(level):
            raise ScutError(
                f"{where} level {level!r} is not usable as a run dir name: use letters, "
                f"digits, `_`, `.` and `-`, not starting with `-` or `.`"
            )
        if not (isinstance(tokens, list) and all(isinstance(t, str) for t in tokens)):
            raise ScutError(
                f"{where}.{level} must be a list of command tokens (strings), possibly empty"
            )
    return {level: list(tokens) for level, tokens in table.items()}


def _check_table_references(
    levels_of: dict[str, dict[str, list[str]]], factor_names: list[str], programs: dict[str, Any]
) -> None:
    """A table factor's level is spliced in as whole tokens, so it may only
    stand alone in a token; and its own tokens are final.

    Inside a larger token (``"--x=${lifting}"``) there is no single right way
    to join several tokens into one, and `string.Template` would otherwise
    substitute the level's *name* there without a word.  A level that refers to
    a factor or a per-task placeholder is refused to keep one level of
    indirection: allowing it later is additive, forbidding it later would not be.
    """
    per_task = set(factor_names) | set(TASK_PLACEHOLDERS)
    for fname, levels in levels_of.items():
        for level, tokens in levels.items():
            for tok in tokens:
                used = sorted(set(_placeholders(tok)) & per_task)
                if used:
                    raise ScutError(
                        f"[factors.{fname}].{level} token {tok!r} refers to ${{{used[0]}}}; "
                        f"a level's tokens are fixed when the config is read, and may "
                        f"only use -D variables"
                    )
    for pname, pcfg in programs.items():
        tokens = pcfg.get("command") or [pcfg.get("binary"), *pcfg.get("arguments", [])]
        for tok in tokens:
            if not isinstance(tok, str):
                continue
            for fname in _placeholders(tok):
                alone = f"${{{fname}}}"
                if fname in levels_of and tok not in (alone, f"${fname}"):
                    raise ScutError(
                        f"[program.{pname}] token {tok!r} uses the table factor "
                        f"{alone} inside a larger token; its levels are lists of "
                        f"tokens, so it must be a token of its own: {alone!r}"
                    )


def _placeholders(token: str) -> list[str]:
    """The ``${name}``/``$name`` in `token` (not ``$$``-escaped ones)."""
    return [
        m.group("named") or m.group("braced")
        for m in string.Template.pattern.finditer(token)
        if m.group("named") or m.group("braced")
    ]


DEPENDENCY_KEYS = ("git", "file", "command", "expect")


def dependency_spec(name: str, dcfg: Any) -> DependencySpec:
    """One ``[dependency.<name>]``, checked; see `scut.dependencies` for what each key records."""
    where = f"[dependency.{name}]"
    if not isinstance(dcfg, dict):
        raise ScutError(f"{where} must be a table with `git`, `file` and/or `command`")
    unknown = sorted(set(dcfg) - set(DEPENDENCY_KEYS))
    if unknown:
        raise ScutError(f"{where} has unknown key(s) {unknown}; known: {list(DEPENDENCY_KEYS)}")
    if not any(k in dcfg for k in ("git", "file", "command")):
        raise ScutError(f"{where} needs at least one of `git`, `file` or `command`")
    if "expect" in dcfg and "git" not in dcfg:
        raise ScutError(f"{where}.expect pins a commit, so it needs `git` (the work tree)")
    for key in ("git", "file", "expect"):
        if key in dcfg and not (isinstance(dcfg[key], str) and dcfg[key]):
            raise ScutError(f"{where}.{key} must be a non-empty string")
    command = dcfg.get("command")
    if command is not None and not (
        isinstance(command, list) and command and all(isinstance(t, str) for t in command)
    ):
        raise ScutError(
            f"{where}.command must be a non-empty list of tokens, not a string — "
            f"scut never runs anything through a shell"
        )
    return DependencySpec(
        git=dcfg.get("git"),
        file=dcfg.get("file"),
        command=list(command) if command is not None else None,
        expect=dcfg.get("expect"),
    )


def program_spec(pcfg: dict[str, Any]) -> ProgramSpec:
    """Normalise either schema into ``{command, parser, redirect, output_envs}``.

    The legacy form's command *is* a wrapper invocation, so it is passed
    through untouched and marked ``wrapped: False`` -- scut must not wrap an
    invocation that already wraps itself, or the events file gets written
    twice by two different wrappers.
    """
    if "command" in pcfg:
        return ProgramSpec(
            command=list(pcfg["command"]),
            parser=pcfg.get("parser"),
            redirect=bool(pcfg.get("redirect", True)),
            # Off by default: env.txt is a few KB per run, which is real
            # money across a six-thousand-task campaign, and most runs
            # never need it.  Turn it on for the campaign where "it worked
            # on my node and not on that one" is the question.
            output_envs=bool(pcfg.get("output_envs", False)),
            # Files the run must leave in its run dir to count as
            # `produced`; checked by the wrapper after exit.
            products=list(pcfg.get("products", [])),
            wrapped=True,
        )
    return ProgramSpec(
        command=[pcfg["binary"], *list(pcfg.get("arguments", []))],
        parser=None,
        redirect=False,
        output_envs=False,
        products=[],
        wrapped=False,
    )


class Refusal(Exception):  # noqa: N818 -- a refusal is not an error; see docstring
    """A request scut will not carry out, with what to do instead.

    Separate from `ScutError` so that ``--json`` callers get the remedy as a
    field instead of having to scrape it from a log line.
    """

    def __init__(self, message: str, remedy: str | None = None):
        super().__init__(message)
        self.message, self.remedy = message, remedy
