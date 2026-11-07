"""agent-help: the onboarding page, its chapters, the skill, and the briefing (#43).

The size limits are constants here on purpose: raising one is a reviewed change,
not drift.  Bytes are checked as well as lines because harnesses cut by
characters.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from scut import agent_help, briefing, cli
from scut.config import Refusal

ONBOARDING_MAX_LINES, ONBOARDING_MAX_BYTES = 80, 5_000
CHAPTER_MAX_LINES, CHAPTER_MAX_BYTES = 150, 8_000
BRIEFING_MAX_LINES = 40

SRC = Path(agent_help.__file__).parents[1]


def test_the_onboarding_page_fits_its_budget():
    page = agent_help.onboarding()
    assert len(page.splitlines()) <= ONBOARDING_MAX_LINES
    assert len(page.encode()) <= ONBOARDING_MAX_BYTES


@pytest.mark.parametrize("chapter", agent_help.chapters(), ids=lambda c: c.id)
def test_each_chapter_fits_its_budget(chapter):
    assert len(chapter.body.splitlines()) <= CHAPTER_MAX_LINES
    assert len(chapter.body.encode()) <= CHAPTER_MAX_BYTES


def test_the_index_names_every_chapter_once_and_nothing_else():
    named = re.findall(r"scut agent-help (\w+)", agent_help.index_text())
    assert sorted(named) == sorted(c.id for c in agent_help.chapters())
    assert len(named) == len(set(named))


def test_all_is_the_onboarding_page_and_every_chapter():
    assert agent_help.text() == agent_help.onboarding() + "".join(
        "\n" + c.body for c in agent_help.chapters()
    )


def test_every_chapter_scut_mentions_exists():
    """Chapters, remedies and messages may point at `scut agent-help <x>`; every
    such x must be a chapter (or the briefing)."""
    ids = {c.id for c in agent_help.chapters()} | {"brief"}
    texts = [p.read_text() for p in SRC.rglob("*.py")] + [agent_help.text()]
    mentioned = {m for t in texts for m in re.findall(r"scut agent-help (?!--)([a-z]+)", t)}
    assert mentioned <= ids, f"no such chapter: {sorted(mentioned - ids)}"


def test_a_chapter_is_printed_alone(capsys):
    assert cli.main(["agent-help", "halts", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["chapter"] == "halts"
    assert out["text"] == agent_help.chapter("halts").body


def test_an_unknown_chapter_is_refused_with_the_index():
    with pytest.raises(Refusal, match="no agent-help chapter"):
        agent_help.chapter("nope")


def test_the_skill_lists_the_chapters_by_situation(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    text = agent_help.install_skill().read_text()
    for c in agent_help.chapters():
        assert f"{c.situation}" in text
        assert c.command in text


# --------------------------------------------------------------------------
# The briefing
# --------------------------------------------------------------------------

CONFIG = """\
experiment_root = "${{root}}/experiments"

[input.cases]
arguments = ["x", "path|${{root}}/inputs/*.txt"]

[factors]
seed = [1, 2]

[program.{name}]
command = ["true", "${{seed}}"]

[dependency.self]
file = "${{root}}/inputs/a.txt"

[slurm]
experiment_name = "{name}"
partition = "p"
account = "a"

[resource_limits]
time_limit_minutes = 1
cpus = 1
mem_per_cpu = 100
"""


def checkout(tmp_path: Path, n: int) -> Path:
    root = tmp_path / "project"
    (root / "inputs").mkdir(parents=True)
    (root / "inputs" / "a.txt").write_text("x")
    (root / "pyproject.toml").write_text('[project]\nname = "not-a-config"\n')
    for i in range(n):
        (root / f"c{i}.toml").write_text(CONFIG.format(name=f"p{i}"))
    return root


def test_the_briefing_lists_configs_and_the_campaigns_built_from_them(tmp_path, monkeypatch):
    root = checkout(tmp_path, 1)
    monkeypatch.chdir(root)
    found = briefing.brief(root)
    assert [c.path for c in found.configs] == ["c0.toml"], "pyproject.toml is not a config"
    (c,) = found.configs
    assert (c.inputs, c.programs, c.factors) == (["cases"], ["p0"], {"seed": 2})
    assert c.missing == ["root"]
    assert c.dependencies == ["self"]
    assert found.campaigns == []

    assert cli.main(["build", "c0.toml", f"-Droot={root}", "--no-input"]) == 0
    found = briefing.brief(root)
    (campaign,) = found.campaigns
    assert campaign.counts == {"pending": 2}
    assert not campaign.halted


def test_the_briefing_is_part_of_agent_help_and_can_be_left_out(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(checkout(tmp_path, 1))
    assert cli.main(["agent-help"]) == 0
    assert "## This checkout:" in capsys.readouterr().out
    assert cli.main(["agent-help", "--no-brief"]) == 0
    assert "## This checkout:" not in capsys.readouterr().out


def test_a_large_project_still_briefs_in_a_screen(tmp_path, monkeypatch):
    root = checkout(tmp_path, 25)
    monkeypatch.chdir(root)
    for i in range(15):
        assert cli.main(["build", f"c{i}.toml", f"-Droot={root}", "--no-input"]) == 0
    text = briefing.brief(root).text()
    assert len(text.splitlines()) <= BRIEFING_MAX_LINES, text
    assert "and 15 more" in text  # configs
    assert "and 5 more" in text  # campaigns
    full = briefing.brief(root, show_all=True).text()
    assert "more" not in full
    assert full.count(".toml:") == 25


def test_a_campaign_deleted_here_drops_out_of_the_briefing(tmp_path, monkeypatch):
    import shutil

    root = checkout(tmp_path, 1)
    monkeypatch.chdir(root)
    assert cli.main(["build", "c0.toml", f"-Droot={root}", "--no-input"]) == 0
    shutil.rmtree(root / "experiments")
    assert briefing.brief(root).campaigns == []
