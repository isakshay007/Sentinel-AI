#!/usr/bin/env bash
# Build the ml image (docker/Dockerfile.ml) on Cloud Build as the sentinel-ml account and push it to Artifact
# Registry as sentinel/ml:<git sha>-<time> and :latest. Prints the tagged image. No cluster needed.
#
#   GCP_OWNER=<project owner's Google login> infra/env/build_ml_image.sh
set -euo pipefail
: "${GCP_OWNER:?set GCP_OWNER to the Google login that owns the project}"
PROJECT=${GCP_PROJECT:-sentinel-ai-v2}
REGION=${GCP_REGION:-us-central1}
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
export CLOUDSDK_CORE_ACCOUNT=$GCP_OWNER CLOUDSDK_CORE_PROJECT=$PROJECT
IMAGE="$REGION-docker.pkg.dev/$PROJECT/sentinel/ml"
TAG="$(git -C "$ROOT" rev-parse --short HEAD)-$(date -u +%Y%m%d%H%M)"
gcloud builds submit "$ROOT" --region "$REGION" --config "$ROOT/docker/cloudbuild.ml.yaml" \
  --substitutions "_IMAGE=$IMAGE,_TAG=$TAG" \
  --service-account "projects/$PROJECT/serviceAccounts/sentinel-ml@$PROJECT.iam.gserviceaccount.com" \
  --gcs-source-staging-dir "gs://$PROJECT-ml/tmp/cloudbuild" >&2
echo "$IMAGE:$TAG"
