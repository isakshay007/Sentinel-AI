# ADR-0012: Two Sentinels may run, one acts

Date: 2026-12-26 · Status: accepted

## Context
The backend was one replica with strategy `Recreate`, because the Watcher runs in it and two would open every incident
twice. So every release was an outage, nothing could judge a new release before it took over, and a bad one stayed until
somebody noticed. A canary (P6-T4) needs the old and the new release side by side on one database.

## Options
1. Move the Watcher and the agents into a deployment of their own, and make a canary of the API only: the part that can
   do harm is released without a trial.
2. Leader election with a Kubernetes Lease: standard, but needs more rights in the cluster, and a leader that has lost the
   database would still lead.
3. A lease on a Postgres advisory lock: no new component or right; it lives exactly as long as the connection to the
   database that all of Sentinel's work needs anyway.

## Decision
Option 3 (`agents/leases.py`), with these rules:
- The holder of the lease `watcher` acts: it opens incidents, moves them forward and touches the cluster. The other
  instance serves the API and polls silently, so it is warm, and shows that it can see.
- A person's answer is stored first and carried out by the instance that acts, wherever it was given.
- An incident is moved forward under a lease of its own, so a takeover never overlaps with work still under way.
- A release goes out as an Argo Rollout: one pod next to the old one, 100 seconds to settle, then
  `backend/canary_check.py` asks it, by the definitions of Sentinel's SLOs, whether its API answers and its Watcher sees.

The check reads the new instance's own counters, not Cloud Monitoring: metrics arrive minutes late there, and a console
nobody uses sends no requests to judge.

## Consequences
- A release takes about three minutes and no request is lost; a bad one is gone after three (five when it never starts).
- The new release's *judgement* is not tried here, it only looks on. That is what the replays in CI are for (P5-T6).
- Migrations must suit the old release too while both run: add first, remove one release later.
- A process that loses the database in the middle of an incident may work on for some seconds beside the one that took
  over. The Executor's idempotency keys keep an action from running twice.
- An aborted release leaves git ahead of the cluster. Argo CD shows the application as degraded until the commit is reverted.
