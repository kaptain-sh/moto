#!/usr/bin/env bash
set -euo pipefail
EXAMPLE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO_ROOT="$(cd "$EXAMPLE_DIR/../.." && pwd)"
LAB_NAME="${MOTO_LAB_NAME:-moto-karpenter}"
if [[ ! "$LAB_NAME" =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$ || ${#LAB_NAME} -gt 40 ]]; then
  echo 'MOTO_LAB_NAME must be a DNS label of at most 40 characters.' >&2
  exit 1
fi
STATE_DIR="$EXAMPLE_DIR/.state/$LAB_NAME"
KIND_IMAGE=kindest/node:v1.34.0
KARPENTER_VERSION=1.15.4
KWOK_VERSION=v0.8.0
MOTO_IMAGE=moto-kind-lab:local
KUBECTL=(kubectl --kubeconfig "$STATE_DIR/kubeconfig" --context "kind-$LAB_NAME")
HELM=(helm --kubeconfig "$STATE_DIR/kubeconfig" --kube-context "kind-$LAB_NAME")

require_tools() {
  local tool
  for tool in "$@"; do
    command -v "$tool" >/dev/null || { echo "Missing required tool: $tool" >&2; exit 1; }
  done
}

require_lab() {
  if [[ ! -f "$STATE_DIR/owned" || "$(cat "$STATE_DIR/owned")" != "$LAB_NAME" ]]; then
    echo "No owned lab state at $STATE_DIR. Run scripts/up.sh first." >&2
    exit 1
  fi
}

render() {
  sed "s/__LAB_NAME__/$LAB_NAME/g" "$EXAMPLE_DIR/manifests/$1"
}

diagnostics() {
  mkdir -p "$STATE_DIR/evidence"
  "${KUBECTL[@]}" get pods,nodes -A -o wide > "$STATE_DIR/evidence/cluster.txt" 2>&1 || true
  "${KUBECTL[@]}" get events -A --sort-by=.lastTimestamp > "$STATE_DIR/evidence/events.txt" 2>&1 || true
  "${KUBECTL[@]}" logs -n karpenter deploy/karpenter > "$STATE_DIR/evidence/karpenter.log" 2>&1 || true
  "${KUBECTL[@]}" logs -n moto-lab deploy/ec2-node-bridge > "$STATE_DIR/evidence/bridge.log" 2>&1 || true
  echo "Diagnostics: $STATE_DIR/evidence"
}
