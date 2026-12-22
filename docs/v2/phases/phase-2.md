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
- [ ] `terraform apply` + an Argo CD sync rebuilds everything
- [ ] No keys in CI
- [ ] All 5 v1 scenarios still pass on GKE
- [ ] Phase spend ≤ $8, and `down.sh` leaves only the free always-on resources

## Result

Written at /finish-phase.
