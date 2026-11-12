# pi-array: is a Slurm campaign readable after it is copied away?

32 tasks, one Monte Carlo estimate of pi each (seed 1..32, 2 million points,
a few seconds per task), pooled on your laptop. `analyze.py` passes when the
copied campaign's run dirs are found where it now is, every seed was collected
exactly once, and the pooled pi is within 4 standard errors of `math.pi`.

## On DelftBlue

An isolated scut, so your installed one and its queued campaigns are untouched
(installing a branch over your scut would halt them):

```bash
R=~/scut-portable
mkdir -p $R && cd $R
git clone -b feature/portable-campaigns https://github.com/k-sidorov/scut.git scut
(cd scut && uv sync --locked)
export XDG_STATE_HOME=$R/state          # its alerts and registry, not yours
scut() { uv run -q --project $R/scut scut "$@"; }
cp -r scut/examples/pi-array . && cd pi-array
scut doctor --todo
scut build sweep.toml -Dhere=$PWD -Dpartition=compute-p2 -Daccount=research-eemcs-st
scut submit experiments/latest/tasks.json
```

Once `scut status` shows nothing pending or submitted:

```bash
cd experiments/latest
scut nodes                                   # -> nodes.tsv
sinfo -N -h -o '%N|%P|%l|%f' > sinfo.txt
cd .. && tar czf ~/pi-array.tgz "$(readlink latest)" && sha256sum ~/pi-array.tgz
```

## On your laptop

With the branch in a worktree of its own (your main checkout stays as it is),
somewhere that is not the cluster's path:

```bash
git -C ~/Documents/scut worktree add --detach ~/Documents/scut-portable origin/feature/portable-campaigns
scut() { uv run -q --project ~/Documents/scut-portable scut "$@"; }
scp delftblue:pi-array.tgz . && sha256sum pi-array.tgz
mkdir analysis && cd analysis && tar xzf ../pi-array.tgz      # -> 1/
scut status 1/tasks.json
scut collect 1/tasks.json --into corpus/
python3 ~/Documents/scut-portable/examples/pi-array/analyze.py 1 corpus
```

Expected: `collect` says `32 collected`, and `analyze.py` prints something
like `pi ~ 3.1416 +- 0.0002 ... OK: the campaign is readable here`, plus
the nodes the tasks ran on. With a scut before this PR, `collect` finds
`0 collected, 32 not produced`, since it looks at the cluster's paths.

Afterwards: `rm -rf ~/scut-portable` on DelftBlue, once nothing is queued.
