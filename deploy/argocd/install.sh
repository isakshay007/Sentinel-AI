#!/usr/bin/env bash
# Install or upgrade Argo CD and Sentinel's Application (P2-T7).
#   deploy/argocd/install.sh <kube-context>
set -euo pipefail
CTX=${1:?usage: install.sh <kube-context>}
CHART_VERSION=10.20.12 # Argo CD v3.6.6
DIR=$(cd "$(dirname "$0")" && pwd)

for attempt in 1 2 3; do
  if helm upgrade --install argocd argo-cd --repo https://argoproj.github.io/argo-helm --version "$CHART_VERSION" \
    --kube-context "$CTX" -n argocd --create-namespace -f "$DIR/values.yaml" --history-max 3 --wait --timeout 10m; then
    break
  fi
  [ "$attempt" -eq 3 ] && exit 1
  echo "Argo CD install failed (attempt $attempt); retrying in 20 s" >&2
  sleep 20
done
kubectl --context "$CTX" apply -f "$DIR/sentinel.yaml"
echo "Argo CD UI: kubectl --context $CTX -n argocd port-forward svc/argocd-server 8080:80"
echo "Admin password: kubectl --context $CTX -n argocd get secret argocd-initial-admin-secret -o jsonpath='{.data.password}' | base64 -d"
