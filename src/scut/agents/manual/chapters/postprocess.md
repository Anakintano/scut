---
id: postprocess
order: 9
group: about
situation: the job that ends a campaign: summary.json and the [postprocess] command
summary: the hook's states in scut status, generations, when it is skipped, running it again
---
# The postprocess hook

Every campaign ends with this job (`summary.json`, then the command if any); `scut status`'s
header says where it is: `none`, `waiting for the campaign to finish`, `generation N in
flight`, `landed`, `failed` or `skipped`. Nothing needs starting by hand.

- On Slurm it is one more job, queued by the `scut submit` that leaves nothing pending,
  after the arrays still live (`--dependency=afterany`); it keeps one slot of the quota.
  If the quota was full, the log says so: run `scut submit` again later.
- New work (a rerun, `build --extend`) makes `scut submit` cancel a hook that has not
  finished and queue a new one after that work. Never cancel it by hand for that.
- Each run is a generation in `postprocess/<N>/` (`summary.json`, `stdout`, `stderr`,
  `outcome.json`, the command's files); `postprocess/latest`: the newest that succeeded.
  Results are read from there, and no generation is overwritten.
- Its command does not run for a halted campaign, nor one with tasks lacking an outcome
  (what `scancel` leaves): it is `skipped`, and `outcome.json` says why. Report that; do not
  work around it.
- If it failed, read the generation's `stderr`; once the script is fixed,
  `scut submit [--local] --postprocess` runs it again. It runs only when nothing is pending.
