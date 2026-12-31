#!/bin/sh
set -eu

PRODUCT_ROOT="/Library/Application Support/Plasma"
VERSION="__PLASMA_VERSION__"
RELEASE_ID="__PLASMA_RELEASE_ID__"
RELEASE_ROOT="$PRODUCT_ROOT/releases/$RELEASE_ID"
INSTALL_ROOT="$PRODUCT_ROOT/install"

fail() {
  echo "Plasma Control Station installer: $*" >&2
  exit 1
}

detect_user() {
  if [ -n "${PLASMA_INSTALL_USER:-}" ] && /usr/bin/id "$PLASMA_INSTALL_USER" >/dev/null 2>&1; then
    printf '%s\n' "$PLASMA_INSTALL_USER"
    return
  fi
  if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ] && /usr/bin/id "$SUDO_USER" >/dev/null 2>&1; then
    printf '%s\n' "$SUDO_USER"
    return
  fi
  console_user="$(/usr/bin/stat -f '%Su' /dev/console 2>/dev/null || true)"
  if [ -n "$console_user" ] && [ "$console_user" != "root" ] && [ "$console_user" != "loginwindow" ]; then
    printf '%s\n' "$console_user"
    return
  fi
  /usr/bin/dscl . -list /Users UniqueID 2>/dev/null | \
    /usr/bin/awk '$2 >= 500 && $1 !~ /^_/ { print $1; exit }'
}

user_home() {
  /usr/bin/dscl . -read "/Users/$1" NFSHomeDirectory 2>/dev/null | \
    /usr/bin/awk '{ print $2 }'
}

version_ge() {
  value="$(printf '%s' "$1" | /usr/bin/sed 's/^[^0-9]*//')"
  major="$(printf '%s' "$value" | /usr/bin/awk -F. '{print $1+0}')"
  minor="$(printf '%s' "$value" | /usr/bin/awk -F. '{print $2+0}')"
  patch="$(printf '%s' "$value" | /usr/bin/awk -F. '{print $3+0}')"
  req_major="$2"
  req_minor="$3"
  req_patch="$4"
  [ "$major" -gt "$req_major" ] && return 0
  [ "$major" -lt "$req_major" ] && return 1
  [ "$minor" -gt "$req_minor" ] && return 0
  [ "$minor" -lt "$req_minor" ] && return 1
  [ "$patch" -ge "$req_patch" ]
}

resolve_python() {
  home="$1"
  for candidate in \
    /opt/homebrew/bin/python3 \
    /usr/local/bin/python3 \
    /usr/bin/python3 \
    "$home"/.pyenv/versions/*/bin/python3 \
    /opt/homebrew/bin/python3.12 \
    /usr/local/bin/python3.12
  do
    [ -x "$candidate" ] || continue
    version="$("$candidate" -c 'import sys; print(".".join(str(v) for v in sys.version_info[:3]))' 2>/dev/null || true)"
    [ -n "$version" ] || continue
    if version_ge "$version" 3 11 0 && "$candidate" -I "$RELEASE_ROOT/runtime/manager/prepare-venv.py" probe-release --runtime "$RELEASE_ROOT/runtime" >/dev/null 2>&1; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 1
}

resolve_node() {
  home="$1"
  for candidate in \
    /opt/homebrew/bin/node \
    /usr/local/bin/node \
    /usr/bin/node \
    "$home"/.nvm/versions/node/*/bin/node
  do
    [ -x "$candidate" ] || continue
    version="$("$candidate" --version 2>/dev/null || true)"
    [ -n "$version" ] || continue
    if version_ge "$version" 22 13 0; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 1
}

[ "$(id -u)" -eq 0 ] || fail "postinstall must run as root"
[ -d "$RELEASE_ROOT/runtime" ] || fail "runtime payload missing from $RELEASE_ROOT"
[ -x "$RELEASE_ROOT/bin/run-manager.sh" ] || fail "Manager launch wrapper missing"
[ -x "$RELEASE_ROOT/bin/run-console.sh" ] || fail "Console launch wrapper missing"

INSTALL_USER="$(detect_user)"
[ -n "$INSTALL_USER" ] || fail "cannot determine the operator user"
INSTALL_UID="$(/usr/bin/id -u "$INSTALL_USER")"
INSTALL_GROUP="$(/usr/bin/id -gn "$INSTALL_USER")"
INSTALL_HOME="$(user_home "$INSTALL_USER")"
[ -n "$INSTALL_HOME" ] && [ -d "$INSTALL_HOME" ] || fail "cannot determine home for $INSTALL_USER"

PYTHON_PATH="$(resolve_python "$INSTALL_HOME" || true)"
[ -n "$PYTHON_PATH" ] || fail "Python 3.12 with offline ensurepip not found as python3 or python3.12 in stable Homebrew/system/pyenv locations"
NODE_PATH="$(resolve_node "$INSTALL_HOME" || true)"
[ -n "$NODE_PATH" ] || fail "Node.js >= 22.13 not found in stable Homebrew/system/nvm locations"

