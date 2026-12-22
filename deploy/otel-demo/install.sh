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
# A release record is ~0.5 MB; if the link drops it mid-upgrade, helm leaves the release "pending" and refuses
# every later upgrade. Roll such a release back before retrying.
# --skip-schema-validation: the chart's schema allows only httpGet probes, but payment speaks gRPC and Valkey
# its own protocol, so values.yaml gives them TCP readiness probes; the template copies probes verbatim.
unlock() {
  local status
  # `|| true`: on a fresh cluster there is no release yet, and helm's error would end the script (set -e, pipefail)
  status=$(helm status otel-demo --kube-context "$CTX" -n otel-demo 2>/dev/null | awk '/^STATUS:/ {print $2}' || true)
  case "$status" in pending-*) helm rollback otel-demo --kube-context "$CTX" -n otel-demo --wait --timeout 5m || true ;; esac
}

for attempt in 1 2 3; do
  unlock
  if helm upgrade --install otel-demo opentelemetry-demo \
    --repo https://open-telemetry.github.io/opentelemetry-helm-charts --version "$CHART_VERSION" \
    --kube-context "$CTX" --namespace otel-demo --create-namespace \
    "${values[@]}" --force-conflicts --history-max 3 --wait --timeout 15m \
    --skip-schema-validation; then
    break
  fi
  [ "$attempt" -eq 3 ] && exit 1
  echo "helm install failed (attempt $attempt); retrying in 15 s" >&2
  sleep 15
done
kubectl --context "$CTX" -n otel-demo get pods
