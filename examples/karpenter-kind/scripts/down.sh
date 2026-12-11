#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/common.sh"
require_tools kind
require_lab
kind delete cluster --name "$LAB_NAME"
rm -f "$STATE_DIR/owned" "$STATE_DIR/kubeconfig"
echo "Removed only $LAB_NAME. Cached downloads and evidence remain in $STATE_DIR."
