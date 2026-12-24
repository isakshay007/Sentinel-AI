#!/usr/bin/env bash
# Run ml/spark/log_features.py on Dataproc Serverless (P4-T2): LogHub HDFS from the ML bucket and the demo's logs
# from BigQuery, outputs to the bucket and the sentinel_ml dataset. Smallest batch: a 4-core driver and two
# 4-core executors (12 DCU, about $0.72 an hour; the job takes minutes). 4 cores is the smallest size Dataproc
# Serverless allows, so the batch needs 12 vCPUs: all of the project's default CPUS_ALL_REGIONS quota. Run it with
# the GKE window closed (the node holds 4), or after raising that quota.
#
#   GCP_OWNER=<project owner's Google login> ml/spark/submit.sh [--no-demo-logs]
#
# LogHub must be in the bucket first: gs://<project>-ml/loghub/HDFS_v1/{HDFS.log,anomaly_label.csv}.
set -euo pipefail
: "${GCP_OWNER:?set GCP_OWNER to the Google login that owns the project}"
PROJECT=${GCP_PROJECT:-sentinel-ai-v2}
REGION=${GCP_REGION:-us-central1}
BUCKET="gs://${PROJECT}-ml"
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
export CLOUDSDK_CORE_ACCOUNT=$GCP_OWNER CLOUDSDK_CORE_PROJECT=$PROJECT

demo=(--demo-logs bigquery)
[ "${1:-}" = "--no-demo-logs" ] && demo=()

sha=$(git -C "$ROOT" rev-parse --short HEAD)
run="$(date -u +%Y%m%d-%H%M%S)-${sha}"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# Python path for the executors: ml/logs.py and Drain3 with its pure-Python dependencies, from the locked env.
site=$(cd "$ROOT" && uv run --group ml python -c "import drain3, os; print(os.path.dirname(os.path.dirname(drain3.__file__)))")
mkdir -p "$work/deps/ml"
cp "$ROOT/ml/__init__.py" "$ROOT/ml/logs.py" "$work/deps/ml/"
for pkg in drain3 jsonpickle cachetools; do cp -R "$site/$pkg" "$work/deps/"; done
(cd "$work/deps" && find . -name __pycache__ -prune -exec rm -rf {} + && zip -qr ../deps.zip .)

gcloud storage cp "$ROOT/ml/spark/log_features.py" "$work/deps.zip" "$BUCKET/code/$run/" --quiet

gcloud dataproc batches submit pyspark "$BUCKET/code/$run/log_features.py" \
  --project "$PROJECT" --region "$REGION" \
  --batch "log-features-$(echo "$run" | tr '[:upper:]' '[:lower:]')" \
  --version 2.2 \
  --subnet "sentinel-$REGION" \
  --service-account "sentinel-ml@${PROJECT}.iam.gserviceaccount.com" \
  --deps-bucket "$BUCKET/dataproc-staging" \
  --py-files "$BUCKET/code/$run/deps.zip" \
  --properties "spark.driver.cores=4,spark.executor.cores=4,spark.executor.instances=2,spark.dynamicAllocation.maxExecutors=2" \
  --labels "app=sentinel,task=p4-t2" \
  -- \
  --hdfs "$BUCKET/loghub/HDFS_v1/HDFS.log" \
  --hdfs-labels "$BUCKET/loghub/HDFS_v1/anomaly_label.csv" \
  "${demo[@]}" \
  --out "$BUCKET/features/$run" \
  --bq-project "$PROJECT" --bq-dataset sentinel_ml

echo "Outputs: $BUCKET/features/$run and BigQuery ${PROJECT}.sentinel_ml.{log_templates,hdfs_blocks,log_minutes}"
