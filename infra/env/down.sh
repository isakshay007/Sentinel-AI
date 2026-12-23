#!/usr/bin/env bash
# Close a GKE work window: delete workloads (so their disks are deleted too), remove the cluster, then
# check that nothing billable is left. Safe to run when no cluster exists.
#
#   GCP_OWNER=<project owner's Google login> infra/env/down.sh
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

pvc_disks() { gcloud compute disks list --filter="name~^pvc-" --format="value(name)"; }

if gcloud container clusters describe sentinel --zone "$ZONE" >/dev/null 2>&1; then
  gcloud container clusters get-credentials sentinel --zone "$ZONE" >/dev/null 2>&1
  # Incidents live in the window's Postgres, deleted below: export the last of them to BigQuery first (P4-T1).
  # Best effort: a window without the CronJob (or a failed export) still closes. Metrics can be exported later.
  if kubectl --context "$CTX" -n sentinel get cronjob ml-export >/dev/null 2>&1; then
    job="ml-export-final-$(date +%s)"
    kubectl --context "$CTX" -n sentinel create job "$job" --from=cronjob/ml-export >/dev/null &&
      kubectl --context "$CTX" -n sentinel wait --for=condition=complete "job/$job" --timeout=8m ||
      echo "warning: the final export did not finish; incidents since the last CronJob run are not in BigQuery"
  fi
  # Stop Argo CD from recreating what is deleted below (no finalizer: deleting the Application deletes nothing).
  # Skipped when Argo CD never got installed (an up.sh that stopped early): the resource type does not exist.
  if kubectl --context "$CTX" get crd applications.argoproj.io >/dev/null 2>&1; then
    kubectl --context "$CTX" -n argocd delete application sentinel --ignore-not-found --wait=true
  fi
  # The console's load balancer outlives a deleted cluster. Deleting the Ingress first lets GKE remove it
  # (forwarding rule, proxies, URL map, backends, certificate) and release the address for Terraform.
  kubectl --context "$CTX" -n sentinel delete ingress sentinel --ignore-not-found --wait=true --timeout=10m
  # Persistent volumes outlive a deleted cluster; deleting the namespace deletes their disks first.
  kubectl --context "$CTX" delete namespace sentinel otel-demo --ignore-not-found --wait=true --timeout=10m
  for _ in $(seq 1 30); do
    [ -z "$(pvc_disks)" ] && break
    sleep 10
  done
fi

cd "$ROOT/infra/env"
terraform init -input=false -backend-config="bucket=${PROJECT}-tfstate" >/dev/null
fresh_token
terraform apply -input=false -auto-approve -var project_id="$PROJECT" -var region="$REGION" -var zone="$ZONE" -var cluster=false
kubectl config delete-context "$CTX" >/dev/null 2>&1 || true

echo "Checking for anything billable left behind..."
left=0
for kind in "disks" "forwarding-rules" "addresses" "instances"; do
  items=$(gcloud compute "$kind" list --format="value(name)")
  if [ -n "$items" ]; then
    echo "LEFT OVER compute $kind: $items"
    left=1
  fi
done
if [ "$left" -eq 0 ]; then
  echo "Window closed at $(date -u +%FT%TZ). Nothing billable left."
else
  echo "Delete the items above (they cost credit while they exist)." >&2
  exit 1
fi
