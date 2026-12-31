#!/bin/sh
# Built-in Mock PPU (1 PPU x 8 Sites, Virtual Flash). Only the Manager starts
# it, on an operator's request; launchd ends every process it leaves.
set -eu

PRODUCT_ROOT="/Library/Application Support/Plasma"
STATE_ROOT="$HOME/Library/Application Support/Plasma/state"
LOG_ROOT="$HOME/Library/Logs/Plasma"

RELEASE_ROOT="$(cd "$PRODUCT_ROOT/current" && pwd -P)"
mkdir -p "$STATE_ROOT" "$LOG_ROOT"
# Settings of this Mac's own Python must not reach the product.
unset PYTHONHOME PYTHONPATH
exec "$RELEASE_ROOT/manager-venv/bin/python" -I -B -m plasma_server.mock_ppu serve \
  --root "$STATE_ROOT/mock-ppu" \
  --control-plane "$RELEASE_ROOT/runtime/manager/mock-control-plane" \
  --mock-runtime-profile "$STATE_ROOT/mock-runtime.yaml" \
  --manager-url http://127.0.0.1:18180 \
  --log-dir "$LOG_ROOT/mock" >>"$LOG_ROOT/mock.log" 2>&1
