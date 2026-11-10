===============
Troubleshooting
===============

Every refusal prints what to do instead (``->``); with ``--json`` it is the
``remedy`` field. ``-v`` makes any command log what it asked Slurm and what it
concluded.

Anywhere
========

``scut build`` refuses: "python3 is Python 3.x, which the wrapper cannot run under"
   The first ``python3`` on ``PATH`` is older than 3.9. Load a newer one
   (:doc:`install`) and build again; the new campaign records it.

"refused here, a Slurm login node" (``submit --local``, ``scut run``)
   Local runs are not allowed on a login node. Smoke-test by building over a
   tiny glob and ``scut submit`` (:doc:`campaign`).

``scut submit`` submits nothing: "no quota headroom"
   Your queued and running jobs already fill the quota: the submit limit
   that applies to your jobs (``scut submit -v`` logs it and where it comes
   from; :doc:`slurm`). Run ``scut submit`` again once some finish.

"account ... runs 1 task at a time" (a warning at submit)
   The account's association limits will make a large campaign slow. It
   still runs; request a project or research account and set ``[slurm]
   account`` to it.

"account ... allows jobs of at most ..."
   ``time_limit_minutes`` is longer than the wall limit that applies: with
   ``DenyOnLimit`` sbatch rejects the jobs, otherwise they never start.
   Lower it, or use an account that allows it.

"QOS ... requires a reservation"
   ``[slurm] qos`` names a QOS with ``RequiresReservation``; scut passes no
   ``--reservation``, so sbatch rejects the jobs. Remove the ``qos`` line.

"submit quota ... (fallback)" or "the first QOS that sets one" in ``scut submit -v``
   scut could not tell which QOS your jobs run under. Name it in
   ``[slurm] qos`` and rebuild, so both sbatch and the quota use it.

A campaign is "halted"
   A declared dependency or the wrapper changed under a running campaign. See
   ``scut alerts`` and ``scut agent-help halts``.

Runs end 1.5 to 2.5 minutes before their time limit, ``FAILED``, with no ``outcome.json``
   The submitit log (``slurmlogs/<job>_<task>_log.err``) says "Job not requeued
   because: timed-out and not checkpointable", or ``sacct`` says ``FAILED
   140:0``. That is the ``SIGUSR2`` submitit asks for before the limit, which
   older versions of scut let reach the run. Upgrade scut and rebuild; it now
   keeps the signal from the run, and runs go on to their limit (:doc:`slurm`,
   "At the time limit").

My program needs time to clean up before it is cut off
   It gets ``SIGTERM`` at the time limit, then a grace period before
   ``SIGKILL`` (``KillWait`` on Slurm, 30 s locally). Do the cleanup on
   ``SIGTERM``; :doc:`slurm` has an example script. For anything you measure,
   give the program its own time budget below ``time_limit_minutes``.

Runs that hit the time limit on Slurm have no ``outcome.json`` and stay ``submitted``
   ``sacct`` says ``TIMEOUT``, but the run dir has no ``outcome.json``, and
   the submitit log (``slurmlogs/<job>_<task>_log.err``) says "Bypassing
   signal SIGTERM". Older versions of scut did not pass Slurm's ``SIGTERM``
   on to the run, so ``SIGKILL`` ended it unrecorded. Upgrade scut and rebuild
   (:doc:`slurm`, "At the time limit").

``scut nodes``: "N task(s) had no sacct row"
   Still pending, or past the cluster's accounting retention. Run ``scut
   nodes`` soon after a campaign finishes.

I pressed Ctrl-C during ``scut submit``, or the ssh session dropped
   Nothing is lost or submitted twice. Once sbatch has accepted an array,
   scut holds Ctrl-C, a hang-up and SIGTERM until ``tasks.json`` records it,
   then stops. Run ``scut submit`` again for the rest.

``scut submit`` stops: "sbatch accepted array ..., but ... could not be written"
   The array is queued, but ``tasks.json`` could not be updated (home over its
   quota, a filesystem error). If the message says the job ids are kept in
   ``unrecorded/``, free space and run ``scut submit`` again: it records them
   first and does not submit those tasks a second time. If it says neither
   file could be written, do not run ``scut submit`` on the campaign until you
   have freed space and cancelled the array it names (``scancel``).

.. tab-set::
   :sync-group: cluster

   .. tab-item:: DelftBlue
      :sync: delftblue

      sbatch rejects the job: ``--ntasks``
         DelftBlue's sbatch requires ``--ntasks``; scut always passes
         ``ntasks=1``. If you see this, the job did not come from ``scut
         submit``.

      ``--mail-user`` is rejected
         Mail always goes to your NetID's mailbox; scut never passes it.

      One task runs at a time, ten at most are queued
         The job ran on ``innovation`` (MaxJobs 1, MaxSubmit 10, 1 day), the
         default account. Set ``[slurm] account =
         "research-<faculty>-<department>"``; researchers request one through
         the Self Service Portal.

      Can I use the ``reservation`` QOS?
         Only inside a reservation DHPC has created for you: it has
         ``RequiresReservation``, and scut passes no ``--reservation``.

      The queue is slow for hours
         Normal at busy times. ``scut submit`` again later; nothing is lost.

   .. tab-item:: Monash M3
      :sync: m3

      "Illegal instruction" in a run's ``stderr``
         The binary was built for another CPU than the node's (for example
         Intel-optimised code on an AMD node). Build on the target CPU type,
         or pin one with ``[slurm] constraint``.

      Writes to home fail
         Over the 15 GB soft limit for more than a week. Move uv's directories
         to ``/projects`` (:doc:`install`) and clean ``~/.cache``.

      sbatch rejects the job for its account or QOS
         Check your associations (``sacctmgr show assoc user=$USER``) and set
         ``[slurm] account`` (your project, e.g. ``nq46``) and, if needed, ``qos``.

