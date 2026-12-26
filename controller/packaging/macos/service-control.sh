#!/bin/sh
set -eu

PRODUCT_ROOT="/Library/Application Support/Plasma"
CURRENT_ROOT="$PRODUCT_ROOT/current"
INSTALL_USER_FILE="$PRODUCT_ROOT/install/user"

detect_user() {
  # Use the owner recorded by the installer, not an unrelated GUI account.
  [ -r "$INSTALL_USER_FILE" ] || return 1
  /bin/cat "$INSTALL_USER_FILE"
}

user_home() {
  /usr/bin/dscl . -read "/Users/$1" NFSHomeDirectory 2>/dev/null | \
    /usr/bin/awk '{ print $2 }'
}

USER_NAME="$(detect_user)" || { echo "Missing installed operator identity" >&2; exit 64; }
if [ -z "$USER_NAME" ]; then
  echo "Cannot determine Plasma Control Station user" >&2
  exit 64
fi
USER_ID="$(/usr/bin/id -u "$USER_NAME")"
CALLER_ID="$(/usr/bin/id -u)"
if [ "$CALLER_ID" -ne 0 ] && [ "$CALLER_ID" -ne "$USER_ID" ]; then
  echo "Only the installed operator or root may control Plasma LaunchAgents" >&2
  exit 77
fi
HOME_DIR="$(user_home "$USER_NAME")"
if [ -z "$HOME_DIR" ] || [ ! -d "$HOME_DIR" ]; then
  echo "Cannot determine home directory for $USER_NAME" >&2
  exit 64
fi

MANAGER_PLIST="$HOME_DIR/Library/LaunchAgents/com.plasma.manager.plist"
CONSOLE_PLIST="$HOME_DIR/Library/LaunchAgents/com.plasma.console.plist"
MOCK_PLIST="$HOME_DIR/Library/LaunchAgents/com.plasma.mock.plist"
DOMAIN="gui/$USER_ID"

bootout_label() {
  label="$1"
  if ! /bin/launchctl print "$DOMAIN/$label" >/dev/null 2>&1; then
    return 0
  fi
  echo "Stopping $DOMAIN/$label" >&2
  /bin/launchctl bootout "$DOMAIN/$label"
  attempt=0
  while /bin/launchctl print "$DOMAIN/$label" >/dev/null 2>&1; do
    attempt=$((attempt + 1))
    if [ "$attempt" -ge 20 ]; then
      echo "LaunchAgent did not unload: $DOMAIN/$label" >&2
      return 1
    fi
    sleep 1
  done
}

bootstrap_plist() {
  plist="$1"
  label="$2"
  if [ ! -f "$plist" ]; then
    echo "Missing LaunchAgent: $plist" >&2
    exit 66
  fi
  echo "Starting $DOMAIN/$label from $plist" >&2
  /bin/launchctl enable "$DOMAIN/$label"
  # Manager and Console declare RunAtLoad and KeepAlive. Bootstrap is
  # sufficient; do not immediately kill the newly started process. The Mock
  # is only loaded: it runs when an operator starts it.
  /bin/launchctl bootstrap "$DOMAIN" "$plist"
  /bin/launchctl print "$DOMAIN/$label" >/dev/null
}

/bin/launchctl print "$DOMAIN" >/dev/null

case "${1:-}" in
  start)
    bootout_label com.plasma.console
    bootout_label com.plasma.manager
    bootout_label com.plasma.mock
    bootstrap_plist "$MOCK_PLIST" com.plasma.mock
    bootstrap_plist "$MANAGER_PLIST" com.plasma.manager
    bootstrap_plist "$CONSOLE_PLIST" com.plasma.console
    ;;
  stop)
    bootout_label com.plasma.console
    bootout_label com.plasma.manager
    bootout_label com.plasma.mock
    ;;
  restart)
    bootout_label com.plasma.console
    bootout_label com.plasma.manager
    bootout_label com.plasma.mock
    bootstrap_plist "$MOCK_PLIST" com.plasma.mock
    bootstrap_plist "$MANAGER_PLIST" com.plasma.manager
    bootstrap_plist "$CONSOLE_PLIST" com.plasma.console
    ;;
  status)
    /bin/launchctl print "$DOMAIN/com.plasma.manager"
    /bin/launchctl print "$DOMAIN/com.plasma.console"
    /bin/launchctl print "$DOMAIN/com.plasma.mock"
    ;;
  *)
    echo "Usage: $0 {start|stop|restart|status}" >&2
    exit 64
    ;;
esac
