"""Declared products, ``build --extend`` and ``scut collect``.

One test per acceptance test in the feature request, plus the edges they rest
on.  The runs are real, against ``tests/fixtures/products/prog.py``.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

from scut import cli, clock, products, wrap
from scut.submit import local

PROG = Path(__file__).parent / "fixtures" / "products" / "prog.py"
SRC = Path(__file__).parent.parent / "src"

HEAD = """
experiment_root = "${root}/experiments"

[input.cases]
arguments = ["case", "path|${root}/inputs/**/*.txt"]

[slurm]
experiment_name = "t"
partition = "p"
account = "a"

[resource_limits]
time_limit_minutes = 1
cpus = 1
mem_per_cpu = 100
"""


def program(name: str, mode: str, extra: str = "") -> str:
    return f"""
[program.{name}]
command = ["{sys.executable}", "{PROG}", "--mode", "{mode}", {extra}
           "--marker-dir", "${{root}}/markers", "${{input}}"]
products = ["out.txt"]
"""


def setup(tmp_path: Path, body: str, inputs=("a.txt", "b.txt")) -> Path:
    for rel in inputs:
        p = tmp_path / "inputs" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    cfg = tmp_path / "sweep.toml"
    cfg.write_text(HEAD + body)
    return cfg


def build(tmp_path: Path, cfg: Path, *extra: str) -> int:
    return cli.main(["build", str(cfg), f"-Droot={tmp_path}", *extra])


def tasks_json(tmp_path: Path) -> Path:
    return (tmp_path / "experiments" / "latest" / "tasks.json").resolve()


def tasks_of(path: Path) -> list[dict]:
    return json.loads(path.read_text())["tasks"]


def json_out(capsys, argv) -> tuple[int, dict]:
    capsys.readouterr()
    code = cli.main(argv)
    return code, json.loads(capsys.readouterr().out)


def markers(tmp_path: Path) -> list[str]:
    d = tmp_path / "markers"
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


# --------------------------------------------------------------------------
# 1. products
# --------------------------------------------------------------------------

def test_produced_is_decided_after_exit(tmp_path, capsys):
    cfg = setup(tmp_path, program("w", "write") + program("n", "nowrite")
                + program("h", "hang"), inputs=("a.txt",))
    assert build(tmp_path, cfg) == 0
    tasks = tasks_json(tmp_path)
    local.run_local(tasks, jobs=3, until=clock.now() + timedelta(seconds=3))

    by_prog = {t["program"]: t for t in tasks_of(tasks)}
    got = [(by_prog[p]["status"], by_prog[p].get("interrupted", False),
            by_prog[p]["produced"]) for p in ("w", "n", "h")]
    assert got == [("done", False, True), ("done", False, False),
                   ("pending", True, False)]
    # The killed one left its file, and still does not count.
    assert (Path(by_prog["h"]["run_dir"]) / "out.txt").exists()
    for t in by_prog.values():
        out = json.loads((Path(t["run_dir"]) / wrap.OUTCOME_FILE).read_text())
        assert set(out) >= {"exit_code", "signal", "products", "produced"}
    assert by_prog["w"]["products"] == ["out.txt"]

    _, status = json_out(capsys, ["status", str(tasks), "--json"])
    assert status["counts"] == {"done": 2, "pending": 1} and status["produced"] == 1


def test_wrapper_clears_a_stale_outcome_and_product(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / wrap.OUTCOME_FILE).write_text('{"produced": true}')
    (run_dir / "out.txt").write_text("from an earlier, killed run")
    code = wrap.main(["run", "--run-dir", str(run_dir), "--product", "out.txt",
                      "--", "true"])
    assert code == 0
    out = products.read_outcome(run_dir)
    assert out["produced"] is False and out["products"] == {"out.txt": None}
    assert not (run_dir / "out.txt").exists()


def test_empty_product_does_not_count(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    wrap.main(["run", "--run-dir", str(run_dir), "--product", "out.txt", "--",
               "touch", str(run_dir / "out.txt")])
    assert products.read_outcome(run_dir)["produced"] is False


def test_reconcile_settles_submitted_tasks_from_their_outcome(tmp_path):
    done, killed, queued = (tmp_path / n for n in ("done", "killed", "queued"))
    for d in (done, killed, queued):
        d.mkdir()
    (done / "out.txt").write_text("ok")
    wrap.write_outcome(done, 0, None, ["out.txt"])
    wrap.write_outcome(killed, 143, 15, ["out.txt"])
    data = {"tasks": [{"status": "submitted", "run_dir": str(d), "products": ["out.txt"]}
                      for d in (done, killed, queued)]}
    assert products.reconcile(data)
    got = [(t["status"], t.get("produced")) for t in data["tasks"]]
    assert got == [("done", True), ("failed", False), ("submitted", None)]


# --------------------------------------------------------------------------
# 2-3. extend
# --------------------------------------------------------------------------

def test_extend_appends_only_the_new_input(tmp_path, capsys):
    cfg = setup(tmp_path, program("w", "write"))
    assert build(tmp_path, cfg) == 0
    tasks = tasks_json(tmp_path)
    local.run_local(tasks)
    before = tasks_of(tasks)
    assert [t["status"] for t in before] == ["done", "done"]

    (tmp_path / "inputs" / "c.txt").write_text("x")
    code, out = json_out(capsys, ["build", str(cfg), f"-Droot={tmp_path}",
                                  "--extend", str(tasks), "--json"])
    assert code == 0 and out["added"] == 1 and out["total"] == 3
    after = tasks_of(tasks)
    assert after[:2] == before, "existing tasks must be untouched"
    assert after[2]["status"] == "pending" and after[2]["file"].endswith("c.txt")
    assert tasks_json(tmp_path) == tasks, "the campaign keeps its number"

    local.run_local(tasks)
    assert [m.split("+")[0] for m in markers(tmp_path)] == ["a", "b", "c"]
    assert [t["started_at"] for t in tasks_of(tasks)[:2]] == \
        [t["started_at"] for t in before]
    [entry] = json.loads(tasks.read_text())["extensions"]
    assert entry["added"] == 1 and entry["config_sha256"]


def test_extend_refuses_a_changed_command(tmp_path, capsys):
    cfg = setup(tmp_path, program("w", "write"))
    assert build(tmp_path, cfg) == 0
    tasks = tasks_json(tmp_path)
    cfg.write_text(HEAD + program("w", "nowrite"))
    code, out = json_out(capsys, ["build", str(cfg), f"-Droot={tmp_path}",
                                  "--extend", str(tasks), "--json"])
    assert code == 1 and set(out) == {"error", "remedy"}
    assert "command" in out["error"] and "w/cases/a" in out["error"]
    assert len(tasks_of(tasks)) == 2


def test_extend_refuses_new_arms_unless_allowed(tmp_path, capsys):
    cfg = setup(tmp_path, '[factors]\narm = ["x"]\n' + program("w", "write"))
    assert build(tmp_path, cfg) == 0
    tasks = tasks_json(tmp_path)
    cfg.write_text(HEAD + '[factors]\narm = ["x", "y"]\n' + program("w", "write"))
    argv = ["build", str(cfg), f"-Droot={tmp_path}", "--extend", str(tasks), "--json"]

    code, out = json_out(capsys, argv)
    assert code == 1 and set(out) == {"error", "remedy"}
    assert "new arms" in out["error"] and "--allow-new-arms" in out["remedy"]
    assert "extensions" not in json.loads(tasks.read_text())

    code, out = json_out(capsys, argv + ["--allow-new-arms"])
    assert code == 0 and out["added"] == 2
    data = json.loads(tasks.read_text())
    [entry] = data["extensions"]
    assert entry["allow_new_arms"] and entry["new_arms"] == 2
    assert data["variants_per_instance"] == 2


def test_extend_refuses_a_removed_input(tmp_path, capsys):
    cfg = setup(tmp_path, program("w", "write"))
    assert build(tmp_path, cfg) == 0
    tasks = tasks_json(tmp_path)
    (tmp_path / "inputs" / "b.txt").unlink()
    code, out = json_out(capsys, ["build", str(cfg), f"-Droot={tmp_path}",
                                  "--extend", str(tasks), "--json"])
    assert code == 1 and "w/cases/b" in out["error"]


# --------------------------------------------------------------------------
# 4-5. collect
# --------------------------------------------------------------------------

def test_collect_is_safe_while_running_and_idempotent(tmp_path, capsys):
    gate = tmp_path / "gate"
    content = tmp_path / "content.txt"
    content.write_text("v1\n")
    extra = f'"--content", "{content}", "--gate", "{gate}",'
    # `a` writes and exits; `b` writes and then waits at the gate.
    cfg = setup(tmp_path, program("w", "gate", extra))
    assert build(tmp_path, cfg) == 0
    tasks = tasks_json(tmp_path)
    data = json.loads(tasks.read_text())
    data["tasks"][0]["command"] = [a for a in data["tasks"][0]["command"]
                                   if a not in ("--gate", str(gate))]
    tasks.write_text(json.dumps(data))
    corpus = tmp_path / "corpus"
    collect = ["collect", str(tasks), "--into", str(corpus), "--suffix", ".out",
               "--json"]

    proc = subprocess.Popen([sys.executable, "-m", "scut.cli", "submit", "--local",
                             str(tasks), "--jobs", "2"],
                            env={**os.environ, "PYTHONPATH": str(SRC)},
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        run_b = Path(tasks_of(tasks)[1]["run_dir"])
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not (
                tasks_of(tasks)[0]["status"] == "done" and (run_b / "out.txt").exists()):
            time.sleep(0.05)

        code, out = json_out(capsys, collect)
        assert code == 0 and (out["collected"], out["skipped"]) == (1, 0)
        assert [n["id"] for n in out["not_produced"]] == ["w/cases/b"]
        assert not (corpus / "cases" / "b.out").exists()
    finally:
        gate.touch()
        proc.wait(timeout=20)

    code, out = json_out(capsys, collect)
    assert (out["collected"], out["skipped"], out["not_produced"]) == (1, 1, [])
    assert (corpus / "cases" / "a.out").read_text() == "v1\n"
    assert os.path.samefile(corpus / "cases" / "a.out", Path(tasks_of(tasks)[0]["run_dir"]) / "out.txt")

    # A forced rerun that changes a product someone may have consumed.
    content.write_text("v2\n")
    data = json.loads(tasks.read_text())
    data["tasks"][0]["status"] = "pending"
    tasks.write_text(json.dumps(data))
    local.run_local(tasks)
    assert (corpus / "cases" / "a.out").read_text() == "v1\n", \
        "the rerun must not rewrite the hard-linked collected file"

    code, out = json_out(capsys, collect)
    assert code == 1 and "--replace" in out["remedy"]
    code, out = json_out(capsys, collect + ["--replace"])
    assert code == 0 and out["collected"] == 1
    assert (corpus / "cases" / "a.out").read_text() == "v2\n"


def test_collect_names_same_stem_inputs_apart(tmp_path, capsys):
    cfg = setup(tmp_path, program("w", "write"), inputs=("a/PSP7.txt", "b/PSP7.txt"))
    assert build(tmp_path, cfg) == 0
    tasks = tasks_json(tmp_path)
    local.run_local(tasks)
    corpus = tmp_path / "corpus"
    code, out = json_out(capsys, ["collect", str(tasks), "--into", str(corpus),
                                  "--suffix", ".fzn", "--link", "copy", "--json"])
    assert code == 0 and out["collected"] == 2
    got = sorted(str(p.relative_to(corpus)) for p in corpus.rglob("*.fzn"))
    assert got == ["cases/a/PSP7.fzn", "cases/b/PSP7.fzn"]


def test_run_names_keep_program_and_variant_when_they_distinguish():
    ts = [{"id": f"{p}/arm={a}/cases/i", "program": p, "factors": {"arm": a}}
          for p in ("p", "q") for a in ("x", "y")]
    assert sorted(products.run_names(ts).values()) == [
        "p/arm=x/cases/i", "p/arm=y/cases/i", "q/arm=x/cases/i", "q/arm=y/cases/i"]
    one = [{"id": "p/arm=x/cases/i", "program": "p", "factors": {"arm": "x"}}]
    assert products.run_names(one) == {"p/arm=x/cases/i": "cases/i"}
