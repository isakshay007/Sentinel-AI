#!/usr/bin/env bash
# Open a GKE work window: create the cluster (one Spot node, ADR-0004); deploy Postgres, the OTel Demo,
# Chaos Mesh and Argo CD, which deploys Sentinel from branch `deploy` (P2-T7, P2-T9) and, once the owner's IAP OAuth client is in
# Secret Manager, serves the console at https://<address with dashes>.nip.io behind IAP (P2-T8).
# Every window costs credit (ADR-0003). Close it with infra/env/down.sh as soon as you are done.
#
#   GCP_OWNER=<project owner's Google login> infra/env/up.sh
#   TARGET_ONLY=1 GCP_OWNER=... infra/env/up.sh   # a data window (P4-T1): the demo and Chaos Mesh, no Sentinel,
#                                                 # so injected faults run their full time (python -m ml.collect)
set -euo pipefail
: "${GCP_OWNER:?set GCP_OWNER to the Google login that owns the project}"
PROJECT=${GCP_PROJECT:-sentinel-ai-v2}
REGION=${GCP_REGION:-us-central1}
ZONE=${GCP_ZONE:-us-central1-a}
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
CTX="gke_${PROJECT}_${ZONE}_sentinel"
export CLOUDSDK_CORE_ACCOUNT=$GCP_OWNER CLOUDSDK_CORE_PROJECT=$PROJECT
# Terraform authenticates with a plain access token. gcloud may hand back a cached one with minutes left, and a
# cluster apply runs longer than that (P2-T9 hit a 401 mid-apply): force a fresh one-hour token per apply.
fresh_token() {
  GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud config config-helper --force-auth-refresh --format='value(credential.access_token)')
  export GOOGLE_OAUTH_ACCESS_TOKEN
}
fresh_token

cd "$ROOT/infra/env"
terraform init -input=false -backend-config="bucket=${PROJECT}-tfstate" >/dev/null
tf_apply() {
  fresh_token
  terraform -chdir="$ROOT/infra/env" apply -input=false -auto-approve -var project_id="$PROJECT" -var region="$REGION" \
    -var zone="$ZONE" -var cluster=true -var alert_email="${ALERT_EMAIL:-$GCP_OWNER}" -var iap_user="$GCP_OWNER" "$@"
}
tf_apply -var slos=false

gcloud container clusters get-credentials sentinel --zone "$ZONE"
if [ "${TARGET_ONLY:-0}" = 1 ]; then
  "$ROOT/deploy/otel-demo/install.sh" "$CTX" gke
  "$ROOT/deploy/chaos-mesh/install.sh" "$CTX"
  echo "Data window open since $(date -u +%FT%TZ): the demo and Chaos Mesh only, no Sentinel, no public address."
  echo "Collect: uv run python -m ml.collect --context $CTX"
  echo "Close it with: GCP_OWNER=$GCP_OWNER infra/env/down.sh"
  exit 0
fi
kubectl --context "$CTX" create namespace sentinel --dry-run=client -o yaml | kubectl --context "$CTX" apply -f -
gcloud secrets versions access latest --secret=db-password |
  kubectl --context "$CTX" -n sentinel create secret generic postgres --from-file=password=/dev/stdin \
    --dry-run=client -o yaml | kubectl --context "$CTX" apply -f -
# The console's IAP OAuth client (docs/v2/tasks/P2-T8.md). Without it there is no Ingress, so no public address
# (fail closed): the backend still runs and acts; only the console has no address. The values go from Secret Manager to the cluster
# through pipes, never through arguments or files.
HOST=""
has_version() { [ -n "$(gcloud secrets versions list "$1" --filter=state:ENABLED --limit=1 --format='value(name)' 2>/dev/null)" ]; }
if has_version iap-client-id && has_version iap-client-secret; then
  kubectl --context "$CTX" -n sentinel create secret generic iap-oauth \
    --from-file=client_id=<(gcloud secrets versions access latest --secret=iap-client-id | tr -d "[:space:]") \
    --from-file=client_secret=<(gcloud secrets versions access latest --secret=iap-client-secret | tr -d "[:space:]") \
    --dry-run=client -o yaml | kubectl --context "$CTX" apply -f -
  HOST="$(terraform output -raw console_ip | tr . -).nip.io"
else
  echo "No IAP OAuth client in Secret Manager (iap-client-id, iap-client-secret): the console stays private." >&2
fi
kubectl --context "$CTX" apply -k "$ROOT/deploy/k8s/overlays/gke"
kubectl --context "$CTX" -n sentinel rollout status statefulset/postgres --timeout=15m
"$ROOT/deploy/otel-demo/install.sh" "$CTX" gke
"$ROOT/deploy/chaos-mesh/install.sh" "$CTX"
"$ROOT/deploy/argo-rollouts/install.sh" "$CTX" # Sentinel's backend is a Rollout (P6-T4)
# Argo CD deploys Sentinel (deploy/helm/sentinel: backend, console, ServiceAccount, Role, and with a host the
# Ingress) from branch `deploy`; after the demo, whose namespace holds the Role.
"$ROOT/deploy/argocd/install.sh" "$CTX" "$HOST"

# SLOs and burn-rate alerts (infra/env/observability.tf): Cloud Monitoring accepts an SLO only once the demo's
# span metrics exist in Managed Prometheus, a minute or two after the collector starts exporting.
err=$(mktemp)
for attempt in $(seq 1 10); do
  if tf_apply -var slos=true -var sentinel_slos=true >/dev/null 2>"$err"; then
    echo "SLOs and alerts created"
    break
  fi
  [ "$attempt" -eq 10 ] && { cat "$err" >&2; exit 1; }
  echo "SLO metrics not in Managed Prometheus yet (attempt $attempt); retrying in 60 s"
  sleep 60
done

echo "Window open since $(date -u +%FT%TZ). Smoke checks: scripts/k8s_smoke.sh $CTX; scripts/otel_demo_smoke.sh $CTX"
if [ -n "$HOST" ]; then
  echo "Console: https://$HOST (IAP, $GCP_OWNER only); the certificate takes 15-60 min after the Ingress appears."
else
  echo "Console: no public address without the IAP OAuth client (docs/v2/tasks/P2-T8.md)."
fi
created=$(gcloud container clusters describe sentinel --zone "$ZONE" --format='value(createTime)')
echo "Close it with: GCP_OWNER=$GCP_OWNER infra/env/down.sh"
echo "Safety net: the window reaper deletes the cluster 10 hours after ${created} (infra/window_reaper)."
