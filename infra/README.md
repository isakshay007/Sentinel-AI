# Infrastructure

To rebuild everything from an empty project, follow [`docs/runbooks/rebuild.md`](../docs/runbooks/rebuild.md).
This page explains the pieces.

The whole cloud budget is one $50 education credit (ADR-0003). Nothing here may ever charge a card.

| Folder | What | Lifetime | Cost |
| --- | --- | --- | --- |
| `bootstrap/` | Project services, Terraform state bucket, $50 budget with alert emails, billing cut-off | Always on | ~$0/month (free tiers) |
| `budget_guard/` | Source of the cut-off function (Cloud Run function, Python) | Deployed by `bootstrap/` | ~$0 |
| `window_reaper/` | Source of the function that closes a forgotten GKE window after 10 hours | Deployed by `bootstrap/` | ~$0 |
| `env/` | VPC, Artifact Registry, Secret Manager, service accounts, CI federation, TLS policy (always on, ~$0); GKE Standard cluster with one Spot e2-standard-4 node and the console's address (only during a work window, ADR-0004) | Cluster: `up.sh` → work → `down.sh` | Cluster time counts against the phase budget |
| `kind/` | Local Kubernetes with the same manifests (`deploy/k8s/overlays/kind`) | On the laptop | Free |

## Cost guard

- **Budget** `<project> credit`: $50 on this project, counting spend *before* the education credit
  (free tier and sustained-use discounts are subtracted). Emails at 25/50/75/90/100% go to the billing
  account admins and the project owners.
- **Cut-off at $45.** The budget publishes to Pub/Sub topic `budget-alerts` about every 30 minutes.
  The `budget-guard` function unlinks billing from the project once spend reaches `cut_off_usd`, which
  stops every paid service. $5 is headroom because billing data can lag by several hours.
- The function's service account holds only `roles/billing.projectManager` and `roles/browser` on this
  project. Notifications for other budgets or currencies are ignored (`budget_guard/guard.py`).
- **Window reaper.** A cluster costs ~$0.15/hour (measured), so a window left open overnight would waste
  more than a day of work. Every 30 minutes Cloud Scheduler triggers the `window-reaper` function, which
  deletes any cluster older than `window_max_hours` (10), then, once no cluster exists, the volume disks
  (`pvc-*`, unattached), window alert policies (label `window=true`) and the console's load balancer and address left behind. Its service account
  holds a custom role with only those list and delete permissions. Terraform state catches up on the next
  `up.sh` or `down.sh`. Check it:

  ```bash
  gcloud logging read 'jsonPayload.component="window_reaper"' --project=<project> --freshness=1h \
    --format='value(timestamp,severity,jsonPayload.message)'
  ```

## Two Google logins

The project is owned by a personal Google account (the university workspace blocks student project
creation). The billing account belongs to the university login, which has `billing.projectManager` on the
project so it can link billing, and creates the budget. Terraform uses both:

```bash
export GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token --account=<project owner>)
export TF_VAR_billing_access_token=$(gcloud auth print-access-token --account=<billing admin>)
```

Tokens last an hour; re-export them if a long apply fails with 401.

## First run (once per project)

```bash
gcloud projects create <project> --account=<project owner>
gcloud projects add-iam-policy-binding <project> --member=user:<billing admin> \
  --role=roles/billing.projectManager --condition=None --account=<project owner>
gcloud billing projects link <project> --billing-account=<billing account> --account=<billing admin>
gcloud storage buckets create gs://<project>-tfstate --project=<project> --location=US-CENTRAL1 \
  --uniform-bucket-level-access --public-access-prevention --account=<project owner>

cd infra/bootstrap
cp terraform.tfvars.example terraform.tfvars   # fill in
terraform init -backend-config=bucket=<project>-tfstate
terraform apply                                # adopts the state bucket, creates the rest
```

If the budget fails with `USER_PROJECT_DENIED`, the new IAM grant hasn't propagated: wait a minute and
apply again.

## Test the cut-off

Do this after any change to the guard. It switches billing off for real, so run it with nothing running.

```bash
msg() { printf '{"budgetDisplayName":"<project> credit","costAmount":%s,"budgetAmount":50.0,"currencyCode":"USD"}' "$1"; }
gcloud pubsub topics publish budget-alerts --project=<project> --message="$(msg 10)"   # expect: below the cut-off
gcloud pubsub topics publish budget-alerts --project=<project> --message="$(msg 46)"   # expect: billing DISABLED
gcloud billing projects describe <project> --format='value(billingEnabled)'          # False
gcloud logging read 'jsonPayload.component="budget_guard"' --project=<project> --freshness=10m \
  --format='value(timestamp,severity,jsonPayload.message)'
```

Then turn billing back on (below).

## Turn billing back on

After a test, or after the cut-off fired and you have decided what to do:

```bash
gcloud billing projects link <project> --billing-account=<billing account> --account=<billing admin>
```

