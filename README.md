# scut

A tool for researchers whose CV shouldn't read "expert in `sbatch` flags."

`scut` turns a TOML file describing an experiment — inputs, programs, factor levels — into a
Slurm job array, submits it within your quota, captures a structured event stream per run,
and tells you afterwards which node each task actually landed on. You describe the
experiment; it deals with the cluster.

```bash
uv tool install git+ssh://<host>/scut

scut build sweep.toml -Dhere=$PWD    # -> experiments/1/tasks.json, and latest -> 1
scut plan                            # 12 tasks; here is exactly what task 1 will run
scut submit                          # into the queue, within quota
scut status                          # how far along
scut nodes                           # which node ran what, recovered from sacct
```

## The config

One `[program]` block plus a `[factors]` table is a full factorial. Nothing here mentions
the wrapper, job arrays, or `sbatch`:

```toml
experiment_root = "${here}/experiments"

[input.instances]
arguments = ["solve", "path|${here}/inputs/**/*.json"]

[factors]
seed   = [1, 2]
solver = ["cbc", "scip"]

[program.run]
command  = ["python3", "${here}/prog.py", "--solver", "${solver}", "--seed", "${seed}"]
parser   = "${here}/parsers/mine.py"   # optional
redirect = true                        # optional, default true

[slurm]
experiment_name = "demo"
partition = "compute"
account = "my-account"

[resource_limits]
time_limit_minutes = 40
cpus = 1
mem_per_cpu = 8000
```

- `${name}` is filled from `-Dname=value` at build time.
- Factor names (`${solver}`) and the per-task placeholders **`${input}`**, `${kind}`,
  `${name}` are resolved once per task instead.
- If `command` never mentions `${input}`, the input's kind and path are **appended** to it.
- **The rightmost factor varies fastest**, so put the factor whose levels you want compared
  last: its levels then land adjacent in the array, sharing a submission and a node pool.
- `command` is a token list. `scut` never runs anything through a shell.

## Writing a parser

A run's stdout and stderr are streamed live to a parser module of yours, which turns them
into `events/events-<ts>.jsonl` — the run's time series. Four optional hooks, all free to be
absent:

```python
def on_start(ctx):            ctx.emit({"type": "meta", "parser": "mine"})
def on_stdout(ctx, line):     ...
def on_stderr(ctx, line):     ...
def on_exit(ctx, code):       ctx.emit({"type": "meta", "exit": code})
```

`ctx.emit(dict)` appends one JSON object (timestamped with `_ts`) and **flushes**;
`ctx.run_dir` is the run's directory. Parsers are experiment-specific by nature, so yours
lives in your repo — `scut.parsers.loguru_evt` ships as a working starting point to copy.

The convention it implements, which is worth keeping: **your program logs a one-line JSON
payload behind a marker, and the parser lifts it out verbatim.**

```python
from scut.events import emit_event
emit_event({"type": "result", "objective": 42})    # -> "... | EVT {"type":"result",...}"
```

Nothing downstream then depends on the wording of your log messages. Matching on prose is
what made the previous generation of parsers go stale every time a line was reworded.
`emit_event` uses `loguru` when it is installed and falls back to stderr when it is not, so
adopting the convention does not mean adopting the dependency.

Re-parsing costs nothing and needs no re-run: `scut replay --parser new.py --root
experiments/latest` rebuilds every event file from the captured output.

## What ends up on disk

```
experiments/
  latest -> 3
  3/
    tasks.json                     the whole campaign: every command, factor, status, job id
    slurmlogs/
    experiments/run/seed=1+solver=cbc/instances/setA/p1/
        stdout  stderr  argv.json  events/events-<ts>.jsonl
```

Run directories are named by their factors and their input path, so you can find a cell by
`ls` and a `grep`, without decoding a positional index.

## Why it exists

It grew out of a pile of scripts written after
[`ConSol-Lab/gourd`](https://github.com/ConSol-Lab/gourd) — which did this job well —
stopped being maintained. `scut` is the same shape, quite a bit smaller, and this time the
parts that matter have tests.

## The four things it refuses to get wrong

Every one of these is a bug that already happened to somebody and cost a real result. They
are the reason to use this rather than a `for` loop and an `sbatch` template, and each is
pinned by a test in `tests/test_invariants.py`:

1. **An instance's arms stay together.** Tasks are emitted instance-major, and array chunks
   are rounded to whole per-input blocks, so the arms you intend to compare share a job
   array, a submission and a node pool. Emitting program-major instead puts each arm in its
   own array at its own time on its own nodes — which confounds arm with hardware exactly.
   That silently cost one ablation its result: identical iteration counts, but one arm ran
   2.5–3× slower per iteration because it drew the later array.
2. **Two runs can never share a directory.** Run names are the input path *relative to the
   fixed prefix of its glob*, so `testset_a/PSP7.dzn` and `testset_b/PSP7.dzn` stay
   distinct. Naming by stem collapsed them, and the second silently overwrote the first's
   output. A name collision is now a hard refusal at build time, naming both files.
3. **A rerun never overwrites a previous one.** Each `build` allocates the next integer
   directory and repoints `latest`. The filesystem listing is the state; there is no counter
   to drift.
4. **A killed run keeps its data.** The event file is line-buffered and flushed per event,
   and the wrapper forwards `SIGTERM`/`SIGXCPU` to your program rather than dying and
   leaving it orphaned — because the runs you most want to inspect are the ones that hit the
   wall clock.

## Notes for the curious

- **The wrapper is internal.** `scut` starts each task through a small stdlib-only wrapper
  that tees, parses and records. You never name it in a config. It runs under a **system**
  `python3` — deliberately not scut's venv and not your project's — so a batch job never has
  to have scut's environment active to run its own program. The interpreter and wrapper path
  actually used are recorded in `tasks.json`.
- **`scut submit` is re-runnable.** It reads your `MaxSubmitPU` and drains as much of the
  backlog as fits, persisting after every batch. Run it again tomorrow for the rest.
- **`scut submit --local`** runs the tasks serially right here, no scheduler. For smoke-
  testing a config before spending an array on it.
- **Slurm-only, on purpose.** The `sacctmgr` / `sacct` / `submitit` specifics are not hidden
  behind an abstraction — a scheduler abstraction over one scheduler is a liability.
- **Legacy configs still parse.** The old `binary` + `arguments` form (where you spelled the
  wrapper invocation yourself) is read, warned about, and passed through unwrapped.

## Status

Extracted from a working four-script harness; private while the papers it supports are in
flight, public after.

```bash
uv sync --extra dev && uv run pytest    # 17 tests, ~0.4 s
```
