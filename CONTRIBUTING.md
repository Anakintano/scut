# Contributing to scut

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