[ -f "$RELEASE_ROOT/runtime/manager/run-manager.py" ] || fail "wheel-based Manager launcher missing"
"$PYTHON_PATH" -I "$RELEASE_ROOT/runtime/manager/prepare-venv.py" prepare-release \
  --runtime "$RELEASE_ROOT/runtime" --venv "$RELEASE_ROOT/manager-venv" || fail "offline Manager preparation failed; active release unchanged"

USER_DATA_ROOT="$INSTALL_HOME/Library/Application Support/Plasma"
USER_CONFIG_ROOT="$USER_DATA_ROOT/config"
USER_STATE_ROOT="$USER_DATA_ROOT/state"
USER_LOG_ROOT="$INSTALL_HOME/Library/Logs/Plasma"
USER_LAUNCH_ROOT="$INSTALL_HOME/Library/LaunchAgents"

install -d -m 0755 -o "$INSTALL_USER" -g "$INSTALL_GROUP" \
  "$USER_DATA_ROOT" "$USER_CONFIG_ROOT" "$USER_STATE_ROOT" "$USER_LOG_ROOT" "$USER_LAUNCH_ROOT"

MANAGER_CONFIG="$USER_CONFIG_ROOT/manager.yaml"
if [ ! -e "$MANAGER_CONFIG" ]; then
  cat > "$MANAGER_CONFIG" <<EOF
manager:
  host: 127.0.0.1
  port: 18180
  request_timeout_s: 2.0
  poll_interval_s: 2.0
  observation_db_path: $USER_STATE_ROOT/manager-observations.sqlite3
  registry_state_path: $USER_STATE_ROOT/manager-registry.json
ppus: []
EOF
  chown "$INSTALL_USER:$INSTALL_GROUP" "$MANAGER_CONFIG"
  chmod 0644 "$MANAGER_CONFIG"
fi

ALIAS_FILE="$USER_CONFIG_ROOT/selected-ppu-alias"
if [ ! -e "$ALIAS_FILE" ]; then
  : > "$ALIAS_FILE"
  chown "$INSTALL_USER:$INSTALL_GROUP" "$ALIAS_FILE"
  chmod 0644 "$ALIAS_FILE"
fi

# Save the old immutable release pointer, path records and service definitions
# before touching activation. Durable user state is not replaced.
mkdir -p "$INSTALL_ROOT"
DOMAIN="gui/$INSTALL_UID"
PREVIOUS_RELEASE=""
if [ -L "$PRODUCT_ROOT/current" ]; then
  PREVIOUS_RELEASE="$(readlink "$PRODUCT_ROOT/current")"
  [ -d "$PREVIOUS_RELEASE" ] || fail "previous release pointer is broken"
elif [ -e "$PRODUCT_ROOT/current" ]; then
  fail "current activation path is not a symlink"
fi
BACKUP="$(mktemp -d "$PRODUCT_ROOT/.activation.XXXXXX")"
for name in python-path node-path user; do
  [ ! -f "$INSTALL_ROOT/$name" ] || cp -p "$INSTALL_ROOT/$name" "$BACKUP/$name"
done
for label in com.plasma.mock com.plasma.manager com.plasma.console; do
  [ ! -f "$USER_LAUNCH_ROOT/$label.plist" ] || cp -p "$USER_LAUNCH_ROOT/$label.plist" "$BACKUP/$label.plist"
  if /bin/launchctl print "$DOMAIN/$label" >/dev/null 2>&1; then
    : > "$BACKUP/$label.loaded"
  fi
  /usr/bin/plutil -lint "$RELEASE_ROOT/launchd/$label.plist" >/dev/null || fail "invalid new LaunchAgent $label"
done

set_current() {
  "$PYTHON_PATH" -I - "$PRODUCT_ROOT" "$1" <<'PY'
import os
import sys
from pathlib import Path
root, target = Path(sys.argv[1]), sys.argv[2]
link = root / (".current-" + str(os.getpid()))
try:
    link.symlink_to(target)
    os.replace(link, root / "current")
finally:
    link.unlink(missing_ok=True)
PY
}

stop_services() {
  for label in com.plasma.console com.plasma.manager com.plasma.mock; do
    if /bin/launchctl print "$DOMAIN/$label" >/dev/null 2>&1; then
      /bin/launchctl bootout "$DOMAIN/$label" || return 1
      attempt=0
      while /bin/launchctl print "$DOMAIN/$label" >/dev/null 2>&1; do
        attempt=$((attempt + 1))
        [ "$attempt" -lt 20 ] || { echo "LaunchAgent did not unload: $label" >&2; return 1; }
        sleep 1
      done
    fi
  done
}

start_service() {
  label="$1"
  /bin/launchctl enable "$DOMAIN/$label" &&
  /bin/launchctl bootstrap "$DOMAIN" "$USER_LAUNCH_ROOT/$label.plist" &&
  /bin/launchctl print "$DOMAIN/$label" >/dev/null
}

note() {
  echo "Plasma Control Station installer: $*" >&2
}

