#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/common.sh"
require_tools kubectl python3
require_lab
trap diagnostics ERR
"${KUBECTL[@]}" exec -i -n moto-lab deploy/moto -- env MOTO_ENDPOINT=http://127.0.0.1:5000 AWS_FIXTURES="$(cat "$STATE_DIR/aws.json")" python - < "$EXAMPLE_DIR/checks/bootstrap.py" > "$STATE_DIR/evidence/bootstrap-instances.json"
"${KUBECTL[@]}" apply -f "$EXAMPLE_DIR/manifests/bootstrap-workload.yaml"
"${KUBECTL[@]}" rollout status deploy/bootstrap-smoke --timeout=120s
"${KUBECTL[@]}" get nodes -l example.com/pool=bootstrap-smoke -o json > "$STATE_DIR/evidence/bootstrap-nodes.json"
"${KUBECTL[@]}" get pods -l app=bootstrap-smoke -o json > "$STATE_DIR/evidence/bootstrap-pods.json"
python3 "$EXAMPLE_DIR/scripts/assert_state.py" bootstrap "$STATE_DIR/evidence" "$LAB_NAME"
"${KUBECTL[@]}" delete deployment bootstrap-smoke
"${KUBECTL[@]}" exec -i -n moto-lab deploy/moto -- env ACTION=terminate MOTO_ENDPOINT=http://127.0.0.1:5000 AWS_FIXTURES="$(cat "$STATE_DIR/aws.json")" LAB_INSTANCES="$(cat "$STATE_DIR/evidence/bootstrap-instances.json")" python - < "$EXAMPLE_DIR/checks/bootstrap.py"
"${KUBECTL[@]}" wait nodes -l example.com/pool=bootstrap-smoke --for=delete --timeout=60s
echo 'PASS: untagged RunInstances/CreateFleet bootstrap, native labels/taints/resources, scheduling, and external termination.'
