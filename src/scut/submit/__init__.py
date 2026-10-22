"""Running a task set: on Slurm (``slurm``) or on this machine (``local``).

Both take the task set's lock (``common.task_lock``) for as long as they hold
tasks, so a scheduled run and a manual ``scut submit`` can never both claim one,
and both persist state after every batch/task (``common.persist``) so a crash
cannot lose the record of work already started.
"""
