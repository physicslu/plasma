#!/usr/bin/env bash
# Owner's SSH-only observer. Does not launch, authorize, or control any job.
set -euo pipefail

repo="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
viewer="$repo/scripts/plasma_engineering_monitor.py"
session="plasma-monitor"

command -v tmux >/dev/null
command -v python3 >/dev/null
command -v sg >/dev/null
test -f "$viewer"
if [[ ${1:-} != "" && ${1:-} != "--reload" ]] || [[ $# -gt 1 ]]; then
  echo "Usage: bash tools/engineering/monitoring/plasma-engineering-monitor.sh [--reload]" >&2
  exit 2
fi

# A long-running tmux server retains the supplementary groups it had when
# started. Query the operator's CURRENT NSS membership, not the old server's
# group list. Refuse to start viewers if switching to the monitor group is not
# authorized; do not prompt for a group password or widen file permissions.
group="plasma-monitor"
if ! getent group "$group" >/dev/null ||
   ! id -nG "$(id -un)" | tr ' ' '\n' | grep -Fxq "$group"; then
  echo "MONITOR_GROUP_UNAVAILABLE: $group is not an operator group" >&2
  exit 1
fi

# Each viewer switches group INSIDE its tmux pane, even if the tmux server was
# created before the operator joined plasma-monitor.
# Do not make sg/Python the pane's final process. If either exits during
# startup, tmux otherwise removes the window before the layout check and
# reports "can't find window: 2", hiding the actual failure. Keep an
# operator-owned shell with a visible exit code instead. No automatic retries.
viewer_command() {
  local inner grouped_command launcher
  printf -v inner 'exec python3 -u %q view %s' "$viewer" "$1"
  printf -v grouped_command 'sg %q -c %q' "$group" "$inner"
  printf -v launcher '%s; rc=$?; printf "MONITOR_VIEWER_EXIT path=%s exit=%%s\\n" "$rc" >&2; exec bash' "$grouped_command" "$1"
  printf 'bash -c %q' "$launcher"
}

# Owned by the logged-in operator. Never change global tmux settings or
# touch another session. Force 1/2 even when the operator's base-index is 0.
# Retain existing viewers and their monitor state when migrating overview.
if ! tmux has-session -t "=$session" 2>/dev/null; then
  left="$(viewer_command path2)"
  tmux new-session -d -s "$session" -n path2 -c "$repo" "$left"
fi

windows="$(tmux list-windows -t "=$session" -F '#{window_name}' | paste -sd ' ' -)"
case "$windows" in
  overview)
    # Migrate legacy left/right layout without killing either viewer process.
    panes="$(tmux list-panes -t "$session:overview" -F '#{pane_id}' | wc -l)"
    if [ "$panes" -eq 2 ]; then
      right_pane="$(tmux list-panes -t "$session:overview" -F '#{pane_id}' | tail -n 1)"
      tmux break-pane -d -s "$right_pane" -t "$session:2" -n path3
    elif [ "$panes" -ne 1 ]; then
      echo "MONITOR_UNEXPECTED_PANE_COUNT: $panes" >&2
      exit 1
    fi
    tmux rename-window -t "$session:overview" path2
    ;;
  path2|path2\ path3)
    ;;
  *)
    echo "MONITOR_UNEXPECTED_WINDOWS: $windows" >&2
    exit 1
    ;;
esac

# Ensure Ctrl+A,1 and Ctrl+A,2 select the same logical paths regardless of
# tmux base-index. Never renumber or modify other tmux sessions.
path2_index="$(tmux display-message -p -t "$session:path2" '#{window_index}')"
if [ "$path2_index" != 1 ]; then
  tmux move-window -d -s "$session:path2" -t "$session:1"
fi
path2_panes="$(tmux list-panes -t "$session:1" -F '#{pane_id}' | wc -l)"
if [ "$path2_panes" -ne 1 ]; then
  echo "MONITOR_UNEXPECTED_PANE_COUNT: $path2_panes" >&2
  exit 1
fi

# display-message can resolve a missing named window to the current
# window and return success. Check the exact published window NAME instead.
if ! tmux list-windows -t "=$session" -F '#{window_name}' | grep -Fxq path3; then
  right="$(viewer_command path3)"
  tmux new-window -d -t "$session:2" -n path3 -c "$repo" "$right"
fi

path3_index="$(tmux display-message -p -t "$session:path3" '#{window_index}')"
path3_panes="$(tmux list-panes -t "$session:2" -F '#{pane_id}' | wc -l)"
if [ "$path3_index" != 2 ] || [ "$path3_panes" -ne 1 ]; then
  echo "MONITOR_UNEXPECTED_PATH3_LAYOUT: index=$path3_index panes=$path3_panes" >&2
  exit 1
fi

# --reload replaces observers only; never terminate a Worker.
if [[ ${1:-} == "--reload" ]]; then
  for path in path2 path3; do
    if [[ "$path" == path2 ]]; then idx=1; else idx=2; fi
    pane_pid="$(tmux display-message -p -t "$session:$idx" '#{pane_pid}')"
    if ! python3 - "$pane_pid" "$viewer" "$path" <<'PY'
import pathlib, sys
try:
    root = int(sys.argv[1])
    viewer = sys.argv[2]
    path = sys.argv[3]
    proc = {}
    for entry in pathlib.Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            parts = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            parent = int(parts[1])
            args = (entry / "cmdline").read_bytes().split(b"\0")
            proc[int(entry.name)] = (parent, [x.decode("utf-8", "replace") for x in args if x])
        except (OSError, ValueError, IndexError):
            continue
    pane_command = proc.get(root)
    if not pane_command or not pane_command[1] or (
            pathlib.Path(pane_command[1][0]).name not in {"bash", "sh"}):
        raise ValueError("pane is not a monitor shell")
    children = set()
    pending = [root]
    while pending:
        p = pending.pop()
        for pid, (parent, _) in proc.items():
            if parent == p and pid not in children:
                children.add(pid)
                pending.append(pid)
    active = [proc[pid][1] for pid in children if pid in proc]
    viewer_found = any(viewer in argv and "view" in argv and path in argv
                       for argv in active)
    if active and not viewer_found:
        raise ValueError("non-viewer process present")
    if viewer_found and any(
        argv and pathlib.Path(argv[0]).name not in
            {"bash", "sh", "sg", "python3", "python3.10"} for argv in active
    ):
        raise ValueError("unexpected viewer descendant")
except (ValueError, IndexError) as error:
    print("MONITOR_RELOAD_REFUSED:", error, file=sys.stderr)
    sys.exit(2)
PY
    then
      echo "MONITOR_RELOAD_REFUSED: $path has an active non-viewer process" >&2
      exit 2
    fi
  done
  # Check both first; only then replace the two observer panes.
  for path in path2 path3; do
    if [[ "$path" == path2 ]]; then idx=1; else idx=2; fi
    tmux respawn-pane -k -t "$session:$idx" -c "$repo" "$(viewer_command "$path")"
  done
fi

tmux select-window -t "$session:1"
exec tmux attach-session -t "=$session"
