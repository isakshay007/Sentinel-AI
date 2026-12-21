# ADR-0005: Kubernetes Python client and Google Cloud telemetry readers

Date: 2026-12-21 · Status: accepted · Amends: STACK.md (libraries)

## Context
P2-T5 retargets Sentinel from 3 Flask services in Docker Compose to the OpenTelemetry Demo on Kubernetes.
Sentinel must (1) read and act on workloads through the Kubernetes API with scoped RBAC instead of the Docker
SDK and the host's `docker.sock`, and (2) read metrics and logs from Google Cloud (Managed Service for
Prometheus, Cloud Logging) instead of a self-run Prometheus and Loki. STACK.md names the APIs but not the
client libraries, and the lean-stack rule needs an ADR for each new dependency.

## Options
1. **Official `kubernetes` client + `google-auth`, REST over the existing `httpx`.** Two libraries. The
   Kubernetes client is already installed (chromadb depends on it); `google-auth` supplies tokens (Application
   Default Credentials, Workload Identity on GKE).
2. **Google Cloud client SDKs** (`google-cloud-monitoring`, `google-cloud-logging`) plus the Kubernetes client.
   Three heavier libraries with gRPC stacks, for two REST calls.
3. **`kubectl` subprocesses** for Kubernetes, as `faults/` does. Fine for a CLI, but an agent tool needs typed
   results, timeouts and errors, not parsed text, and the backend image would need `kubectl`.

## Decision
Option 1. `kubernetes` for every Kubernetes call Sentinel makes; `google-auth` for tokens; PromQL against
Managed Prometheus's Prometheus-compatible HTTP API and Cloud Logging's `entries:list`, both through `httpx`.
Locally, tokens come from Application Default Credentials, or the `gcloud` CLI's login when ADC is not set up.

Live telemetry comes only from Google Cloud, so Sentinel observes the shop on GKE. On kind the collector keeps
telemetry local (P2-T4), and Sentinel runs on unit tests and replay fixtures there.

## Why
- PromQL keeps the queries portable: the same strings work on any Prometheus-compatible backend.
- Container CPU and memory come from GKE's free system metrics, queryable with PromQL in the same API, so no
  extra billed samples are needed for them.
- `faults/` keeps `kubectl`: it is an operator CLI, not an agent tool, and the user already has `kubectl`.

## Consequences
- `docker` and `redis` leave `pyproject.toml`; `kubernetes` and `google-auth` become direct dependencies.
- A Kubernetes ServiceAccount `sentinel` with a Role in `otel-demo` defines what Sentinel can do; local runs use
  a short-lived token for it (`scripts/sentinel_kubeconfig.sh`), never the owner's admin credentials.
- Running the live scenarios needs a GKE window.