If the cut-off fired for real, the credit is nearly gone: destroy the environment layer first and do not
re-link unless there is credit left (Console → Billing → Credits).

## Local cluster (kind)

```bash
infra/kind/up.sh                      # cluster "sentinel": Postgres + pgvector, then the OTel Demo shop
scripts/k8s_smoke.sh kind-sentinel    # migrations + pgvector check through a port-forward
scripts/otel_demo_smoke.sh kind-sentinel   # shop answers; 90 s of load-generator traffic, checkouts included, succeeds
kind delete cluster --name sentinel
```

## GKE work window

Every minute the cluster exists costs credit (~$0.15/hour). Open one window per work day, close it with
`down.sh` before stopping; the window reaper deletes a cluster that is still up after 10 hours.

```bash
GCP_OWNER=<project owner> infra/env/up.sh      # ~25 min: cluster, Postgres, the OTel Demo, Chaos Mesh, Argo CD
                                               # (backend, console behind IAP), SLOs
scripts/k8s_smoke.sh gke_sentinel-ai-v2_us-central1-a_sentinel
scripts/otel_demo_smoke.sh gke_sentinel-ai-v2_us-central1-a_sentinel
GCP_OWNER=<project owner> infra/env/down.sh    # deletes the Ingress (load balancer) and workloads with their
                                               # disks, removes the cluster,
                                               # fails if any disk, IP, forwarding rule or VM is left
```

`down.sh` deletes the `sentinel` namespace before the cluster because persistent disks outlive a deleted
cluster and keep billing. So the GKE database starts empty in every window (kind keeps its data until
`kind delete cluster`). Images come only from CI (keyless, Workload Identity Federation): every push to `main`
builds `backend:<sha>` and `console:<sha>`, pushes them and moves branch `deploy`, which Argo CD deploys.

Artifact Registry keeps the 3 newest versions and deletes older ones after a day (0.5 GB free tier).

## Target system: OpenTelemetry Demo

`deploy/otel-demo/` installs the demo shop (chart pinned in `install.sh`) into namespace `otel-demo`, trimmed
to the shop, its load generator and its fault flags: ~1.0 vCPU and ~1.6 GiB of requests, about $0.02/hour
on Spot. The bundled Jaeger/Prometheus/Grafana/OpenSearch, Kafka and the LLM components are off; see the
comments in `values.yaml`. Every container has explicit requests, init containers included, because
on Autopilot (used until ADR-0004) a container without requests was billed at 0.5 vCPU / 2 GiB, and on Standard
requests are what lets everything fit on one node. SLOs: `docs/v2/slo.md`.

On the laptop the whole stack needs most of a 4 GB Docker VM: run `kind delete cluster --name sentinel`
when you're done.

Open the shop locally: `kubectl -n otel-demo port-forward svc/frontend-proxy 8080:8080`, then
http://localhost:8080.

## Telemetry and SLOs

On GKE the demo's collector exports traces to Cloud Trace, logs to Cloud Logging (log `otel-demo`) and metrics
to Managed Service for Prometheus. It writes as its Kubernetes service account `otel-demo/otel-collector`
through Workload Identity, with write-only roles granted while the cluster exists (`env/observability.tf`).
Managed Prometheus bills every sample, so only span metrics (the SLIs) and cluster metrics (`k8s_*`, every
60 s) are exported: about 120,000 samples an hour, under $0.01. Traces and logs stay inside the free tiers
(2.5 M spans and 50 GiB a month).

`up.sh` creates SLOs S1–S5 (`docs/v2/slo.md`) and their burn-rate alerts in a second Terraform step, once the
span metrics exist (Cloud Monitoring refuses an SLO for a metric it has not seen). Alerts email `GCP_OWNER`
(or `ALERT_EMAIL`). Alert conditions cost $0.10 a month each, so `down.sh` removes them with the cluster.

```bash
uv run python -m scripts.telemetry_check --project <project> signals    # what arrived, billed samples, burn rates
uv run python -m scripts.telemetry_check --project <project> watch --context <ctx> --fault cache-down
```

PromQL works against Managed Prometheus (Console → Metrics explorer → PromQL, or the API at
`monitoring.googleapis.com/v1/projects/<project>/location/global/prometheus/api/v1/query`), except a regex on
`__name__`.

## Faults

`up.sh` (GKE and kind) also installs Chaos Mesh (`deploy/chaos-mesh/`), scoped to namespace `otel-demo`:
its controller has no rights in any other namespace and the dashboard is off. The fault catalog is
`faults/catalog.py`; each fault is a Chaos Mesh experiment (`deploy/chaos/`, capped at 10 minutes), a demo
flag, or a bad deploy.

```bash
uv run python -m faults list
uv run python -m faults inject payment-down --context <ctx>
uv run python -m faults active --context <ctx>
uv run python -m faults recover payment-down --context <ctx>    # or: recover-all
uv run python -m scripts.fault_check --context <ctx> [--only id,id]   # measures each fault, writes docs/v2/reports/
```
