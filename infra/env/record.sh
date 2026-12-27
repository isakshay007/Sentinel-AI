#!/usr/bin/env bash
# Record evaluation scenarios in an open target-only window (P5-T1): build the recorder image on Cloud Build, start
# the Job. It records what is missing in gs://<project>-ml/eval/recordings/v1/ and stops before the window ends, so
# the same command in the next window goes on where this one stopped.
#
#   TARGET_ONLY=1 GCP_OWNER=... infra/env/up.sh
#   GCP_OWNER=<project owner's Google login> [HOURS=9] infra/env/record.sh
#   infra/env/down.sh when the Job is done
set -euo pipefail
: "${GCP_OWNER:?set GCP_OWNER to the Google login that owns the project}"
export PROJECT=${GCP_PROJECT:-sentinel-ai-v2}
REGION=${GCP_REGION:-us-central1}
ZONE=${GCP_ZONE:-us-central1-a}
HOURS=${HOURS:-9} # from the cluster's creation; the window reaper deletes it after 10
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
CTX="gke_${PROJECT}_${ZONE}_sentinel"
export CLOUDSDK_CORE_ACCOUNT=$GCP_OWNER CLOUDSDK_CORE_PROJECT=$PROJECT

created=$(gcloud container clusters describe sentinel --zone "$ZONE" --format='value(createTime)')
UNTIL=$(python3 -c 'import sys,datetime as d; print((d.datetime.fromisoformat(sys.argv[1].replace("Z","+00:00")) + d.timedelta(hours=float(sys.argv[2]))).isoformat())' "$created" "$HOURS")
export UNTIL
repo="$REGION-docker.pkg.dev/$PROJECT/sentinel/recorder"
tag="$(git -C "$ROOT" rev-parse --short HEAD)-$(date -u +%Y%m%d%H%M)"
export IMAGE="$repo:$tag"
gcloud builds submit "$ROOT" --region "$REGION" --config "$ROOT/docker/cloudbuild.recorder.yaml" \
  --substitutions "_IMAGE=$repo,_TAG=$tag" \
  --service-account "projects/$PROJECT/serviceAccounts/sentinel-ml@$PROJECT.iam.gserviceaccount.com" \
  --gcs-source-staging-dir "gs://$PROJECT-ml/tmp/cloudbuild"

kubectl --context "$CTX" -n sentinel-eval delete job recorder --ignore-not-found 2>/dev/null || true # a Job is immutable
envsubst '${PROJECT}' <"$ROOT/deploy/eval/identity.yaml" | kubectl --context "$CTX" apply -f -
envsubst '${IMAGE} ${PROJECT} ${UNTIL}' <"$ROOT/deploy/eval/recorder.yaml" | kubectl --context "$CTX" apply -f -
echo "Recording until $UNTIL. Follow: kubectl --context $CTX -n sentinel-eval logs -f job/recorder"
