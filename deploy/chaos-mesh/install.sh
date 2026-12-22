#!/usr/bin/env bash
# Install or upgrade Chaos Mesh, limited to the otel-demo namespace.
#   deploy/chaos-mesh/install.sh <kube-context>
set -euo pipefail
CTX=${1:?usage: install.sh <kube-context>}
CHART_VERSION=2.8.10
REPO=https://charts.chaos-mesh.org
DIR=$(cd "$(dirname "$0")" && pwd)

# A flaky link to the API server ("tls: bad record MAC") drops large requests. The chart's CRDs reach 1.3 MB
# and helm sends them in one go, so they are applied one file at a time with retries, then helm skips them.
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
helm pull chaos-mesh --repo "$REPO" --version "$CHART_VERSION" --untar -d "$tmp"
for crd in "$tmp"/chaos-mesh/crds/*.yaml; do
  for attempt in 1 2 3 4 5; do
    if kubectl --context "$CTX" apply --server-side --force-conflicts -f "$crd" >/dev/null; then
      break
    fi
    [ "$attempt" -eq 5 ] && exit 1
    echo "CRD $(basename "$crd") failed (attempt $attempt); retrying" >&2
    sleep 5
  done
done

# A release record is ~0.5 MB; if the link drops it mid-upgrade, helm leaves the release "pending" and refuses
# every later upgrade. Roll such a release back before retrying.
unlock() {
  local status
  # `|| true`: on a fresh cluster there is no release yet, and helm's error would end the script (set -e, pipefail)
  status=$(helm status chaos-mesh --kube-context "$CTX" -n chaos-mesh 2>/dev/null | awk '/^STATUS:/ {print $2}' || true)
  case "$status" in pending-*) helm rollback chaos-mesh --kube-context "$CTX" -n chaos-mesh --wait --timeout 5m || true ;; esac
}

for attempt in 1 2 3; do
  unlock
  if helm upgrade --install chaos-mesh "$tmp/chaos-mesh" --skip-crds \
    --kube-context "$CTX" --namespace chaos-mesh --create-namespace \
    -f "$DIR/values.yaml" --history-max 3 --wait --timeout 10m; then
    break
  fi
  [ "$attempt" -eq 3 ] && exit 1
  echo "helm install failed (attempt $attempt); retrying in 15 s" >&2
  sleep 15
done
kubectl --context "$CTX" -n chaos-mesh get pods
