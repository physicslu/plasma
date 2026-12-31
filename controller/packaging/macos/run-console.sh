#!/bin/sh
set -eu

PRODUCT_ROOT="/Library/Application Support/Plasma"
CURRENT_ROOT="$PRODUCT_ROOT/current"
USER_DATA_ROOT="$HOME/Library/Application Support/Plasma"
ALIAS_PATH="$USER_DATA_ROOT/config/selected-ppu-alias"
LOG_ROOT="$HOME/Library/Logs/Plasma"
LOG_PATH="$LOG_ROOT/console.log"

# Settings of this Mac's own Node.js must not reach the product.
unset NODE_OPTIONS NODE_PATH
NODE="$CURRENT_ROOT/host-runtime/node/bin/node"
if [ ! -x "$NODE" ]; then
  echo "Plasma Console Node.js runtime is missing: $NODE" >&2
  exit 78
fi
if [ ! -f "$CURRENT_ROOT/runtime/console/server.js" ]; then
  echo "Plasma Console runtime payload is missing" >&2
  exit 78
fi

SELECTED_ALIAS=""
if [ -r "$ALIAS_PATH" ]; then
  SELECTED_ALIAS="$(tr -d '\r\n' < "$ALIAS_PATH")"
fi

mkdir -p "$LOG_ROOT"
export HOST="127.0.0.1"
export PORT="18000"
export PLASMA_FLEET_UI_ENABLED="1"
export PLASMA_CONTROL_STATION_MODE="managed"
export PLASMA_MANAGER_API_URL="http://127.0.0.1:18180"
export PLASMA_MANAGER_PPU_ALIAS="$SELECTED_ALIAS"

echo "$(date -u +%FT%TZ) run-console: started" >>"$LOG_PATH"
cd "$CURRENT_ROOT/runtime/console"
exec "$NODE" "$CURRENT_ROOT/runtime/console/server.js" >>"$LOG_PATH" 2>&1
