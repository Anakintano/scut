"""Golden test: the extraction must not have changed what gets run.

scut was extracted from a working four-script harness that had already produced
published results.  The risk of an extraction is not that it crashes -- it is
that it quietly runs something slightly different, and nobody notices until a
campaign disagrees with an earlier one.

So: build the *real* config that harness ran (`ablation-first-cons.toml`, six
programs over two input globs) and assert the task set matches, field by field,
what the old `build-tasks.py` produced.  The expected values below are the old
script's own output shape, recorded here rather than recomputed.

The config is a *frozen copy* in `tests/fixtures/`, taken just before the
sibling project migrated its own configs to the current `command =` schema.
Reading the live file would have made this test track whatever that project
does next, rather than pin what the old harness actually ran.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scut import cli

LEGACY_CONFIG = Path(__file__).parent / "fixtures" / "ablation-first-cons.legacy.toml"

LEGACY_PROGRAMS = [
    "max-clique",
    "max-two-machine",
    "naive-continuous",
    "in-out-stabilized",
    "in-out",
]


pytestmark = pytest.mark.skipif(
    not LEGACY_CONFIG.exists(), reason=f"{LEGACY_CONFIG} not present (frozen fixture missing)"
)


@pytest.fixture(scope="module")
def legacy_tasks(tmp_path_factory):
    """Build the legacy config, with the input globs pointed at a fixture tree.

    The real dzn corpora are not in this repo, so the globs are redirected --
    the *shape* of the expansion is what is under test, not the corpus.
    """
    tmp = tmp_path_factory.mktemp("golden")
    for rel in ("rcpsp_max/a.dzn", "rcpsp_max/b.dzn", "rcpsp/c.dzn"):
        p = tmp / "data" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")

    cfg = tmp / "ablation.toml"
    cfg.write_text(LEGACY_CONFIG.read_text())

    assert (
        cli.main(
            [
                "build",
                str(cfg),
                f"-Dworkspace={tmp}",
                f"-Dproject_dir={Path.home()}/Documents/cumulative-lifting",
                f"-Drcpsp_max={tmp}/data/rcpsp_max",
                f"-Drcpsp={tmp}/data/rcpsp",
            ]
        )
        == 0
    )
    return json.loads((tmp / "experiments" / "latest" / "tasks.json").read_text())


def test_legacy_config_still_parses(legacy_tasks):
    """The legacy `binary`/`arguments` schema is still read."""
    assert legacy_tasks["tasks"], "no tasks expanded"


def test_task_count_and_block_size(legacy_tasks):
    """5 programs x 3 inputs, and the block size the old script called
    `programs_per_instance`."""
    assert legacy_tasks["variants_per_instance"] == len(LEGACY_PROGRAMS)
    assert len(legacy_tasks["tasks"]) == len(LEGACY_PROGRAMS) * 3


def test_ordering_matches_the_old_script(legacy_tasks):
    """Instance-major, program-minor -- the property the old script's longest
    comment exists to protect."""
    programs = [t["program"] for t in legacy_tasks["tasks"]]
    assert programs == LEGACY_PROGRAMS * 3


def test_ids_and_run_dirs_match_the_old_layout(legacy_tasks):
    """With no [factors], the variant slug is empty, so ids and run dirs keep
    the old `<program>/<input>/<name>` shape exactly."""
    ids = [t["id"] for t in legacy_tasks["tasks"]]
    assert "max-clique/rcpsp-max/a" in ids
    assert "in-out/rcpsp/c" in ids
    for t in legacy_tasks["tasks"]:
        assert t["run_dir"].endswith(t["id"]), (
            f"run_dir {t['run_dir']} no longer mirrors id {t['id']}"
        )


def test_legacy_commands_are_passed_through_unwrapped(legacy_tasks):
    """The legacy config's command *is* a `runwrap.py run ...` invocation.

    scut must not wrap it a second time: two wrappers would write the events
    file twice, from two Contexts, and the second would look like a rerun.
    """
    from scut import tasks as tasks_mod

    t = legacy_tasks["tasks"][0]
    assert t["wrapped"] is False
    argv = tasks_mod.task_argv(t, legacy_tasks)
    assert argv[0].endswith("runwrap.py"), argv[0]
    assert argv[1] == "run"
    assert argv[-2:] == [t["kind"], t["file"]], "the old contract appends the input's kind and path"


def test_a_config_without_dependencies_records_none(legacy_tasks):
    """`dependencies` is additive: a config that declares none builds a file without
    the key, as before it existed, and such a file is not checked at submit."""
    assert "dependencies" not in legacy_tasks