# The installer log is the only record of a failed start once the previous
# release is restored: say how long a start took, or what launchd saw.
wait_health() {
  url="$1"
  label="$2"
  attempt=0
  began="$(date +%s)"
  # The first start seeds the Catalog before the Manager listens. That alone
  # took 29 s on a slow host, so the limit leaves room for it.
  while [ "$attempt" -lt 90 ]; do
    if error="$(/usr/bin/curl --noproxy '*' -fsS --max-time 2 "$url" 2>&1 >/dev/null)"; then
      note "$label healthy after $(($(date +%s) - began)) s, failed attempts: $attempt"
      return 0
    fi
    attempt=$((attempt + 1))
    sleep 1
  done
  note "$label not healthy after $(($(date +%s) - began)) s, failed attempts: $attempt, last: $error"
  /bin/launchctl print "$DOMAIN/$label" 2>&1 |
    /usr/bin/awk '/^\t(state|pid|runs|last exit code|last terminating signal) = /' |
    while IFS= read -r line; do note "$label launchd: $line"; done
  /bin/ps -axo pid,ppid,stat,etime,time,command 2>/dev/null |
    /usr/bin/awk '/Application Support\/Plasma/ && !/awk/' |
    while IFS= read -r line; do note "process: $line"; done
  return 1
}

rollback_activation() {
  rc=$?
  trap - EXIT
  if [ "$rc" -ne 0 ]; then
    set +e
    echo "Plasma Control Station installer: activation failed; restoring previous release" >&2
    if ! stop_services; then
      echo "Plasma Control Station installer: manual recovery required; unable to stop services; activation backup retained at $BACKUP" >&2
      exit "$rc"
    fi
    restored=1
    if [ -n "$PREVIOUS_RELEASE" ]; then
      set_current "$PREVIOUS_RELEASE" || restored=0
    else
      rm -f "$PRODUCT_ROOT/current" || restored=0
    fi
    for name in python-path node-path user; do
      if [ -f "$BACKUP/$name" ]; then
        cp -p "$BACKUP/$name" "$INSTALL_ROOT/$name" || restored=0
      else
        rm -f "$INSTALL_ROOT/$name" || restored=0
      fi
    done
    for label in com.plasma.mock com.plasma.manager com.plasma.console; do
      if [ -f "$BACKUP/$label.plist" ]; then
        cp -p "$BACKUP/$label.plist" "$USER_LAUNCH_ROOT/$label.plist" &&
        chown "$INSTALL_USER:$INSTALL_GROUP" "$USER_LAUNCH_ROOT/$label.plist" || restored=0
      else
        rm -f "$USER_LAUNCH_ROOT/$label.plist" || restored=0
      fi
      if [ -f "$BACKUP/$label.loaded" ] && [ "$restored" -eq 1 ]; then
        start_service "$label" || restored=0
      fi
    done
    if [ "$restored" -eq 1 ] && [ -f "$BACKUP/com.plasma.manager.loaded" ]; then
      wait_health "http://127.0.0.1:18180/api/health/live" com.plasma.manager || restored=0
    fi
    if [ "$restored" -eq 1 ] && [ -f "$BACKUP/com.plasma.console.loaded" ]; then
      wait_health "http://127.0.0.1:18000/" com.plasma.console || restored=0
    fi
    if [ "$restored" -ne 1 ]; then
      echo "Plasma Control Station installer: manual recovery required; activation backup retained at $BACKUP" >&2
      exit "$rc"
    fi
    echo "Plasma Control Station installer: previous activation restored" >&2
  fi
  rm -rf "$BACKUP"
  exit "$rc"
}
trap rollback_activation EXIT

note "release prepared; stopping services"
stop_services || fail "cannot stop existing LaunchAgents"
note "services stopped"
printf '%s\n' "$PYTHON_PATH" > "$INSTALL_ROOT/python-path"
printf '%s\n' "$NODE_PATH" > "$INSTALL_ROOT/node-path"
printf '%s\n' "$INSTALL_USER" > "$INSTALL_ROOT/user"
chmod 0644 "$INSTALL_ROOT/python-path" "$INSTALL_ROOT/node-path" "$INSTALL_ROOT/user"
for label in com.plasma.mock com.plasma.manager com.plasma.console; do
  cp "$RELEASE_ROOT/launchd/$label.plist" "$USER_LAUNCH_ROOT/$label.plist"
  chown "$INSTALL_USER:$INSTALL_GROUP" "$USER_LAUNCH_ROOT/$label.plist"
  chmod 0644 "$USER_LAUNCH_ROOT/$label.plist"
done

set_current "$RELEASE_ROOT"
# Loaded only: the built-in Mock runs when an operator starts it.
start_service com.plasma.mock || fail "cannot load Mock LaunchAgent"
start_service com.plasma.manager || fail "cannot start Manager LaunchAgent"
wait_health "http://127.0.0.1:18180/api/health/live" com.plasma.manager || fail "Manager health verification failed"
start_service com.plasma.console || fail "cannot start Console LaunchAgent"
wait_health "http://127.0.0.1:18000/" com.plasma.console || fail "Console health verification failed"

echo "Plasma Control Station $VERSION ($RELEASE_ID) installed for $INSTALL_USER"
echo "Python: $PYTHON_PATH"
echo "Node.js: $NODE_PATH"
exit 0
