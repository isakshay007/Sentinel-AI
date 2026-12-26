#!/usr/bin/env bash
# Install or upgrade the Argo Rollouts controller (P6-T4), before anything that contains a Rollout.
#   deploy/argo-rollouts/install.sh <kube-context>
set -euo pipefail
CTX=${1:?usage: install.sh <kube-context>}
CHART_VERSION=2.44.2 # Argo Rollouts v1.11.0
DIR=$(cd "$(dirname "$0")" && pwd)

for attempt in 1 2 3; do
  if helm upgrade --install argo-rollouts argo-rollouts --repo https://argoproj.github.io/argo-helm \
    --version "$CHART_VERSION" --kube-context "$CTX" -n argo-rollouts --create-namespace -f "$DIR/values.yaml" \
    --history-max 3 --wait --timeout 10m; then
    exit 0
  fi
  [ "$attempt" -eq 3 ] && exit 1
  echo "Argo Rollouts install failed (attempt $attempt); retrying in 20 s" >&2
  sleep 20
done
