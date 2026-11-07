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
   Your queued and running jobs already fill the quota (:doc:`slurm`). Run
   ``scut submit`` again once some finish.

A campaign is "halted"
   A declared dependency or the wrapper changed under a running campaign. See
   ``scut alerts`` and "Halted campaigns" in ``scut agent-help``.

``scut nodes``: "N task(s) had no sacct row"
   Still pending, or past the cluster's accounting retention. Run ``scut
   nodes`` soon after a campaign finishes.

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

      The queue is slow for hours
         Normal at busy times. ``scut submit`` again later; nothing is lost.

   .. tab-item:: Monash M3
      :sync: m3

      "Illegal instruction" in a run's ``stderr``
         The binary was built for another CPU than the node's (for example
         Intel-optimised code on an AMD node). Build on the target CPU type.

      Writes to home fail
         Over the 15 GB soft limit for more than a week. Move uv's directories
         to ``/projects`` (:doc:`install`) and clean ``~/.cache``.

      sbatch rejects the job for its account or QOS
         Check your associations (``sacctmgr show assoc user=$USER``) and set
         ``[slurm] account`` (your project, e.g. ``nq46``).

