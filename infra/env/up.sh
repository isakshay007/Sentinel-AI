#!/usr/bin/env bash
# Open a GKE work window: create the Autopilot cluster; deploy Postgres and the OTel Demo on Spot capacity.
# Every window costs credit (ADR-0003). Close it with infra/env/down.sh as soon as you are done.
#
#   GCP_OWNER=<project owner's Google login> infra/env/up.sh
set -euo pipefail
: "${GCP_OWNER:?set GCP_OWNER to the Google login that owns the project}"
PROJECT=${GCP_PROJECT:-sentinel-ai-v2}
REGION=${GCP_REGION:-us-central1}
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
CTX="gke_${PROJECT}_${REGION}_sentinel"
export CLOUDSDK_CORE_ACCOUNT=$GCP_OWNER CLOUDSDK_CORE_PROJECT=$PROJECT
GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token)
export GOOGLE_OAUTH_ACCESS_TOKEN

cd "$ROOT/infra/env"
terraform init -input=false -backend-config="bucket=${PROJECT}-tfstate" >/dev/null
terraform apply -input=false -auto-approve -var project_id="$PROJECT" -var region="$REGION" -var cluster=true

gcloud container clusters get-credentials sentinel --region "$REGION"
kubectl --context "$CTX" create namespace sentinel --dry-run=client -o yaml | kubectl --context "$CTX" apply -f -
gcloud secrets versions access latest --secret=db-password |
  kubectl --context "$CTX" -n sentinel create secret generic postgres --from-file=password=/dev/stdin \
    --dry-run=client -o yaml | kubectl --context "$CTX" apply -f -
kubectl --context "$CTX" apply -k "$ROOT/deploy/k8s/overlays/gke"
kubectl --context "$CTX" -n sentinel rollout status statefulset/postgres --timeout=15m
"$ROOT/deploy/otel-demo/install.sh" "$CTX" gke

echo "Window open since $(date -u +%FT%TZ). Smoke checks: scripts/k8s_smoke.sh $CTX; scripts/otel_demo_smoke.sh $CTX"
echo "Close it with: GCP_OWNER=$GCP_OWNER infra/env/down.sh"
