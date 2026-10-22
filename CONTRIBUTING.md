# Contributing to scut

Setting up a checkout is in the README's [Development](README.md#development)
section; agents start from [AGENTS.md](AGENTS.md).

## Versions and releases

The version is derived from git by [hatch-vcs](https://pypi.org/project/hatch-vcs/);
it is not written down anywhere in the tree, and a test fails if it is.

- **A release is an annotated tag on `master`**, and nothing else changes:
  `git tag -a v0.3.0 -m "…" && git push origin v0.3.0`.
- Tags use the `v` prefix and plain `MAJOR.MINOR.PATCH`.
- Feature branches never tag and never bump anything. They get a distinct
  version automatically, e.g. `0.2.1.dev4+g788bee4a0` (4 commits past `v0.2.0`),
  with a `.d<YYYYMMDD>` suffix if built from uncommitted changes.

An editable checkout (`uv sync`, then `uv run scut`) fixes `scut.__version__`
when it was last synced, so it goes stale as you commit. `scut build`
therefore also records `scut_source` (`git describe` of the checkout) in
`tasks.json`, and `scut plan` prints it.

## Checks

One command runs everything CI runs:

```bash
scripts/check        # uv lock --check, ruff format/check, mypy, pytest + coverage
prek install         # once per clone: the fast parts on every commit
```

The tools decide style and catch the mechanical mistakes, so review can be
about behaviour. The rules they enforce:

- **A suppression names its rule and its reason**:
  `# noqa: DTZ005 -- display-only timestamp, local time intended`.
  A bare `# noqa` or `# type: ignore` fails the build (ruff `PGH`, `RUF100`;
  mypy `ignore-without-code` and `warn_unused_ignores`). A config-level ignore
  in `pyproject.toml` gets a comment saying why.
- **`wrap.py` and the stock parsers are stdlib-only and run on Python 3.9.**
  They run under the compute node's own `python3`, not scut's environment
  (see `wrap.py`'s docstring). `tests/test_toolchain.py` rejects a third-party
  import, ruff keeps their syntax at 3.9, and `tests/test_wrap_floor.py` runs
  them under a real 3.9 (`uv python install 3.9` to run it locally).
- **mypy is strict** over `src/scut`. Tests are type-checked but need not be
  annotated. On-disk records are `TypedDict`s in `scut/model.py`; a new
  `tasks.json` field is `NotRequired`, so older files stay readable.
- **The coverage floor (`fail_under`) only goes up.**
- **Tests run as if on a machine without Slurm** (`tests/conftest.py` pins
  `scut.host.has_slurm`), so the suite behaves the same on a login node. A test
  of the Slurm side patches it back itself.
- A new test module goes into the `[[tool.mypy.overrides]]` list in
  `pyproject.toml` (mypy cannot glob top-level module names).
- `ruff format` was applied to the whole tree in one commit; run
  `git config blame.ignoreRevsFile .git-blame-ignore-revs` once so `git blame`
  looks through it.
