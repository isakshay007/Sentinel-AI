# Phase 2 — Move to GCP and Kubernetes

Branch: `v2/phase-2-gcp` · Dates: 2027-01-25 → 2027-02-28 (started early, 2026-12-20) · Credit budget: $8

## Goal

Sentinel and its target system run on Kubernetes: locally on kind, and on GKE (Standard, one Spot node, ADR-0004) in short work
windows that one command brings up and one command takes down. Telemetry flows to Google Cloud
Observability, faults come from Chaos Mesh, Sentinel acts through the Kubernetes API (no Docker socket),
models go through one factory with a fallback and budgets (ADR-0007), and deploys are GitOps via Argo CD with keyless CI. All 5 v1 scenarios still pass.

## Starting point (2026-12-20)

- Everything runs from `docker-compose.yml`: Postgres, Redis, 3 Flask demo services, Prometheus, Loki,
  Promtail, cAdvisor, Grafana, the backend (with `docker.sock` mounted) and the console.
- GCP project `sentinel-ai-v2` exists with the cost guard (P2-T0): $50 budget, alerts, billing cut-off at $45.
- No Kubernetes manifests, no cluster Terraform, no images in a registry.

## Approach

Two Terraform layers (ADR-0003):

| Layer | Contents | When it exists |
| --- | --- | --- |
| `infra/bootstrap/` | APIs, state bucket, budget and guard | Always (~$0) |
| `infra/env/` | VPC, Artifact Registry, Secret Manager, IAM: always (~$0). GKE cluster + Spot node pool: only when `cluster = true` | Cluster only during a work window |

`infra/env/up.sh` and `down.sh` wrap the window. `down.sh` deletes workloads first so no persistent disks
or load balancers are left behind, then removes the cluster and checks that nothing billable remains.

Kubernetes manifests live in `deploy/k8s/` as a base plus `kind` and `gke` overlays (`kubectl apply -k`).
The `gke` overlay adds Spot scheduling and GCP storage classes. Sentinel's own manifests become a Helm chart
in P2-T7; third-party systems (OTel Demo, Chaos Mesh, Argo) are installed from their Helm charts.

Task order: T1 (cluster + Postgres) → T2 (OTel Demo) → T3 (fault catalog, Chaos Mesh) → T4 (telemetry,
delete `monitoring/`) → T5 (Kubernetes MCP server, drop `docker.sock`, delete `services/`) → T6 (LLM fallback and budgets) → T7 (Helm, Argo CD,
WIF) → T8 (IAP, slim compose) → T9 (rebuild runbook). Every task is built on kind first; GKE windows
verify.

## Risks

- **Spend.** A forgotten cluster costs ~$1–3/day. Mitigations: `down.sh` after every window; the guard cuts
  billing at $45; alert emails from 25%.
- **Orphaned disks** (PVCs outlive a deleted cluster). `down.sh` deletes the namespace first and lists any
  remaining disks.
- **Arm laptop, amd64 cluster.** Images for GKE are built with `docker buildx --platform linux/amd64`
  locally until CI builds them (P2-T7).
- **Spot preemption** can restart Postgres mid-demo. Data lives on a persistent disk; acceptable for demos.
- **OTel Demo size.** Trimmed in P2-T2 to ~1 vCPU / 1.8 GiB of requests (~$0.02/hour on Spot).
- **Laptop capacity.** kind with the full stack starves a thermally throttled Mac (4 GB Docker VM). Keep the
  kind cluster down when not in use; verify heavier pieces (Chaos Mesh, Argo) on GKE if kind can't hold them.

## Exit checks

From PLAN.md:
- [x] `terraform apply` + an Argo CD sync rebuilds everything (P2-T9: `up.sh` from no cluster)
- [x] No keys in CI (Workload Identity Federation; no service account keys, no GitHub secrets)
- [x] All 5 v1 scenarios still pass on GKE (plus a bad deploy; cache_failure needed a second run, see Result)
- [x] Phase spend ≤ $8 (~$2), and `down.sh` leaves only the free always-on resources

## Result

Closed 2026-12-22 (planned 2027-02-28), ten tasks, about $2 of the $50 credit (billing reported $1.31 at
04:34Z with a few hours still to land; the phase limit was $8).

**What shipped**
- Two Terraform layers: an always-on layer at ~$0 (state, budget with a $45 billing cut-off, window reaper,
  VPC, Artifact Registry, Secret Manager, service accounts, CI federation) and a GKE window (one Spot
  `e2-standard-4`, ~$0.15/hour) opened by `up.sh` and closed by `down.sh`.
- Target system: the OpenTelemetry Demo trimmed to ~1 vCPU, Chaos Mesh scoped to its namespace, a fault catalog
  (`faults/`) of chaos experiments, demo flags and a bad rollout.
- Telemetry on Google Cloud: Cloud Trace, Logging and Managed Prometheus, SLOs S1–S5 with burn-rate alerts.
- Sentinel on Kubernetes: Kubernetes MCP server with a ServiceAccount limited to `otel-demo`; Docker socket,
  `services/`, `monitoring/` and Groq gone; Gemini Flash-Lite with Flash fallback, cost per incident and
  budgets (no LiteLLM, ADR-0007).
- Delivery: one Helm chart (backend and console, non-root, read-only root filesystems), Argo CD in an
  AppProject tracking a `deploy` branch that CI moves only after keyless image publishing; the console and
  API behind IAP on one HTTPS address; docker-compose for local development only.
- `docs/runbooks/rebuild.md`: empty project to a working window and back.

**Metrics**
- Live scenarios on a rebuilt environment, Sentinel in the cluster: detection 62–286 s, diagnosis correct
  6/6, remediation 6/6 after one cache_failure rerun; each pipeline < $0.01 of Gemini calls.
- 482 tests, 90 % coverage; images: backend 2.21 → 1.1 GB, console 298 MB.
- A window: ~25 min to open, ~12 min to close; the console's certificate 15–60 min.

**Changes from the plan**
- GKE Standard instead of Autopilot (ADR-0004): Chaos Mesh needs privileged pods.
- No LiteLLM (ADR-0007): supply-chain incidents and an `mcp` 2.x conflict; Claude stays off.
- Added: the window reaper (a forgotten window would cost more than a day's work), the reaper's load-balancer
  cleanup, the `deploy` branch and the AppProject (gaps found in P2-T8).
- nip.io and a window-only address instead of a domain or a kept IP (~$7/month saved).

**Lessons**
- Everything a cluster creates outside itself (disks, load balancers, addresses) outlives it: delete it
  through Kubernetes first, and give the reaper the same reach.
- GitOps needs the image to exist before the commit is deployable; "deploy what's on main" is not enough.
- Apply-then-patch on an auto-syncing Argo CD Application is a race; long Terraform applies need fresh tokens.
- The eval's guard (no injection without a readable incident list) turned a broken port-forward into a
  visible skip instead of a false result.
- The Strategist's action choice varies between runs (rollback vs restart for the same fault): Phase 3's
  Policy Guard and Strategist work start from that.
