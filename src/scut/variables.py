"""``${name}`` values that were typed at a prompt, and the prompt itself.

Resolution order for every variable a config references, per build::

    -D  ->  stored (typed at an earlier prompt)  ->  prompt (TTY only)  ->  error

Only *typed* values are stored.  A ``-D`` is an explicit, per-invocation
override; writing it back would turn a one-off into a default nobody chose.

The store is ``<config dir>/.scut/variables.toml``, one table per config file,
so two configs in one directory that both say ``${data}`` cannot pick up each
other's meaning of it.  ``.scut/`` gitignores itself (a ``.gitignore`` holding
``*``, as ``.pytest_cache`` does): the values are machine-specific paths and
must never reach the repository, and the user's own ``.gitignore`` is not ours
to edit.

The danger of a store is that it stops asking.  A dataset moves, a checkout is
cloned elsewhere, and a remembered path quietly feeds the wrong thing into a
six-thousand-task array.  So every recollected value is logged, an absolute
path that no longer resolves is a warning, and ``tasks.json`` records where
each value came from.
"""
from __future__ import annotations

import glob
import json
import os
import sys
import tomllib
from pathlib import Path

from loguru import logger

from .config import die

STORE_DIR = ".scut"
STORE_FILE = "variables.toml"
HEADER = ("# Written by scut: values you typed at a `scut build` prompt.\n"
          "# -D overrides these; `scut build --reprompt` asks again.\n")


def store_path(config_path: Path) -> Path:
    return Path(config_path).resolve().parent / STORE_DIR / STORE_FILE


def _store_key(config_path: Path) -> str:
    return Path(config_path).name


def _read_all(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as e:
        die(f"{path} is not valid TOML ({e}) — fix or delete it")


def load_stored(config_path: Path) -> dict[str, str]:
    return dict(_read_all(store_path(config_path)).get(_store_key(config_path), {}))


def save_stored(config_path: Path, new_values: dict[str, str]) -> None:
    """Merge `new_values` into this config's table.  Atomic, self-gitignoring."""
    if not new_values:
        return
    path = store_path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ignore = path.parent / ".gitignore"
    if not ignore.exists():
        ignore.write_text("# Created by scut: machine-specific values, never commit.\n*\n")

    everything = _read_all(path)
    everything.setdefault(_store_key(config_path), {}).update(new_values)

    # Flat string tables only, so a tiny emitter is enough.  json.dumps of a str
    # is a valid TOML basic string (same escapes), keys included.
    lines = [HEADER]
    for table in sorted(everything):
        lines.append(f"\n[{json.dumps(table)}]\n")
        for key in sorted(everything[table]):
            lines.append(f"{json.dumps(key)} = {json.dumps(str(everything[table][key]))}\n")
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(lines), encoding="utf-8")
    tmp.replace(path)
    logger.info(f"remembered {', '.join(sorted(new_values))} in {path}")


def check_recollected(name: str, value: str, source: Path) -> None:
    logger.info(f"using stored {name}={value}  (from {source})")
    expanded = os.path.expanduser(value)
    if os.path.isabs(expanded) and not os.path.exists(expanded):
        logger.warning(f"stored {name}={value} is an absolute path that does not exist — "
                       f"stale? override with -D{name}=... or `--reprompt`")


# --------------------------------------------------------------------------
# prompting
# --------------------------------------------------------------------------

def interactive_available() -> bool:
    """Both ends must be a terminal: a prompt nobody can see hangs a batch job."""
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def normalise(value: str) -> str:
    """``~`` expanded; an existing relative path made absolute, so the stored
    value survives a build from a different working directory."""
    expanded = os.path.expanduser(value)
    if os.path.exists(expanded):
        return str(Path(expanded).resolve())
    return value


def prompt_for(names: list[str], context: dict[str, str], *, input_fn=None) -> dict[str, str]:
    """Ask for each name in turn.  `context` maps a name to where it is used."""
    values: dict[str, str] = {}
    with _path_completion(enabled=input_fn is None):
        ask = input_fn or input
        for name in names:
            hint = f"  ({context[name]})" if name in context else ""
            while True:
                try:
                    raw = ask(f"${{{name}}}{hint}: ").strip()
                except (EOFError, KeyboardInterrupt):
                    print(file=sys.stderr)
                    die("aborted at the prompt; nothing was stored")
                if raw:
                    break
                print(f"  ${{{name}}} cannot be empty", file=sys.stderr)
            value = normalise(raw)
            if value != raw:
                print(f"  -> {value}", file=sys.stderr)
            values[name] = value
    return values


def complete_path(text: str) -> list[str]:
    """Filesystem candidates for `text`, directories with a trailing ``/``.

    `text` is returned with its own spelling of the prefix (``~`` included),
    so readline's replacement of the word stays consistent with what was typed.
    """
    expanded = os.path.expanduser(text)
    out = []
    for match in sorted(glob.glob(glob.escape(expanded) + "*")):
        shown = text + match[len(expanded):] if expanded != text else match
        out.append(shown + "/" if os.path.isdir(match) else shown)
    return out


class _path_completion:
    """Tab-complete paths for the duration of the prompts, then restore readline."""

    def __init__(self, enabled: bool):
        self.rl = None
        if not enabled:
            return
        try:
            import readline
        except ImportError:          # Windows, some minimal builds: prompts still work
            return
        self.rl = readline

    def __enter__(self):
        rl = self.rl
        if rl is None:
            return self
        self.saved = (rl.get_completer(), rl.get_completer_delims())
        cache: list[str] = []

        def completer(text, state):
            if state == 0:
                cache[:] = complete_path(text)
            return cache[state] if state < len(cache) else None

        rl.set_completer(completer)
        # The default delimiters include / - ~ = : completion would restart at
        # every path separator.  Only whitespace separates words here.
        rl.set_completer_delims(" \t\n")
        if "libedit" in (rl.__doc__ or ""):
            rl.parse_and_bind("bind ^I rl_complete")
        else:
            rl.parse_and_bind("tab: complete")
        return self

    def __exit__(self, *exc):
        if self.rl is not None:
            self.rl.set_completer(self.saved[0])
            self.rl.set_completer_delims(self.saved[1])
        return False
