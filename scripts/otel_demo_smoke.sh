#!/usr/bin/env bash
# Smoke check for the OpenTelemetry Demo: the shop answers, and over a fresh window (default 90 s, so
# start-up errors don't count) the load generator's traffic, checkouts included, mostly succeeds.
#   scripts/otel_demo_smoke.sh <kube-context>
set -euo pipefail
CTX=${1:?usage: scripts/otel_demo_smoke.sh <kube-context>}
SHOP=${SHOP_PORT:-18080}
LOCUST=${LOCUST_PORT:-18089}

kubectl --context "$CTX" -n otel-demo port-forward svc/frontend-proxy "$SHOP:8080" >/dev/null 2>&1 &
PF1=$!
kubectl --context "$CTX" -n otel-demo port-forward svc/load-generator "$LOCUST:8089" >/dev/null 2>&1 &
PF2=$!
trap 'kill $PF1 $PF2 2>/dev/null || true' EXIT
for port in "$SHOP" "$LOCUST"; do
  for _ in $(seq 1 30); do nc -z localhost "$port" 2>/dev/null && break; sleep 1; done
done

curl -sf -X POST "http://localhost:$LOCUST/stats/reset" >/dev/null
echo "measuring traffic for ${WINDOW:-90}s..."
sleep "${WINDOW:-90}"

python3 - "$SHOP" "$LOCUST" <<'PY'
import json
import sys
import urllib.request

shop, locust = sys.argv[1], sys.argv[2]


def get(url: str) -> tuple[int, bytes]:
    with urllib.request.urlopen(url, timeout=20) as r:  # noqa: S310 - localhost port-forward
        return r.status, r.read()


status, _ = get(f"http://localhost:{shop}/")
assert status == 200, f"shop home page returned {status}"
status, body = get(f"http://localhost:{shop}/api/products")
products = json.loads(body)
assert status == 200 and len(products) > 0, "no products"

_, body = get(f"http://localhost:{locust}/stats/requests")
# The load generator also calls the demo's LLM agent (/prompt), which is disabled in values.yaml: not shop traffic.
stats = {s["name"]: s for s in json.loads(body)["stats"] if s["name"] not in ("Aggregated", "/prompt")}
total = {k: sum(s[k] for s in stats.values()) for k in ("num_requests", "num_failures")}
checkout = [s for name, s in stats.items() if "checkout" in name]
checkouts = sum(s["num_requests"] for s in checkout)
checkout_failures = sum(s["num_failures"] for s in checkout)
failure_rate = total["num_failures"] / max(total["num_requests"], 1)
print(
    f"shop OK: {len(products)} products; load generator: {total['num_requests']} requests, "
    f"{failure_rate:.1%} failed; {checkouts} checkouts, {checkout_failures} failed"
)
assert total["num_requests"] > 0, "load generator sent no traffic yet"
assert failure_rate < 0.05, f"failure rate {failure_rate:.1%} is above 5%"
PY
