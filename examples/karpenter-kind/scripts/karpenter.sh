#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/common.sh"
require_tools docker kind kubectl helm curl python3
require_lab
trap diagnostics ERR
curl -fsSL --retry 3 "https://github.com/aws/karpenter-provider-aws/archive/refs/tags/v$KARPENTER_VERSION.tar.gz" -o "$STATE_DIR/upstream/karpenter.tar.gz"
tar -xzf "$STATE_DIR/upstream/karpenter.tar.gz" -C "$STATE_DIR/upstream"
architecture="$(docker info --format '{{.Architecture}}')"
case "$architecture" in
  aarch64|arm64) architecture=arm64 ;;
  x86_64|amd64) architecture=amd64 ;;
  *) echo "Unsupported Docker architecture: $architecture" >&2; exit 1 ;;
esac
python3 "$EXAMPLE_DIR/scripts/pull_image.py" "$STATE_DIR/controller.tar" "$architecture" "$KARPENTER_VERSION"
kind load image-archive "$STATE_DIR/controller.tar" --name "$LAB_NAME"
render karpenter-values.yaml > "$STATE_DIR/karpenter-values.yaml"
chart_dir="$STATE_DIR/upstream/karpenter-provider-aws-$KARPENTER_VERSION/charts"
"${HELM[@]}" upgrade --install karpenter-crd "$chart_dir/karpenter-crd" -n karpenter --create-namespace
"${HELM[@]}" upgrade --install karpenter "$chart_dir/karpenter" -n karpenter -f "$STATE_DIR/karpenter-values.yaml"
"${KUBECTL[@]}" rollout status deploy/karpenter -n karpenter --timeout=120s
"${KUBECTL[@]}" exec -i -n moto-lab deploy/moto -- tee /tmp/lab-karpenter.py < "$EXAMPLE_DIR/fixtures/karpenter.py" > /dev/null
"${KUBECTL[@]}" exec -i -n moto-lab deploy/moto -- python /tmp/lab-karpenter.py < "$STATE_DIR/aws.json" > "$STATE_DIR/nodeclass.yaml"
"${KUBECTL[@]}" apply -f "$STATE_DIR/nodeclass.yaml" -f "$EXAMPLE_DIR/manifests/workload.yaml"
"${KUBECTL[@]}" wait ec2nodeclass/mock --for=condition=Ready --timeout=120s
echo 'Reference Karpenter is ready. Run scripts/smoke.sh. Stop it before installing another autoscaler.'
