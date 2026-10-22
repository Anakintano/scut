"""Asking at the terminal for the ``${name}`` values a build is missing.

`ask` is what ``scut build`` hands `scut.config.load` as its `ask` callback;
the config side knows only that something may be able to supply the missing
values, not that it is a prompt.  What gets stored, and how a typed value is
normalised first, is `scut.variables`.
"""

from __future__ import annotations

import glob
import os
import string
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Literal, Self

from scut.config import CannotAsk, ScutError
from scut.variables import normalise


def available() -> bool:
    """Both ends must be a terminal: a prompt nobody can see hangs a batch job."""
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


BOLD, RESET = "\033[1m", "\033[0m"


def style_enabled() -> bool:
    """Bold only on a real terminal, and not if the user opted out of styling."""
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    try:
        return sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def emphasise(line: str, name: str, on: str, off: str) -> str:
    """`line` with every ``${name}``/``$name`` wrapped in `on`/`off`.

    Uses `string.Template`'s own pattern, so ``$$name`` (a literal dollar) and
    other names that merely start with `name` are left alone.
    """
    out, last = [], 0
    for m in string.Template.pattern.finditer(line):
        if (m.group("named") or m.group("braced")) == name:
            out += [line[last : m.start()], on, m.group(0), off]
            last = m.end()
    return "".join(out) + line[last:]


def ask(
    names: list[str],
    context: dict[str, tuple[str, str]],
    *,
    input_fn: Callable[[str], str] | None = None,
) -> dict[str, str]:
    """Ask for each name in turn.  `context` maps a name to (``file:line``,
    the text of that line), to show where it is used."""
    if input_fn is None and not available():
        raise CannotAsk("not prompting: stdin/stdout is not a terminal")
    values: dict[str, str] = {}
    with _PathCompletion(enabled=input_fn is None) as completion:
        read = input_fn or input
        on, off = ("", "")
        if style_enabled():
            on, off = BOLD, RESET
            if completion.rl is not None:
                # readline (GNU or libedit) counts escape bytes as printed columns
                # unless fenced in \001..\002, and then misplaces the cursor.
                on, off = f"\001{on}\002", f"\001{off}\002"
        for name in names:
            hint = ""
            if name in context:
                where, line = context[name]
                hint = f"  ({where}: {emphasise(line, name, on, off)})"
            while True:
                try:
                    raw = read(f"{on}${{{name}}}{off}{hint}: ").strip()
                except (EOFError, KeyboardInterrupt):
                    print(file=sys.stderr)
                    raise ScutError("aborted at the prompt; nothing was stored") from None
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
    # Strings, not Path: Path("") is "." and Path("a/") drops the "/", and
    # completion must keep the user's spelling of both.
    expanded = os.path.expanduser(text)  # noqa: PTH111 -- see above
    out = []
    for match in sorted(glob.glob(glob.escape(expanded) + "*")):  # noqa: PTH207 -- see above
        shown = text + match[len(expanded) :] if expanded != text else match
        out.append(shown + "/" if Path(match).is_dir() else shown)
    return out


class _PathCompletion:
    """Tab-complete paths for the duration of the prompts, then restore readline."""

    def __init__(self, enabled: bool) -> None:
        self.rl: ModuleType | None = None
        if not enabled:
            return
        try:
            import readline
        except ImportError:  # Windows, some minimal builds: prompts still work
            return
        self.rl = readline

    def __enter__(self) -> Self:
        rl = self.rl
        if rl is None:
            return self
        self.saved = (rl.get_completer(), rl.get_completer_delims())
        cache: list[str] = []

        def completer(text: str, state: int) -> str | None:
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

    def __exit__(self, *exc: object) -> Literal[False]:
        if self.rl is not None:
            self.rl.set_completer(self.saved[0])
            self.rl.set_completer_delims(self.saved[1])
        return False
