# ADR-0004: GKE Standard (one Spot node) instead of Autopilot

Date: 2026-12-21 · Status: accepted · Amends: ADR-0002 (platform row), ADR-0003 (cluster type)

## Context
P2-T3 needs realistic faults for Sentinel to detect and fix. Chaos Mesh injects network, CPU, memory and
disk faults through `chaos-daemon`, a privileged DaemonSet that mounts the container runtime socket.
GKE Autopilot rejects privileged containers and hostPath mounts outside `/var/log` (P2-T2 already hit
this with the collector DaemonSet), so on Autopilot Chaos Mesh is limited to killing or pausing pods.

## Options
1. **Autopilot, no Chaos Mesh.** Faults from the demo's flagd flags, pod kills and bad rollouts only.
   Leanest, but no infrastructure-level faults (latency, packet loss, resource stress).
2. **Autopilot, Chaos Mesh without its daemon.** Pod kill/failure plus Chaos Mesh scheduling. Thin value for
   a whole extra tool.
3. **GKE Standard, zonal, one Spot node pool.** Full Chaos Mesh. Same free-tier treatment for the cluster fee
   (one zonal cluster per billing account), and we pay for the node instead of pod requests.

## Decision
Option 3. Cluster `sentinel` in `us-central1-a`, default node pool removed, one node pool of
**1 × e2-standard-4 Spot** (4 vCPU, 16 GB, 30 GB balanced boot disk), node auto-repair and auto-upgrade,
Workload Identity, Shielded nodes, least-privilege node service account (unchanged from P2-T1).

## Why
- Faults Sentinel must handle include network latency and resource exhaustion (v1 fault types
  `network_latency`, `cpu_spike`, `memory_leak`); injecting them at the infrastructure level, not only inside
  the app, makes the diagnostician's job realistic.
- Cost: ~$0.04/hour for the Spot node plus ~$0.004/hour for its disk, versus ~$0.03/hour of Autopilot Spot
  pod requests for the same workloads. Over a phase of short windows the difference is cents.
- Chaos Mesh's daemon, GKE Sandbox (gVisor) in phase 8 and privileged debugging all work on Standard.

## Consequences
- We size the node ourselves. The demo, Postgres, Chaos Mesh and system pods fit on one e2-standard-4
  with room for Sentinel; a second node is one variable away.
- One Spot node means a preemption restarts everything at once. Acceptable for short work windows;
  `up.sh` can simply be run again.
- Pod-level Spot scheduling (`cloud.google.com/gke-spot` node selectors) still matches: GKE labels Spot
  nodes the same way.
- STACK.md platform row now says GKE Standard. Autopilot-specific workarounds from P2-T2 (explicit requests on
  every container, collector as a Deployment) stay: they are still good practice and keep kind and GKE alike.
