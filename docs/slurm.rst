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
     - one ``sbatch --array``, of at most 1000 tasks.
   * - the quota, and the budget of one ``scut submit``
     - the first ``MaxSubmitPU`` any QOS sets (``sacctmgr show qos``), minus your jobs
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
       show; ``account`` → ``--account``.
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
       the signal and written its outcome.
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
