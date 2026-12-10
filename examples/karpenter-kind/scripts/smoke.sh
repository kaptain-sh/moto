#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/common.sh"
require_tools kubectl python3
require_lab
trap diagnostics ERR
mkdir -p "$STATE_DIR/evidence"
if ! "${KUBECTL[@]}" get deployment karpenter -n karpenter > /dev/null 2>&1; then
  echo 'Install the optional reference controller with scripts/karpenter.sh, or run scripts/smoke-bootstrap.sh to test the controller-free base.' >&2
  exit 1
fi
"${KUBECTL[@]}" wait ec2nodeclass/mock --for=condition=Ready --timeout=60s
"${KUBECTL[@]}" scale deploy/inflate --replicas=2
"${KUBECTL[@]}" rollout status deploy/inflate --timeout=120s
"${KUBECTL[@]}" wait nodeclaims -l karpenter.sh/nodepool=mock --for=condition=Ready --timeout=60s
# Allow the asynchronous drift controller to inspect the launched instances.
sleep 15
"${KUBECTL[@]}" get nodeclaims -o json > "$STATE_DIR/evidence/claims.json"
"${KUBECTL[@]}" get nodes -o json > "$STATE_DIR/evidence/nodes.json"
"${KUBECTL[@]}" get pods -l app=inflate -o json > "$STATE_DIR/evidence/pods.json"
"${KUBECTL[@]}" exec -i -n moto-lab deploy/moto -- env MOTO_ENDPOINT=http://127.0.0.1:5000 LAB_NAME="$LAB_NAME" python - < "$EXAMPLE_DIR/fixtures/inventory.py" > "$STATE_DIR/evidence/aws-up.json"
python3 "$EXAMPLE_DIR/scripts/assert_state.py" up "$STATE_DIR/evidence" "$LAB_NAME"
"${KUBECTL[@]}" scale deploy/inflate --replicas=0
"${KUBECTL[@]}" wait nodeclaims -l karpenter.sh/nodepool=mock --for=delete --timeout=120s
"${KUBECTL[@]}" wait nodes -l "na-mock-lab=$LAB_NAME" --for=delete --timeout=60s
"${KUBECTL[@]}" get nodeclaims,nodes,pods -o wide | tee "$STATE_DIR/evidence/scale-down.txt"
"${KUBECTL[@]}" exec -i -n moto-lab deploy/moto -- env MOTO_ENDPOINT=http://127.0.0.1:5000 LAB_NAME="$LAB_NAME" python - < "$EXAMPLE_DIR/fixtures/inventory.py" > "$STATE_DIR/evidence/aws-down.json"
python3 "$EXAMPLE_DIR/scripts/assert_state.py" down "$STATE_DIR/evidence" "$LAB_NAME"
diagnostics
echo 'PASS: AWS creation, Node registration, scheduling, no drift, and empty-node termination.'
