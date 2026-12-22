#!/usr/bin/env bash
# Write a kubeconfig that acts as Sentinel's ServiceAccount (deploy/helm/sentinel), with a short-lived token, so a
# locally run Sentinel has only that account's rights, not yours.
#   scripts/sentinel_kubeconfig.sh <context> [hours, default 10]
#   export SENTINEL_KUBECONFIG=~/.config/sentinel/kubeconfig   (docker compose mounts that folder)
# The token is never printed; the file is readable only by you and expires with the token.
set -euo pipefail
CTX=${1:?usage: $0 <kube-context> [hours]}
HOURS=${2:-10}
OUT=${SENTINEL_KUBECONFIG:-$HOME/.config/sentinel/kubeconfig}

server=$(kubectl config view --raw --minify --context "$CTX" -o jsonpath='{.clusters[0].cluster.server}')
ca=$(kubectl config view --raw --minify --context "$CTX" -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')
[ -n "$ca" ] || { echo "context $CTX has no inline CA data" >&2; exit 1; }
token=$(kubectl --context "$CTX" -n sentinel create token sentinel --duration "${HOURS}h")

umask 077
mkdir -p "$(dirname "$OUT")"
cat >"$OUT" <<YAML
apiVersion: v1
kind: Config
clusters:
  - name: target
    cluster:
      server: $server
      certificate-authority-data: $ca
users:
  - name: sentinel
    user:
      token: $token
contexts:
  - name: sentinel
    context: {cluster: target, user: sentinel, namespace: otel-demo}
current-context: sentinel
YAML
echo "Wrote $OUT (expires in ${HOURS} h). Use it with: export SENTINEL_KUBECONFIG=$OUT"
