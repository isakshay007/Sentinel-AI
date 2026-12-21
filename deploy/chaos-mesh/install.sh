#!/usr/bin/env bash
# Install or upgrade Chaos Mesh, limited to the otel-demo namespace.
#   deploy/chaos-mesh/install.sh <kube-context>
set -euo pipefail
CTX=${1:?usage: install.sh <kube-context>}
CHART_VERSION=2.8.10
DIR=$(cd "$(dirname "$0")" && pwd)

# Retried: helm is idempotent, and a flaky link to the API server ("tls: bad record MAC") has failed installs.
for attempt in 1 2 3; do
  if helm upgrade --install chaos-mesh chaos-mesh \
    --repo https://charts.chaos-mesh.org --version "$CHART_VERSION" \
    --kube-context "$CTX" --namespace chaos-mesh --create-namespace \
    -f "$DIR/values.yaml" --wait --timeout 10m; then
    break
  fi
  [ "$attempt" -eq 3 ] && exit 1
  echo "helm install failed (attempt $attempt); retrying in 15 s" >&2
  sleep 15
done
kubectl --context "$CTX" -n chaos-mesh get pods
