#!/usr/bin/env bash
# Run the live subset (P5-T3) in an open target-only window: put this working tree's Sentinel into the cluster, then the
# six live scenarios several times. Argo CD is not involved: it deploys what is on `main`, and the evaluation is of the
# code about to be merged.
#
#   TARGET_ONLY=1 GCP_OWNER=... infra/env/up.sh
#   GCP_OWNER=<project owner's Google login> [RUNS=3] [SCENARIOS=memory_leak,cpu_spike] infra/env/live_subset.sh
#   infra/env/down.sh when the Job is done
#
# WATCH=0 only puts Sentinel there, blind and idle: allowed while the recorder still runs, to find out early that it starts.
set -euo pipefail
: "${GCP_OWNER:?set GCP_OWNER to the Google login that owns the project}"
PROJECT=${GCP_PROJECT:-sentinel-ai-v2}
REGION=${GCP_REGION:-us-central1}
ZONE=${GCP_ZONE:-us-central1-a}
RUNS=${RUNS:-3}
SCENARIOS=${SCENARIOS:-memory_leak,cpu_spike,kill_service,network_latency,cache_failure,bad_deployment}
WATCH=${WATCH:-1}
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
CTX="gke_${PROJECT}_${ZONE}_sentinel"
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
  --gcs-source-staging-dir "gs://$PROJECT-ml/tmp/cloudbuild" &
build=$!
if [ "$WATCH" = 1 ]; then # what injects the faults: the same tree plus kubectl
  gcloud builds submit "$ROOT" --region "$REGION" --config "$ROOT/docker/cloudbuild.recorder.yaml" \
    --substitutions "_IMAGE=$REGION-docker.pkg.dev/$PROJECT/sentinel/recorder,_TAG=$tag" \
    --service-account "projects/$PROJECT/serviceAccounts/sentinel-ml@$PROJECT.iam.gserviceaccount.com" \
    --gcs-source-staging-dir "gs://$PROJECT-ml/tmp/cloudbuild"
fi
wait $build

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

NAME=${NAME:-$tag} # give the name of an earlier start to go on with the runs it lacks
export STORE="gs://$PROJECT-ml/eval/live/$NAME" RUNS PROJECT SCENARIOS
export IMAGE="$REGION-docker.pkg.dev/$PROJECT/sentinel/recorder:$tag"
envsubst '${PROJECT}' <"$ROOT/deploy/eval/identity.yaml" | k apply -f -
gcloud secrets versions access latest --secret=db-password |
  k -n sentinel-eval create secret generic postgres --from-file=password=/dev/stdin --dry-run=client -o yaml | k apply -f -
k -n sentinel-eval delete job live-subset --ignore-not-found # a Job is immutable
envsubst '${IMAGE} ${PROJECT} ${RUNS} ${STORE} ${SCENARIOS}' <"$ROOT/deploy/eval/live.yaml" | k apply -f -
echo "Running in the cluster; the laptop may sleep. Follow: kubectl --context $CTX -n sentinel-eval logs -f job/live-subset"
echo "Each finished run: gcloud storage cat '$STORE/*' > data/evals/live.jsonl"

# Sentinel's own service levels and alerts, not the shop's: its faults are meant. Cloud Monitoring accepts them once
# Sentinel has sent its first metrics.
cd "$ROOT/infra/env"
fresh_token() {
  GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud config config-helper --force-auth-refresh --format='value(credential.access_token)')
  export GOOGLE_OAUTH_ACCESS_TOKEN
}
fresh_token
terraform init -input=false -backend-config="bucket=${PROJECT}-tfstate" >/dev/null
err=$(mktemp)
for attempt in $(seq 1 10); do
  fresh_token
  if terraform apply -input=false -auto-approve -var project_id="$PROJECT" -var region="$REGION" -var zone="$ZONE" \
    -var cluster=true -var alert_email="${ALERT_EMAIL:-$GCP_OWNER}" -var iap_user="$GCP_OWNER" \
    -var slos=false -var sentinel_slos=true >/dev/null 2>"$err"; then
    echo "Sentinel's service levels exist"
    exit 0
  fi
  echo "no metrics of Sentinel yet (attempt $attempt)"
  sleep 60
done
cat "$err" >&2
exit 1
