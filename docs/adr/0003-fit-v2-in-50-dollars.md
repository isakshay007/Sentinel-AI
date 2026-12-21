# ADR-0003: Fit v2 into a $50 cloud credit

Date: 2026-12-20 · Status: accepted

## Context
The only GCP billing account available is the NEU education billing account, which holds one $50 credit, usable on any service, expiring 2027-10-01.
The owner will not pay out of pocket. The plan in ADR-0002 assumed an always-on GKE cluster,
Cloud SQL, Vertex-hosted models and GPUs, which would spend $50 in one to two weeks.

## Options
1. Keep the plan as written and hope the credit lasts — it won't; an L4 GPU alone is ~$0.70/hour.
2. Move everything local — loses the GCP, GKE and managed-ML story the target roles ask for.
3. Build and test locally, run on GCP in short, planned windows, and enforce a hard spending stop.

## Decision
Option 3, with these rules:

- **Hard stop.** A budget on the project tracks spend that the credit pays for. Alerts go out at
  25/50/75/90/100% of $50. At **$45** a function unlinks billing from the project, so nothing is ever
  charged to a card. $5 is left as headroom because billing data lags by hours.
- **Two Terraform layers.** `infra/bootstrap/` (project services, budget, billing guard; ~$0/month) stays
  up. The environment layer (GKE, Artifact Registry, workloads) is created for a work window and
  destroyed after it.
- **Local first.** Kubernetes work is developed on **kind** on the laptop, then checked on GKE.
- **Postgres in the cluster** (the `pgvector/pgvector` image) instead of Cloud SQL, so nothing bills while
  the cluster is down. Cloud SQL is the documented production path
  (same Postgres 16 + pgvector, so moving is a connection-string change); no unused module is kept.
- **Spot capacity** on GKE; one cluster so its management fee falls in GKE's free tier. (Autopilot at first;
  a zonal Standard cluster with one Spot node since ADR-0004.)
- **Models:** Gemini through the free Gemini API tier during development; Gemini on Agent Platform only
  for final eval runs. Claude on Model Garden is the fallback in code but is called only in those runs.
- **GPUs off GCP:** SFT/GRPO training and the post-training report run on free Kaggle or Colab GPUs. vLLM on a
  GKE spot GPU is limited to one short demo window (≤ $2).
- **Managed data and ML services in small doses:** BigQuery stays inside its free tier; Dataproc
  Serverless and Agent Platform Pipelines run once per phase on small data after local runs pass.
- **Telemetry volume:** Managed Prometheus at a 60 s scrape interval with only the metrics the Watcher
  uses; logs and traces stay inside the Cloud Logging and Cloud Trace free tiers.

Per-phase budget, tracked in `docs/v2/PLAN.md`:

| Phase | 2 | 3 | 4 | 5 | 6 | 7 | 8 | Headroom |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Credit spend | $8 | $8 | $6 | $8 | $6 | $4 | $5 | $5 |

## Why
GKE Autopilot pods for the OTel Demo plus Sentinel cost roughly $0.04–0.12/hour (Spot vs regular),
so $8 buys 65–200 hours of cluster time in a phase — enough for verification and demos, not for
leaving it running. A db-f1-micro Cloud SQL instance alone would use ~$8–10/month while idle.

## Consequences
- **New tools, budget guard only:** Pub/Sub (budget notifications can only be delivered there) and one
  Cloud Run function (`infra/budget_guard/`). ADR-0002 dropped both for the app; that stays true.
- **New local tool:** kind, for local Kubernetes.
- Work happens in windows: `infra/env/up.sh` / `down.sh`; the runbook (P2-T9) covers it.
- **The GKE database starts empty in every window:** `down.sh` deletes its disk so it can't keep billing.
  Anything worth keeping (eval results, incident history for training) is exported before closing
  (BigQuery from phase 4) or re-seeded by the scenario scripts.
- If the cut-off fires, everything on the project stops until billing is re-linked. Data in GCS stays
  for a grace period, but the cluster is destroyed anyway at the end of each window.
- Revisit if more credit appears (e.g. a course or research grant).
