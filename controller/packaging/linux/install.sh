#!/usr/bin/env bash
# Install or update the PLASMA Control Station from this directory. Needs no network.
set -Eeuo pipefail
umask 022
unset PYTHONHOME PYTHONPATH NODE_OPTIONS NODE_PATH

release_id="__PLASMA_RELEASE_ID__"
package="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
product=/opt/plasma/control-station
target="$product/releases/$release_id"
services=(plasma-cs-manager plasma-cs-console)
units=(plasma-cs-manager plasma-cs-console plasma-cs-mock)

note() { echo "PLASMA installer: $*" >&2; }
fail() { note "$*"; exit 1; }

user="${SUDO_USER:-}"
if [[ "${1:-}" == --user && -n "${2:-}" && $# == 2 ]]; then
  user="$2"
elif [[ $# != 0 ]]; then
  echo "Usage: sudo $0 [--user OPERATOR]" >&2
  exit 64
fi
[[ $EUID == 0 ]] || fail "run it with sudo"
[[ -n "$user" && "$user" != root ]] || fail "name the operator account: --user OPERATOR"
uid="$(id -u "$user")" || fail "no such account: $user"
home="$(getent passwd "$user" | cut -d: -f6)"
[[ -d "$home" ]] || fail "$user has no home directory"
[[ "$(uname -m)" == x86_64 ]] || fail "this package needs an x86_64 computer"
[[ -d /run/systemd/system ]] || fail "this package needs systemd"
cd /

for unit in plasma-local-manager plasma-control-station plasma-mock-ppu; do
  [[ ! -e "$home/.config/systemd/user/$unit.service" ]] ||
    fail "$user already runs a Control Station from source ($unit.service). Nothing was changed."
done
if [[ -f "$product/install/user" && "$(<"$product/install/user")" != "$user" ]]; then
  fail "the Control Station is installed for $(<"$product/install/user"). Uninstall it first."
fi

# Fixed modes: a default ACL on /opt overrides the umask.
private() { chmod -R u=rwX,go=rX "$@"; }
mkdir -p "$product/releases" "$product/install"
chmod 0755 /opt/plasma "$product" "$product/releases" "$product/install"
exec 9>"$product/install/lock"
flock -n 9 || fail "another installation is running"

as_user() { runuser -u "$user" -- env -i HOME="$home" PATH=/usr/bin:/bin XDG_RUNTIME_DIR="/run/user/$uid" "$@"; }
user_systemctl() { as_user systemctl --user "$@"; }
is_active() { user_systemctl is-active --quiet "$1" 2>/dev/null; }

staging="" backup="" created=0 activating=0 previous=""

wait_health() {
  local unit="$1" url="$2"
  if "$python" -I -B - "$url" <<'PY'
import sys, time, urllib.request
opener, end = urllib.request.build_opener(urllib.request.ProxyHandler({})), time.monotonic() + 90
while True:
    try:
        with opener.open(sys.argv[1], timeout=2) as response:
            if response.status == 200:
                break
    except OSError:
        pass
    if time.monotonic() > end:
        sys.exit(1)
    time.sleep(0.5)
PY
  then
    note "$unit is healthy"
    return 0
  fi
  note "$unit did not become healthy. Its last messages:"
  journalctl "_UID=$uid" "_SYSTEMD_USER_UNIT=$unit.service" -n 20 --no-pager -o cat >&2 || true
  return 1
}

start_services() {
  user_systemctl daemon-reload &&
  user_systemctl enable --quiet "${services[@]}" &&
  user_systemctl start plasma-cs-manager &&
  wait_health plasma-cs-manager http://127.0.0.1:18180/api/health/live &&
  user_systemctl start plasma-cs-console &&
  wait_health plasma-cs-console http://127.0.0.1:18000/
}

stop_services() { user_systemctl stop plasma-cs-console plasma-cs-manager plasma-cs-mock; }

set_current() {
  ln -s "$1" "$product/.current-$$" && mv -T "$product/.current-$$" "$product/current"
}

finish() {
  local rc=$? restored=1 name
  trap - EXIT
  set +e
  if (( rc != 0 && activating )); then
    note "the installation failed; going back"
    stop_services || restored=0
    if [[ -n "$previous" ]]; then
      set_current "$previous" || restored=0
      for name in "${units[@]}"; do
        cp -p "$backup/$name.service" "/etc/systemd/user/$name.service" || restored=0
      done
      if (( restored )); then
        python="$previous/host-runtime/python/bin/python3.12"
        start_services || restored=0
      fi
    else
      user_systemctl disable --quiet "${services[@]}"
      rm -f /opt/plasma/control-station/current /etc/systemd/user/plasma-cs-manager.service \
        /etc/systemd/user/plasma-cs-console.service /etc/systemd/user/plasma-cs-mock.service || restored=0
      user_systemctl daemon-reload
    fi
    if (( ! restored )); then
      note "MANUAL RECOVERY NEEDED: the state before this installation could not be restored. Service files: $backup"
      exit "$rc"
    fi
    [[ -z "$previous" ]] || note "the previous release runs again: ${previous##*/}"
  fi
  if (( rc != 0 && created )); then rm -rf "/opt/plasma/control-station/releases/${release_id:?}"; fi
  if [[ -n "$staging" ]]; then rm -rf "${staging:?}"; fi
  if [[ -n "$backup" ]]; then rm -rf "${backup:?}"; fi
  if (( rc != 0 )) && [[ ! -L "$product/current" ]]; then
    if [[ -f "$product/install/linger" ]]; then loginctl disable-linger "$user"; fi
    rm -rf /opt/plasma/control-station
    rmdir /opt/plasma 2>/dev/null
  fi
  exit "$rc"
}
trap finish EXIT

# Copy first, then check the copy: only root can change it any more.
if [[ ! -e "$target" ]]; then
  staging="$(mktemp -d "$product/releases/.new.XXXXXX")"
  cp -R --no-preserve=ownership "$package/release/." "$staging/"
  private "$staging"
  (cd "$staging" && sha256sum --check --strict --quiet SHA256SUMS >&2) || fail "the package is damaged. Nothing was changed."
  mv -T "$staging" "$target"
  staging=""
  created=1
else
  (cd "$target" && sha256sum --check --strict --quiet SHA256SUMS >&2) ||
    fail "the installed release $release_id is damaged. Uninstall it, then install again."
fi
python="$target/host-runtime/python/bin/python3.12"
"$python" -I -B -c "" || fail "the Python of this package does not run on this computer"
"$target/host-runtime/node/bin/node" --version >/dev/null || fail "the Node.js of this package does not run on this computer"
"$python" -I -B "$target/runtime/manager/prepare-venv.py" prepare-release \
  --runtime "$target/runtime" --venv "$target/manager-venv" || fail "the Manager could not be prepared. The active release is unchanged."
private "$target/manager-venv"

# The services run without a login and start with the computer.
if [[ "$(loginctl show-user "$user" -p Linger --value 2>/dev/null)" != yes ]]; then
  loginctl enable-linger "$user"
  : > "$product/install/linger"
fi
for (( i = 0; ; i++ )); do
  user_systemctl show-environment >/dev/null 2>&1 && break
  (( i < 60 )) || fail "the service manager of $user does not answer"
  sleep 0.5
done

if [[ -L "$product/current" ]]; then
  previous="$(readlink "$product/current")"
  [[ -d "$previous" ]] || fail "the active release is missing: $previous"
fi
for pair in plasma-cs-manager:18180 plasma-cs-console:18000; do
  is_active "${pair%:*}" || "$python" -I -B - "${pair#*:}" <<'PY' ||
import socket, sys
with socket.socket() as probe:
    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    probe.bind(("127.0.0.1", int(sys.argv[1])))
PY
    fail "port ${pair#*:} is used by another program. The active release is unchanged."
done

# Operator data belongs to the operator and is never replaced.
as_user /bin/bash -eu <<'SH'
umask 022
config="$HOME/.config/plasma/control-station"
state="$HOME/.local/state/plasma/control-station"
mkdir -p "$config" "$state"
[[ -e "$config/manager.yaml" ]] || cat > "$config/manager.yaml" <<YAML
manager:
  host: 127.0.0.1
  port: 18180
  request_timeout_s: 10.0
  poll_interval_s: 2.0
  observation_db_path: "$state/manager-observations.sqlite3"
  registry_state_path: "$state/manager-registry.json"
ppus: []
YAML
[[ -e "$config/console.env" ]] || echo "PLASMA_MANAGER_PPU_ALIAS=" > "$config/console.env"
SH

backup="$(mktemp -d "$product/.activation.XXXXXX")"
if [[ -n "$previous" ]]; then
  for name in "${units[@]}"; do cp -p "/etc/systemd/user/$name.service" "$backup/$name.service"; done
fi
activating=1
if [[ -n "$previous" ]]; then stop_services || fail "the running services could not be stopped"; fi
mkdir -p /etc/systemd/user
for name in "${units[@]}"; do install -m 0644 "$target/systemd/$name.service" "/etc/systemd/user/$name.service"; done
set_current "$target"
printf '%s\n' "$user" > "$product/install/user"
private "$product/install"
start_services || fail "the new release did not start"
activating=0

echo "PLASMA Control Station $release_id is installed for $user: http://127.0.0.1:18000/"
