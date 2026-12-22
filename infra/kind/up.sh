#!/usr/bin/env bash
# Local cluster: create kind cluster "sentinel" (if missing), deploy Postgres + pgvector and the OTel Demo.
# Remove it with: kind delete cluster --name sentinel
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
CTX=kind-sentinel

kind get clusters 2>/dev/null | grep -qx sentinel ||
  kind create cluster --config "$ROOT/infra/kind/cluster.yaml" --wait 2m

kubectl --context "$CTX" create namespace sentinel --dry-run=client -o yaml | kubectl --context "$CTX" apply -f -
# Random local password, created once; never stored in git.
if ! kubectl --context "$CTX" -n sentinel get secret postgres >/dev/null 2>&1; then
  openssl rand -hex 16 | tr -d '\n' |
    kubectl --context "$CTX" -n sentinel create secret generic postgres --from-file=password=/dev/stdin
fi
kubectl --context "$CTX" apply -k "$ROOT/deploy/k8s/overlays/kind"
kubectl --context "$CTX" -n sentinel rollout status statefulset/postgres --timeout=5m
"$ROOT/deploy/otel-demo/install.sh" "$CTX" kind
# Sentinel's ServiceAccount and Role from its chart (no Argo CD on kind; the backend runs on the laptop)
helm template sentinel "$ROOT/deploy/helm/sentinel" -n sentinel --set image.tag=local \
  --show-only templates/serviceaccount.yaml --show-only templates/rbac.yaml | kubectl --context "$CTX" apply -f -
"$ROOT/deploy/chaos-mesh/install.sh" "$CTX"
echo "kind cluster ready. Smoke checks: scripts/k8s_smoke.sh $CTX; scripts/otel_demo_smoke.sh $CTX"
