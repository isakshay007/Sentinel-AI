#!/usr/bin/env bash
# Run the live subset (P5-T3) in an open target-only window: put this working tree's Sentinel into the cluster, then the
# six live scenarios several times. Argo CD is not involved: it deploys what is on `main`, and the evaluation is of the
# code about to be merged.
#
#   TARGET_ONLY=1 GCP_OWNER=... infra/env/up.sh
#   GCP_OWNER=<project owner's Google login> [RUNS=3] [OUT=data/evals/live.jsonl] infra/env/live_subset.sh
#   infra/env/down.sh when it is done
#
# WATCH=0 only puts Sentinel there, blind and idle: allowed while the recorder still runs, to find out early that it starts.
set -euo pipefail
: "${GCP_OWNER:?set GCP_OWNER to the Google login that owns the project}"
PROJECT=${GCP_PROJECT:-sentinel-ai-v2}
REGION=${GCP_REGION:-us-central1}
ZONE=${GCP_ZONE:-us-central1-a}
RUNS=${RUNS:-3}
WATCH=${WATCH:-1}
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
OUT=${OUT:-$ROOT/data/evals/live.jsonl}
CTX="gke_${PROJECT}_${ZONE}_sentinel"
API=18000 PG=15432
export CLOUDSDK_CORE_ACCOUNT=$GCP_OWNER CLOUDSDK_CORE_PROJECT=$PROJECT
k() { kubectl --context "$CTX" "$@"; }

# Sentinel has to be the only one that touches the demo
if [ "$WATCH" = 1 ] && [ -n "$(k -n sentinel-eval get job recorder -o jsonpath='{.status.active}' 2>/dev/null)" ]; then
  echo "The recorder is still running: its faults would mix with these" >&2
  exit 1
fi

repo="$REGION-docker.pkg.dev/$PROJECT/sentinel/backend"
tag="eval-$(git -C "$ROOT" rev-parse --short HEAD)-$(date -u +%Y%m%d%H%M)"
gcloud builds submit "$ROOT" --region "$REGION" --config "$ROOT/docker/cloudbuild.backend.yaml" \
  --substitutions "_IMAGE=$repo,_TAG=$tag" \
  --service-account "projects/$PROJECT/serviceAccounts/sentinel-ml@$PROJECT.iam.gserviceaccount.com" \
  --gcs-source-staging-dir "gs://$PROJECT-ml/tmp/cloudbuild"

k create namespace sentinel --dry-run=client -o yaml | k apply -f -
gcloud secrets versions access latest --secret=db-password |
  k -n sentinel create secret generic postgres --from-file=password=/dev/stdin --dry-run=client -o yaml | k apply -f -
k apply -k "$ROOT/deploy/k8s/overlays/gke"
k -n sentinel rollout status statefulset/postgres --timeout=15m
"$ROOT/deploy/argo-rollouts/install.sh" "$CTX"
# The chart's defaults: no Slack, no rollback pull requests, no public address. The console has no image for this tag.
helm upgrade --install sentinel "$ROOT/deploy/helm/sentinel" --kube-context "$CTX" -n sentinel --set image.tag="$tag" \
  --set watcher.enabled="$([ "$WATCH" = 1 ] && echo true || echo false)" --set mlExport.enabled="$([ "$WATCH" = 1 ] && echo true || echo false)"
k -n sentinel scale deploy/sentinel-console --replicas=0
k -n sentinel wait rollout/sentinel-backend --for=jsonpath='{.status.phase}'=Healthy --timeout=10m
[ "$WATCH" = 1 ] || { echo "Sentinel runs without its Watcher: $tag"; exit 0; }

forward() { while true; do k -n sentinel port-forward "$1" "$2" >/dev/null 2>&1 || true; sleep 1; done; }
forward svc/sentinel-backend "$API:8000" & A=$!
forward svc/postgres "$PG:5432" & B=$!
trap 'kill $A $B 2>/dev/null; pkill -P $A 2>/dev/null; pkill -P $B 2>/dev/null; true' EXIT
for _ in $(seq 1 60); do curl -fs -o /dev/null "http://localhost:$API/health" && break; sleep 2; done

password=$(gcloud secrets versions access latest --secret=db-password)
export DATABASE_URL="postgresql://sentinel:${password}@localhost:$PG/sentinelai" SENTINEL_GCP_PROJECT=$PROJECT
cd "$ROOT"
uv run --group eval python -m evaluation.live_eval --context "$CTX" --api-base "http://localhost:$API" \
  --runs "$RUNS" --outcomes "$OUT"
