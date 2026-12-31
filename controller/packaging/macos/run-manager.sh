#!/bin/sh
set -eu

PRODUCT_ROOT="/Library/Application Support/Plasma"
CURRENT_ROOT="$PRODUCT_ROOT/current"
USER_DATA_ROOT="$HOME/Library/Application Support/Plasma"
CONFIG_PATH="$USER_DATA_ROOT/config/manager.yaml"
LOG_ROOT="$HOME/Library/Logs/Plasma"
LOG_PATH="$LOG_ROOT/manager.log"

# Resolve the immutable release, not the interpreter symlink itself.
RELEASE_ROOT="$(cd "$CURRENT_ROOT" && pwd -P)"
PYTHON_PATH="$RELEASE_ROOT/manager-venv/bin/python"
MANAGER_ENTRY="$RELEASE_ROOT/runtime/manager/run-manager.py"
if [ ! -x "$PYTHON_PATH" ] || [ ! -f "$RELEASE_ROOT/manager-venv/.plasma-wheel-lock" ]; then
  echo "Plasma Manager versioned offline environment is not prepared" >&2
  exit 78
fi
if [ ! -f "$MANAGER_ENTRY" ]; then
  echo "Plasma Manager runtime payload is missing" >&2
  exit 78
fi
if [ ! -f "$CONFIG_PATH" ]; then
  echo "Plasma Manager configuration is missing: $CONFIG_PATH" >&2
  exit 78
fi

mkdir -p "$USER_DATA_ROOT/state" "$LOG_ROOT"
# Settings of this Mac's own Python must not reach the product.
unset PYTHONHOME PYTHONPATH
# The Manager reads a persistent, explicitly provisioned SQLite Catalog.
# Missing/unqualified data produces Selector HTTP 503; no Manifest fallback.
: "${PLASMA_CATALOG_SQLITE_DB:=$USER_DATA_ROOT/state/catalog.sqlite3}"
export PLASMA_CATALOG_SQLITE_DB
# The built-in Mock agent the Manager starts and stops for an operator.
export PLASMA_MOCK_LAUNCH_AGENT=com.plasma.mock
echo "$(date -u +%FT%TZ) run-manager: started" >>"$LOG_PATH"
if [ ! -e "$PLASMA_CATALOG_SQLITE_DB" ]; then
  "$PYTHON_PATH" -I "$MANAGER_ENTRY" --seed-catalog "$PLASMA_CATALOG_SQLITE_DB" >>"$LOG_PATH" 2>&1
  echo "$(date -u +%FT%TZ) run-manager: Catalog seeded" >>"$LOG_PATH"
fi
exec "$PYTHON_PATH" -I "$MANAGER_ENTRY" \
  --config "$CONFIG_PATH" >>"$LOG_PATH" 2>&1
