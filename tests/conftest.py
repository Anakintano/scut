"""Shared test setup."""

from __future__ import annotations

import pytest

from scut import host


@pytest.fixture(autouse=True)
def own_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test runs as if on a machine without Slurm, wherever it really
    runs, so the local-run tests pass on a cluster's login node too.  A test
    of the Slurm side patches `host.has_slurm` back to True itself."""
    monkeypatch.setattr(host, "has_slurm", lambda: False)
