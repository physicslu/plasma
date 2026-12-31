#!/usr/bin/env bash
# Remove the PLASMA Control Station. Configuration and data of the operator stay.
set -Eeuo pipefail

product=/opt/plasma/control-station
[[ $EUID == 0 ]] || { echo "run it with sudo" >&2; exit 77; }
[[ -f "$product/install/user" ]] || { echo "no installed Control Station" >&2; exit 66; }
exec 9>"$product/install/lock"
flock -n 9 || { echo "an installation is running" >&2; exit 75; }
cd /

user="$(<"$product/install/user")"
uid="$(id -u "$user" 2>/dev/null || true)"
user_systemctl() { runuser -u "$user" -- env -i PATH=/usr/bin:/bin XDG_RUNTIME_DIR="/run/user/$uid" systemctl --user "$@"; }
if [[ -n "$uid" ]]; then
  user_systemctl disable --now --quiet plasma-cs-console.service plasma-cs-manager.service
  user_systemctl stop plasma-cs-mock.service
fi
rm -f /etc/systemd/user/plasma-cs-manager.service /etc/systemd/user/plasma-cs-console.service \
  /etc/systemd/user/plasma-cs-mock.service
if [[ -n "$uid" ]]; then
  user_systemctl daemon-reload
  # Only if the installer had switched it on.
  [[ ! -f "$product/install/linger" ]] || loginctl disable-linger "$user"
fi
rm -rf /opt/plasma/control-station
rmdir /opt/plasma 2>/dev/null || true

echo "PLASMA Control Station is removed."
echo "Kept for $user: ~/.config/plasma/control-station and ~/.local/state/plasma/control-station"
