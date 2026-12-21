#!/usr/bin/env bash
# Smoke check for Postgres in a cluster: migrations apply and pgvector works.
#   scripts/k8s_smoke.sh <kube-context>     e.g. kind-sentinel
set -euo pipefail
CTX=${1:?usage: scripts/k8s_smoke.sh <kube-context>}
PORT=${PORT:-15432}
ROOT=$(cd "$(dirname "$0")/.." && pwd)

PW=$(kubectl --context "$CTX" -n sentinel get secret postgres -o jsonpath='{.data.password}' | base64 --decode)
kubectl --context "$CTX" -n sentinel port-forward svc/postgres "$PORT:5432" >/dev/null 2>&1 &
PF=$!
trap 'kill $PF 2>/dev/null || true' EXIT
for _ in $(seq 1 30); do nc -z localhost "$PORT" 2>/dev/null && break; sleep 1; done

export DATABASE_URL="postgresql://sentinel:${PW}@localhost:${PORT}/sentinelai"
cd "$ROOT"
uv run alembic -c backend/alembic.ini upgrade head
uv run python - <<'PY'
import os

import sqlalchemy as sa

engine = sa.create_engine(os.environ["DATABASE_URL"])
with engine.begin() as conn:
    conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS vector"))
    distance = conn.execute(sa.text("SELECT '[1,2,3]'::vector <-> '[1,2,4]'::vector")).scalar()
    tables = conn.execute(
        sa.text("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'")
    ).scalar()
    version = conn.execute(sa.text("SHOW server_version")).scalar()
assert distance == 1.0, distance
print(f"smoke OK: Postgres {version}, {tables} tables, pgvector distance {distance}")
PY
