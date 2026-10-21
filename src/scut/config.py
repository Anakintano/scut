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
"""
from __future__ import annotations

import string
import sys
import tomllib
from pathlib import Path
from typing import NoReturn

from loguru import logger


def die(message) -> NoReturn:
    logger.error(message)
    sys.exit(1)


def parse_defines(raw_defines: list[str]) -> dict:
    variables = {}
    for item in raw_defines:
        if "=" not in item:
            die(f"-D{item!r} is not in KEY=VALUE form")
        key, _, value = item.partition("=")
        if not value:
            die(f"-D{key} was given an empty value — "
                f"if this came from an unset shell variable, that's the bug to fix")
        variables[key] = value
        logger.debug(f"-D{key}={value}")
    return variables


def substitute(raw_toml: str, variables: dict, config_path) -> str:
    """Resolve ``${name}`` against `variables`.

    ``${name}`` rather than ``{name}`` specifically to avoid colliding with
    TOML's own inline-table syntax.  Factor placeholders are *not* resolved
    here -- they are resolved per task, after the product is expanded, so they
    are left alone by pre-seeding them as literals.
    """
    template = string.Template(raw_toml)
    referenced = {m.group("named") or m.group("braced")
                  for m in template.pattern.finditer(raw_toml)
                  if m.group("named") or m.group("braced")}

    # Per-task placeholders are legitimate ${...} that must survive this pass
    # intact: they are resolved once per task, after the product is expanded.
    # Factor names, plus the built-ins every task carries.
    deferred = _declared_factor_names(raw_toml) + list(TASK_PLACEHOLDERS)
    passthrough = {f: f"${{{f}}}" for f in deferred}

    unused = set(variables) - referenced
    if unused:
        logger.warning(f"-D value(s) {sorted(unused)} were supplied but never "
                       f"referenced in {config_path} — check for a typo'd placeholder name")

    try:
        return template.substitute(**{**passthrough, **variables})
    except KeyError as e:
        missing = e.args[0]
        die(f"{config_path} references ${{{missing}}}, but no -D{missing}=... was "
            f"supplied, no [factors] entry declares it, and it is not one of "
            f"the per-task placeholders {TASK_PLACEHOLDERS}")


#: Resolved per task in `tasks.py`, not per config: the input file, its kind
#: (the first token of the [input] arguments) and its glob-relative run name.
TASK_PLACEHOLDERS = ("input", "kind", "name")


def _declared_factor_names(raw_toml: str) -> list[str]:
    """The keys of ``[factors]``, read before substitution.

    Chicken-and-egg: substitution must leave factor placeholders alone, but the
    factor names live in the document being substituted.  A line-level scan of
    the ``[factors]`` table is enough -- the keys are plain identifiers, and
    getting this wrong fails loudly at substitution rather than silently.
    """
    names, in_factors = [], False
    for line in raw_toml.splitlines():
        s = line.strip()
        if s.startswith("["):
            in_factors = s in ("[factors]", "[ factors ]")
            continue
        if in_factors and "=" in s and not s.startswith("#"):
            names.append(s.split("=", 1)[0].strip())
    return names


def load(config_path: Path, defines: list[str]) -> tuple[dict, dict]:
    """-> (config dict, the -D variables that produced it)."""
    variables = parse_defines(defines)
    raw = config_path.read_text()
    cfg = tomllib.loads(substitute(raw, variables, config_path))
    validate(cfg, config_path)
    return cfg, variables


REQUIRED_SECTIONS = ("experiment_root", "input", "program", "slurm", "resource_limits")


def validate(cfg: dict, config_path) -> None:
    for key in REQUIRED_SECTIONS:
        if key not in cfg:
            die(f"{config_path} has no {key!r} — required")

    for pname, pcfg in cfg["program"].items():
        legacy = "binary" in pcfg or "arguments" in pcfg
        current = "command" in pcfg
        if legacy and current:
            die(f"[program.{pname}] mixes the current schema (`command`) with the "
                f"legacy one (`binary`/`arguments`) — pick one")
        if not legacy and not current:
            die(f"[program.{pname}] has neither `command` nor `binary`/`arguments`")
        if current and not isinstance(pcfg["command"], list):
            die(f"[program.{pname}].command must be a list of tokens, not a string — "
                f"scut never runs anything through a shell")
        products = pcfg.get("products", [])
        if not isinstance(products, list) or not all(
                isinstance(p, str) and p and not Path(p).is_absolute()
                and ".." not in Path(p).parts for p in products):
            die(f"[program.{pname}].products must be a list of file names relative "
                f"to the run dir (no absolute paths, no `..`)")
        if legacy and products:
            die(f"[program.{pname}] declares `products` with the legacy schema; scut "
                f"does not run that wrapper, so it cannot check them — use `command`")
        if legacy:
            logger.warning(
                f"[program.{pname}] uses the legacy `binary`/`arguments` schema. "
                f"The current form is `command = [...]` plus an optional "
                f"`parser = \"...\"`; scut runs the wrapper itself.")

    for fname, levels in cfg.get("factors", {}).items():
        if not isinstance(levels, list) or not levels:
            die(f"[factors].{fname} must be a non-empty list of levels")


def program_spec(pcfg: dict) -> dict:
    """Normalise either schema into ``{command, parser, redirect, output_envs}``.

    The legacy form's command *is* a wrapper invocation, so it is passed
    through untouched and marked ``wrapped: False`` -- scut must not wrap an
    invocation that already wraps itself, or the events file gets written
    twice by two different wrappers.
    """
    if "command" in pcfg:
        return {"command": list(pcfg["command"]),
                "parser": pcfg.get("parser"),
                "redirect": bool(pcfg.get("redirect", True)),
                # Off by default: env.txt is a few KB per run, which is real
                # money across a six-thousand-task campaign, and most runs
                # never need it.  Turn it on for the campaign where "it worked
                # on my node and not on that one" is the question.
                "output_envs": bool(pcfg.get("output_envs", False)),
                # Files the run must leave in its run dir to count as
                # `produced`; checked by the wrapper after exit.
                "products": list(pcfg.get("products", [])),
                "wrapped": True}
    return {"command": [pcfg["binary"]] + list(pcfg.get("arguments", [])),
            "parser": None, "redirect": False, "output_envs": False,
            "products": [], "wrapped": False}


class Refusal(Exception):
    """A request scut will not carry out, with what to do instead.

    Raised rather than ``die``-d so that ``--json`` callers get the remedy as a
    field instead of having to scrape it from a log line.
    """

    def __init__(self, message: str, remedy: str | None = None):
        super().__init__(message)
        self.message, self.remedy = message, remedy
