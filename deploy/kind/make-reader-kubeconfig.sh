#!/usr/bin/env bash
# Writes a kubeconfig that authenticates as the read-only cloudragx-reader service account (rbac-reader.yaml).
# Usage: ./make-reader-kubeconfig.sh <output-path> [context] [token-duration]
# The token is short-lived; keep the file out of git.
set -euo pipefail
out="${1:?output path}"; ctx="${2:-kind-cloudragx}"; dur="${3:-24h}"
server=$(kubectl config view --raw -o jsonpath="{.clusters[?(@.name=='${ctx}')].cluster.server}")
ca=$(kubectl config view --raw -o jsonpath="{.clusters[?(@.name=='${ctx}')].cluster.certificate-authority-data}")
token=$(kubectl --context "$ctx" -n kube-system create token cloudragx-reader --duration="$dur")
umask 077
cat > "$out" <<KCFG
apiVersion: v1
kind: Config
clusters: [{name: cloudragx, cluster: {server: "${server}", certificate-authority-data: "${ca}"}}]
users: [{name: cloudragx-reader, user: {token: "${token}"}}]
contexts: [{name: cloudragx-reader, context: {cluster: cloudragx, user: cloudragx-reader}}]
current-context: cloudragx-reader
KCFG
echo "wrote $out (read-only, expires in $dur)"
