# Phase 6 — SLOs, tracing and safe releases

Branch: `v2/phase-6-ops` · Dates: 2027-06-21 → 2027-07-18 (started early, 2026-12-26) · Credit budget: $4

## Goal
Sentinel is run the way it runs others: every step of an incident can be followed in a trace, its own speed and
availability have objectives that alert when they burn, its spending is visible and capped, and a bad release of
Sentinel rolls itself back.

## Starting point (2026-12-26)
Started while phase 5's last recordings run (owner's decision): the two phases meet in `agents/commander.py` only, and
phase 5 is merged into this branch before anything is measured.
- The demo's traces, logs and SLOs reach Google Cloud; Sentinel's own steps are only in Postgres and in log lines.
- LLM budgets exist per incident and per day (`backend/llm.py`); the console shows neither the day's spend nor the caps.
- The backend is one replica with strategy `Recreate`: the Watcher runs in it, and two would open every incident twice.
  Every release is a short outage, and a bad one stays until somebody notices.

## Approach
**Tracing (T1).** One trace per incident, whose id is the incident's own id: a restart in the middle of an incident, an
approval hours later and a reopening all land in the same trace, with nothing to store. A span for each step (agent),
model call and tool call, named by the OpenTelemetry GenAI conventions; no prompt text in spans. Sent straight to
Google's OTLP endpoint, not through the demo's collector: what watches the shop must not depend on the shop.

**SLOs (T2).** Three objectives: 95% of incidents are detected in time, 95% are diagnosed in time, and the API answers.
Measured by Sentinel itself, sent over the same OTLP connection, defined and alerted on in Terraform like the shop's.
The time to detect cannot be measured in production, where nobody knows when a fault began. What can: how old the data
of the poll that raised the alert was, and whether polls happen. That is the objective; the evaluation measures the rest.

**Budgets (T3).** The day's spend against its cap, the cost of each incident, and what happens when a cap is reached.

**Canary (T4).** Two versions of the backend can only run side by side when one Watcher polls. A lease in Postgres
picks it; the other instance serves the API. Argo Rollouts then moves traffic in steps and an analysis on the SLOs
decides. Model and agent quality is gated before that, in CI (phase 5).

**Game day (T5).** Three failures caused on purpose in one window: the model provider is unreachable, the backend dies
in the middle of an incident, and a bad release goes out. Each with a hypothesis first and a postmortem after.

Order: T1 → T3 → T2 → T4 → T5. T1 to T3 need no cluster to build; T4 is built on kind; T5 needs one GKE window.

## Risks
- **Two Watchers.** A bug in the lease opens incidents twice or not at all. Tested against real Postgres with two
  processes before any rollout uses it.
- **Metrics nobody can check.** An SLO on a metric that is never written looks healthy. Absence is alerted on as well.
- **Cost.** Traces and metric samples of one small app stay within the free allotments; alert conditions exist only
  while the cluster does.

## Exit checks
- [x] Every agent step and tool call of an incident is in Cloud Trace (GKE, 2026-12-27, live run 1: one trace of 32 spans with
      one root; every agent, 13 tool calls, 3 chat and 3 embedding calls)
- [x] The three SLOs report, and alerts have fired (GKE, 2026-12-27). Burn-rate alerts of S6 and S7 fired ten times or more, not on
      purpose: Sentinel really was too slow (Result). On purpose: "Sentinel is not looking"
- [x] Budgets and cost per incident on the console (GKE, 2026-12-27: $0.0074 of $1.00 spent after 3 incidents, median $0.0028)
- [x] A bad Sentinel release rolled back by itself on GKE (after 3 minutes, `docs/postmortems/2026-12-27-bad-release.md`)
- [x] Three game-day postmortems (four, in `docs/postmortems/`)

## Result
Finished 2026-12-27, checked on GKE in the same window as phase 5's live runs.

**What shipped**
- One trace per incident in Cloud Trace, across approvals, restarts and a killed backend (T1).
- Three objectives of Sentinel's own, five alerts, and the day's spend and each incident's cost on the console (T2, T3).
- Releases that prove themselves first: a blind one was turned down after 3 minutes, a good one took over (T4).
- A game day with four postmortems (T5). Every hypothesis held; five gaps were found next to them, three are fixed.

**Sentinel missed its own objectives.** During the live runs only 13 of 21 diagnoses came within 180 s (objective: 95%), and 44 of
52 incidents were opened in time. The alerts said so, and the traces said why: after two minutes of watching, five detector
calls ran one after another for 32 s. They now run at once, at most six in the whole pod, since each is a process of 90 MB.
Live again, two faults twice each (four runs, too few for a rate): all 4 diagnoses in time, the slow ones after 156 and 175 s
instead of 175 to 191; the pod's memory peaked at 612 MB of 1,536. The memory fault was repaired in 2 of 2 without a false
reopening. The delay on `product-catalog` was repaired in 1 of 2, see "Open".

**Changed from the approach above**
- G4, nobody looking, was added to the three failures planned.
- An alert for a model that refuses came out of G1.

**Open, and why**
- Argo CD's part of a bad release: it deploys only what is on `main`.
- Detection in time is at 85%, not 95%. Not looked into yet.
- A fault that comes back within 30 minutes: its incident is watched for some minutes before it is opened again, and until
  then no other incident sees it. In one run `checkout` was blamed for the second delay on `product-catalog`; nothing was done to
  it, the plan was not approved. Older than this phase's changes; the replays never repeat a fault, so they cannot show it.
- A new bad release soon after a rollback is taken for the old one; an uptime check from outside (P6-T5).

**Lesson.** Tests and replays had passed for all of this. The false reopening, the slow second look and the lost memories only
showed when Sentinel ran for hours against a real shop, watched by its own service levels.

