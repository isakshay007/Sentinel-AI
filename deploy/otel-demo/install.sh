#!/usr/bin/env bash
# Install or upgrade the trimmed OpenTelemetry Demo (the system Sentinel watches and fixes).
#   deploy/otel-demo/install.sh <kube-context> <kind|gke>
set -euo pipefail
CTX=${1:?usage: install.sh <kube-context> <kind|gke>}
TARGET=${2:?usage: install.sh <kube-context> <kind|gke>}
CHART_VERSION=0.43.1 # demo 3.2.0
DIR=$(cd "$(dirname "$0")" && pwd)

values=(-f "$DIR/values.yaml")
case "$TARGET" in
  kind) ;;
  gke) values+=(-f "$DIR/values-gke.yaml") ;;
  *) echo "target must be kind or gke" >&2; exit 2 ;;
esac

# Retried: helm is idempotent, and a flaky link to the API server ("tls: bad record MAC") has failed installs.
# --force-conflicts: `python -m faults` patches the flag ConfigMap; a reinstall resets flags to the defaults.
for attempt in 1 2 3; do
  if helm upgrade --install otel-demo opentelemetry-demo \
    --repo https://open-telemetry.github.io/opentelemetry-helm-charts --version "$CHART_VERSION" \
    --kube-context "$CTX" --namespace otel-demo --create-namespace \
    "${values[@]}" --force-conflicts --wait --timeout 15m; then
    break
  fi
  [ "$attempt" -eq 3 ] && exit 1
  echo "helm install failed (attempt $attempt); retrying in 15 s" >&2
  sleep 15
done
kubectl --context "$CTX" -n otel-demo get pods
