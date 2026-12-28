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
Written at /finish-phase.
