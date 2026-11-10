==============
scut and Slurm
==============

scut is a thin layer over Slurm: every scut concept is one Slurm mechanism,
used in a particular way. This page says which, so that someone who knows
Slurm can predict what scut will do on their cluster, and someone who does
not can read ``squeue`` and ``sacct`` while a campaign runs. What differs
between clusters is on each cluster's page (:doc:`clusters/index`); this
page holds only what holds everywhere.

The mapping
===========

.. list-table::
   :header-rows: 1
   :widths: 28 72

   * - scut
     - Slurm
   * - a campaign (one ``tasks.json``)
     - one or more job arrays, submitted over one or more ``scut submit``
       runs. scut keeps the record; Slurm knows only the arrays.
   * - a task
     - one array task. The job runs submitit's ``run_one``, which starts the
       wrapper (``wrap.py``) under the ``python3`` recorded at build, which
       runs your command.
   * - an input's block (its arms, adjacent)
     - contiguous indices of one array. A batch is cut at a whole block, so
       an input's arms are never split across two arrays, except when the
       quota left is smaller than one block (then the batch is cut where the
       quota ends, rather than submitting nothing).
   * - a batch
     - one ``sbatch --array`` of at most ``[slurm] array_size`` tasks
       (scut's default: 1000), fewer where the cluster's limits or the quota
       left are lower (:ref:`array-size`).
   * - the quota, and the budget of one ``scut submit``
     - the submit limit that applies to your jobs (below), minus your jobs
       already pending or running, counted from ``squeue --me``, with a
       pending array remainder (``123_[40-999]``) counted by its range,
       since each array task counts as a job.
   * - ``[resource_limits]``
     - ``--time`` (``time_limit_minutes``), ``--cpus-per-task`` (``cpus``),
       ``--mem-per-cpu`` (``mem_per_cpu``), and always ``--ntasks=1``.
   * - ``[slurm]``
     - ``partition`` → ``--partition``; ``experiment_name`` names each
       array ``--job-name=<experiment>-v<campaign>:<first>-<last>/<total>``
       (``lift-v3:1-1000/6000``), which ``squeue``, ``sacct`` and Slurm's mail
       show; when set, ``account`` → ``--account``, ``qos`` → ``--qos`` and
       ``constraint`` → ``--constraint``. Without ``account``, Slurm charges
       your default account, and scut reads that account's limits.
   * - task status ``submitted``
     - the array task is pending, running, or finished but not yet seen:
       a finished task moves to ``done`` or ``failed`` at the next ``scut
       submit`` (in ``tasks.json``) or ``scut status`` (on screen), from the
       run's ``outcome.json``, not from Slurm.
   * - ``done`` / ``failed``
     - the program's exit code, in ``outcome.json``. Slurm's state agrees:
       when the program exits non-zero, or the run halts, ``run_one`` raises,
       so Slurm records the array task ``FAILED`` (and its failure mail can
       fire); the wall limit is ``TIMEOUT``, after the wrapper has forwarded
       the signal and written its outcome (see "At the time limit" below).
   * - halts (``scut.halt``)
     - checked on the node: ``run_one`` compares the scut it imported with
       the one that submitted, and the wrapper checks declared files before
       the program starts and after it exits.
   * - ``scut nodes``
     - ``sacct``'s ``JobID``, ``NodeList``, ``State`` and ``Elapsed``.
   * - "one way of running per machine"
     - ``sbatch`` on ``PATH``: with it, tasks go to Slurm only; without it,
       only to ``scut submit --local``.
   * - alerts
     - the last task of an array, or of the campaign, reports it from the
       node (numbered ticket files under ``finished/``), and mails it with
       ``[mail]``. Slurm's own mail is off unless ``[slurm] mail`` in
       ``alerts.toml`` asks for it: ``--mail-type=FAIL`` for ``"failures"``,
       ``END,FAIL`` for ``"all"``, never for a muted campaign. scut never
       passes ``--mail-user`` (:doc:`user/alerts`).

At the time limit
=================

At ``time_limit_minutes``, Slurm sends ``SIGTERM``, waits for the cluster's
``KillWait`` (``scontrol show config`` shows it; 120 s on DelftBlue), then
sends ``SIGKILL``.

On DelftBlue, it sends ``SIGTERM`` only to the process ``srun`` started, and
to none of that process's children (:doc:`clusters/delftblue`). Under scut,
that process is submitit's Python, running ``run_one``, and submitit's own
handler for ``SIGTERM`` only logs it. So ``run_one`` starts the wrapper in a
process group of its own, and passes ``SIGTERM`` on to that group, as the
local runner does with each task's group (:doc:`local`). The wrapper forwards
it to your program as well, so the program may get it twice and must survive
that. Once the program has exited, the wrapper writes ``outcome.json``, with
``signal`` 15, well within ``KillWait``, and ``sacct`` says ``TIMEOUT``.
``scancel`` most likely reaches the run the same way.

Before this, the wrapper and your program were never told: ``SIGKILL`` ended
them once ``KillWait`` was up, with no ``outcome.json``, and the task stayed
``submitted``.

Which limit applies
===================

A Slurm cluster limits how many jobs you may have pending or running
(``MaxSubmit``), how many may run at once (``MaxJobs``), and for how long
each may run (``MaxWall``). Each of these can be set in several places, and
Slurm takes it from the **first** of these that sets it (`Slurm: resource
limits, "Hierarchy" <https://slurm.schedmd.com/resource_limits.html>`__):

1. the partition's QOS, if the partition has one;
2. the job's QOS (1 and 2 swap when the job's QOS has the flag
   ``OverPartQOS``);
