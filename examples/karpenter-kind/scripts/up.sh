#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/common.sh"
require_tools docker kind kubectl curl python3
if kind get clusters 2>/dev/null | grep -Fxq "$LAB_NAME"; then
  echo "Cluster $LAB_NAME already exists. Use scripts/smoke.sh or scripts/down.sh." >&2
  exit 1
fi
mkdir -p "$STATE_DIR/evidence" "$STATE_DIR/upstream"
trap diagnostics ERR
echo 'Building Moto from this checkout (including local EC2 fixes)...'
docker build --provenance=false -t "$MOTO_IMAGE" "$REPO_ROOT" > "$STATE_DIR/evidence/build.log" 2>&1
curl -fsSL --retry 3 "https://github.com/kubernetes-sigs/kwok/releases/download/$KWOK_VERSION/kwok.yaml" -o "$STATE_DIR/upstream/kwok.yaml"
curl -fsSL --retry 3 "https://github.com/kubernetes-sigs/kwok/releases/download/$KWOK_VERSION/stage-fast.yaml" -o "$STATE_DIR/upstream/stage-fast.yaml"
printf '%s\n' "$LAB_NAME" > "$STATE_DIR/owned"
kind create cluster --name "$LAB_NAME" --image "$KIND_IMAGE" --kubeconfig "$STATE_DIR/kubeconfig" --wait 90s
kind load docker-image "$MOTO_IMAGE" --name "$LAB_NAME"
"${KUBECTL[@]}" create namespace moto-lab --dry-run=client -o yaml | "${KUBECTL[@]}" apply -f -
"${KUBECTL[@]}" config view --raw -o jsonpath='{.clusters[0].cluster.certificate-authority-data}' > "$STATE_DIR/cluster-ca-base64"
"${KUBECTL[@]}" create configmap lab-cluster -n moto-lab --from-literal=endpoint=https://kubernetes.default.svc --from-file="certificate-authority=$STATE_DIR/cluster-ca-base64" --dry-run=client -o yaml | "${KUBECTL[@]}" apply -f -
"${KUBECTL[@]}" apply -f "$EXAMPLE_DIR/manifests/moto.yaml" -f "$STATE_DIR/upstream/kwok.yaml"
"${KUBECTL[@]}" wait crd/stages.kwok.x-k8s.io --for=condition=Established --timeout=60s
"${KUBECTL[@]}" apply -f "$STATE_DIR/upstream/stage-fast.yaml"
"${KUBECTL[@]}" patch deployment kwok-controller -n kube-system --type merge -p '{"spec":{"template":{"spec":{"nodeSelector":{"node-role.kubernetes.io/control-plane":""},"tolerations":[{"operator":"Exists"}]}}}}'
"${KUBECTL[@]}" rollout status deploy/moto -n moto-lab --timeout=120s
"${KUBECTL[@]}" exec -i -n moto-lab deploy/moto -- env MOTO_ENDPOINT=http://127.0.0.1:5000 LAB_NAME="$LAB_NAME" python - < "$EXAMPLE_DIR/fixtures/seed.py" > "$STATE_DIR/aws.json"
"${KUBECTL[@]}" create configmap ec2-node-bridge -n moto-lab --from-file="$EXAMPLE_DIR/bridge/bridge.py" --from-file="$EXAMPLE_DIR/bridge/node.py" --from-file="$EXAMPLE_DIR/bridge/bootstrap.py" --dry-run=client -o yaml | "${KUBECTL[@]}" apply -f -
render bridge.yaml | "${KUBECTL[@]}" apply -f -
"${KUBECTL[@]}" rollout status deploy/kwok-controller -n kube-system --timeout=120s
"${KUBECTL[@]}" rollout status deploy/ec2-node-bridge -n moto-lab --timeout=120s
echo "Lab ready. Kubeconfig: $STATE_DIR/kubeconfig"
echo "Synthetic AWS resources: $STATE_DIR/aws.json"
echo 'Deploy your unmodified AL2023 autoscaler with the Moto endpoint and these fixture IDs.'
echo 'Use scripts/smoke-bootstrap.sh to check the base, or scripts/karpenter.sh for the optional reference controller.'
