"""Prompting for missing ``${name}`` values, and remembering only those.

The danger being guarded against is a store that quietly answers for you with
a value that is no longer true, so most of these pin *when* a stored value is
used, overridden, or announced -- not just that the round trip works.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from scut import cli, variables

CONFIG = """
experiment_root = "${root}/experiments"

[input.set_a]
arguments = ["std", "path|${data}/**/*.dzn"]

[program.alpha]
command = ["echo", "${greeting}"]

[slurm]
experiment_name = "t"
partition = "p"
account = "a"

[resource_limits]
time_limit_minutes = 1
cpus = 1
mem_per_cpu = 100
"""


@pytest.fixture
def project(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "i1.dzn").write_text("x")
    cfg = tmp_path / "sweep.toml"
    cfg.write_text(CONFIG)
    return tmp_path, cfg


class Answers:
    """Stands in for input(): hands out canned answers and records the prompts."""

    def __init__(self, monkeypatch, *answers):
        self.answers, self.prompts = list(answers), []
        monkeypatch.setattr(variables, "interactive_available", lambda: True)
        monkeypatch.setattr("builtins.input", self)

    def __call__(self, prompt=""):
        self.prompts.append(prompt)
        if not self.answers:
            raise AssertionError(f"unexpected prompt {prompt!r}")
        return self.answers.pop(0)


def build(cfg: Path, *extra) -> dict:
    assert cli.main(["build", str(cfg), *extra]) == 0
    root = cfg.parent / "experiments" / "latest" / "tasks.json"
    return json.loads(root.read_text())


def stored(cfg: Path) -> dict:
    return variables.load_stored(cfg)


def test_emphasise_marks_only_that_name():
    line = '$data ${data}/x ${database} $$data ${datum}'
    assert variables.emphasise(line, "data", "<", ">") == \
        '<$data> <${data}>/x ${database} $$data ${datum}'


def test_prompt_is_bold_on_a_terminal(project, monkeypatch):
    tmp, cfg = project
    monkeypatch.setattr(variables, "style_enabled", lambda: True)
    ans = Answers(monkeypatch, str(tmp / "data"), "hello")
    build(cfg, f"-Droot={tmp}")
    # The \001..\002 fences around the codes are readline's, never printed.
    prompt = ans.prompts[0].replace("\001", "").replace("\002", "")
    b, r = variables.BOLD, variables.RESET
    assert prompt.startswith(f"{b}${{data}}{r}  (sweep.toml:5: ")
    assert f'"path|{b}${{data}}{r}/**/*.dzn"' in prompt


def test_prompts_in_file_order_and_stores_only_typed_values(project, monkeypatch):
    tmp, cfg = project
    ans = Answers(monkeypatch, str(tmp / "data"), "hello")
    data = build(cfg, f"-Droot={tmp}")

    assert [p.split("}")[0] for p in ans.prompts] == ["${data", "${greeting"]
    assert "sweep.toml:5" in ans.prompts[0], "the prompt says where the name is used"
    assert data["variable_sources"] == {"root": "define", "data": "prompt",
                                        "greeting": "prompt"}
    assert stored(cfg) == {"data": str(tmp / "data"), "greeting": "hello"}, \
        "a -D value must never be written to the store"


def test_stored_values_are_reused_and_announced(project, monkeypatch, capsys):
    tmp, cfg = project
    Answers(monkeypatch, str(tmp / "data"), "hello")
    build(cfg, f"-Droot={tmp}")

    Answers(monkeypatch)                     # any prompt now is a failure
    data = build(cfg, f"-Droot={tmp}")
    assert data["variable_sources"]["data"] == "stored"
    assert data["tasks"][0]["command"][:2] == ["echo", "hello"]
    err = capsys.readouterr().err
    assert "using stored data=" in err and "using stored greeting=hello" in err


def test_define_beats_stored_and_is_not_written(project, monkeypatch):
    tmp, cfg = project
    Answers(monkeypatch, str(tmp / "data"), "hello")
    build(cfg, f"-Droot={tmp}")

    Answers(monkeypatch)
    data = build(cfg, f"-Droot={tmp}", "-Dgreeting=bonjour")
    assert data["tasks"][0]["command"][1] == "bonjour"
    assert data["variable_sources"]["greeting"] == "define"
    assert stored(cfg)["greeting"] == "hello"


def test_reprompt_and_forget_ask_again_and_overwrite(project, monkeypatch):
    tmp, cfg = project
    Answers(monkeypatch, str(tmp / "data"), "hello")
    build(cfg, f"-Droot={tmp}")

    ans = Answers(monkeypatch, "hi")
    build(cfg, f"-Droot={tmp}", "--forget", "greeting")
    assert len(ans.prompts) == 1 and stored(cfg)["greeting"] == "hi"

    ans = Answers(monkeypatch, str(tmp / "data"), "hey")
    build(cfg, f"-Droot={tmp}", "--reprompt")
    assert len(ans.prompts) == 2 and stored(cfg)["greeting"] == "hey"


def test_stale_absolute_path_warns(project, monkeypatch, capsys):
    tmp, cfg = project
    variables.save_stored(cfg, {"greeting": "/no/such/place", "data": str(tmp / "data")})
    build(cfg, f"-Droot={tmp}")
    err = capsys.readouterr().err
    assert "WARNING" in err and "greeting=/no/such/place" in err
    assert "data=" in err and err.count("does not exist") == 1, \
        "only the non-resolving absolute path warns"


def test_empty_answer_is_asked_again(project, monkeypatch):
    tmp, cfg = project
    ans = Answers(monkeypatch, str(tmp / "data"), "", "  ", "hello")
    build(cfg, f"-Droot={tmp}")
    assert len(ans.prompts) == 4 and stored(cfg)["greeting"] == "hello"


def test_a_failed_build_stores_nothing(project, monkeypatch):
    tmp, cfg = project
    Answers(monkeypatch, str(tmp / "empty-glob"), "hello")    # 0 tasks -> die
    with pytest.raises(SystemExit):
        cli.main(["build", str(cfg), f"-Droot={tmp}"])
    assert stored(cfg) == {}


def test_eof_at_prompt_aborts_and_stores_nothing(project, monkeypatch):
    tmp, cfg = project
    monkeypatch.setattr(variables, "interactive_available", lambda: True)

    def eof(prompt=""):
        raise EOFError
    monkeypatch.setattr("builtins.input", eof)
    with pytest.raises(SystemExit):
        cli.main(["build", str(cfg), f"-Droot={tmp}"])
    assert stored(cfg) == {}


def test_without_a_terminal_the_error_names_every_missing_variable(project, capsys):
    tmp, cfg = project                       # pytest's stdin is not a TTY
    with pytest.raises(SystemExit):
        cli.main(["build", str(cfg), f"-Droot={tmp}"])
    err = capsys.readouterr().err
    assert "${data}" in err and "${greeting}" in err and "-Dgreeting=..." in err


def test_no_input_never_prompts(project, monkeypatch):
    tmp, cfg = project
    Answers(monkeypatch)
    with pytest.raises(SystemExit):
        cli.main(["build", str(cfg), f"-Droot={tmp}", "--no-input"])


def test_existing_relative_path_is_stored_absolute(project, monkeypatch):
    tmp, cfg = project
    monkeypatch.chdir(tmp)
    Answers(monkeypatch, "data", "not-a-path")
    build(cfg, f"-Droot={tmp}")
    assert stored(cfg) == {"data": str(tmp / "data"), "greeting": "not-a-path"}


def test_two_configs_in_one_directory_do_not_share_values(project, monkeypatch):
    tmp, cfg = project
    Answers(monkeypatch, str(tmp / "data"), "hello")
    build(cfg, f"-Droot={tmp}")

    other = tmp / "other.toml"
    other.write_text(CONFIG.replace("${root}/experiments", "${root}/exp2"))
    ans = Answers(monkeypatch, str(tmp / "data"), "salut")
    assert cli.main(["build", str(other), f"-Droot={tmp}"]) == 0
    assert len(ans.prompts) == 2
    assert stored(cfg)["greeting"] == "hello" and stored(other)["greeting"] == "salut"


def test_store_ignores_itself_in_git(project, monkeypatch):
    tmp, cfg = project
    subprocess.run(["git", "init", "-q", str(tmp)], check=True)
    Answers(monkeypatch, str(tmp / "data"), "hello")
    build(cfg, f"-Droot={tmp}")
    store = variables.store_path(cfg)
    assert store.exists()
    r = subprocess.run(["git", "-C", str(tmp), "check-ignore", "-q", str(store)])
    assert r.returncode == 0, ".scut/variables.toml must be gitignored"


def test_values_needing_escapes_round_trip(project):
    _, cfg = project
    tricky = {"a": 'quote " and \\ backslash', "b": "ünï\tcode"}
    variables.save_stored(cfg, tricky)
    assert stored(cfg) == tricky


def test_a_value_for_a_factor_is_refused(project, monkeypatch):
    """A factor the line-based scan misses must not be prompted, stored, and
    then silently substituted for every level."""
    tmp, cfg = project
    # A top-level dotted key: valid TOML, invisible to the `[factors]` scan.
    cfg.write_text("factors.seed = [1, 2]\n"
                   + CONFIG.replace('"${greeting}"', '"${seed}"'))
    Answers(monkeypatch, str(tmp / "data"), "7")
    with pytest.raises(SystemExit):
        cli.main(["build", str(cfg), f"-Droot={tmp}"])
    assert stored(cfg) == {}


def test_completion_keeps_slashes_and_marks_directories(tmp_path):
    (tmp_path / "inputs" / "setA").mkdir(parents=True)
    (tmp_path / "inputs" / "setB.txt").write_text("")
    got = variables.complete_path(f"{tmp_path}/inputs/se")
    assert got == [f"{tmp_path}/inputs/setA/", f"{tmp_path}/inputs/setB.txt"]


def test_completion_preserves_a_typed_tilde(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "proj").mkdir()
    assert variables.complete_path("~/pr") == ["~/proj/"]