3. your association with the account the job is charged to;
4. the partition itself.

A later level does not lower an earlier one: the limit is the first one
found, not the smallest. The one exception is the partition's ``MaxTime``,
which caps the wall time whatever the order, unless the job QOS has
``PartitionTimeLimit``.

The **job's QOS** is the one ``[slurm] qos`` names; else your association's
default QOS; else the only QOS the account allows; else ``normal``, if
allowed (what DelftBlue does). A QOS that requires a reservation is never
assumed. If none of these settles it, scut uses the most conservative value
among the QOS you may use, and ``scut submit -v`` says so.

**Worked example, DelftBlue** (``research-eemcs-st``, partition
``compute-p2``, 2026-11-03):

- ``compute-p2`` has no partition QOS, so the job QOS comes first.
- No account has a default QOS, and the account allows ``normal`` and
  ``reservation``; ``reservation`` requires a reservation, so the job QOS is
  ``normal``. Past jobs confirm it.
- ``normal`` sets ``MaxSubmitPU`` 10000. The association sets ``MaxSubmit``
  1000, but comes later: **the submit limit is 10000**, which is why
  campaigns of more than 10000 tasks have been submitted there.
- ``normal`` sets no ``MaxJobsPU`` and no ``MaxWall``, so those come from the
  association: **64 running at once, 5 days per job**.
- ``normal`` has ``DenyOnLimit``: a job asking for more than 5 days is
  rejected at submission, rather than left pending.

``scut submit -v`` logs the submit limit it used and the level it came from,
and warns about running and wall-time limits that will slow or stop the
campaign.

.. _array-size:

How large an array is
=====================

Each ``sbatch`` submits one array. Its size is the smallest of:

1. ``[slurm] array_size`` in the config, or scut's default, 1000;
2. the cluster's ``MaxArraySize`` (``scontrol show config``; Slurm's default
   is 1001, as on DelftBlue), since an array's indices run from 0 to
   ``MaxArraySize`` - 1;
3. ``max_array_tasks`` in the cluster's ``SchedulerParameters``, where a site
   sets a lower limit;
4. the quota left (above), rounded down to whole inputs.

The cluster's limits are hard: a larger ``array_size`` is cut to them, not
refused. ``scut submit`` logs which of these decided, and ``scut plan`` shows
how the pending tasks would be cut before anything is queued.

1000 is scut's choice, not a Slurm limit, and a larger ``array_size`` is
allowed. What a larger array costs:

- ``array.finished`` alerts, with their failures per node, and Slurm's own
  mail come once per array (:doc:`user/alerts`), so later, and for more tasks
  at once.
- ``scancel`` of an array cancels all of its tasks.

To vary it between builds without editing the config, write
``array_size = ${slurm_array_size}`` (no quotes: it is a number) and pass
``-Dslurm_array_size=...``.

What scut does not hide
=======================

The Slurm specifics are not wrapped in an abstraction of their own: a
scheduler abstraction over one scheduler is a liability. scut chooses the
flags and keeps the record, and everything it does can be followed with
Slurm's own tools: ``squeue --me`` shows the arrays, ``sacct`` their states,
and the ``slurmlogs/`` directory of a campaign each array task's submitit
output. scut does not choose the partition or account for you, does not
retry failed tasks by itself (``scut submit`` resubmits what is ``pending``),
and passes nothing to sbatch that the config does not say, beyond
``--ntasks=1``.
