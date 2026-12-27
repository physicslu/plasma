"""#1950: maintenance asks only whether something is programming now, and
``deploy`` repairs an installation instead of locking the operator out.

The real check, log code and profile functions run. systemd, the build and
HTTP peers are stand-ins; no installed Control Station is touched.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from plasma_manager import production_log as pl

ROOT = Path(__file__).resolve().parents[3]
BACKEND = ROOT / "utilities/plasmactl/backends/plasmactl-local-control-station"
SCRIPT = ROOT / "scripts/plasma_cs_deploy_preflight.py"
IDLE = {"busy": False, "owner_kind": None, "owner_id": None, "active_job_count": 0}
CONSOLE_AGAIN = "start --job-mode=ignore-dependencies plasma-control-station.service"
OFFLINE = "http://127.0.0.1:9"


@pytest.fixture()
def serve():
    servers = []

    def start(payload: dict, only: str | None = None) -> str:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps(payload).encode()
                self.send_response(200 if only is None or self.path == only else 404)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_port}"

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def ppu(serve, execution: dict | None = None, reservation: str = "NONE", **extra) -> str:
    return serve({"ok": True, "ppu": {"execution": {**IDLE, **(execution or {})},
                                      "resource_reservation": {"state": reservation}, **extra}})


def manager(serve, batch: str = "running") -> str:
    return serve({"ok": True, "manager": "alive", "batch": {"batch_id": "x1", "state": batch}})


def write_log(state: Path, *events: dict) -> None:
    log = pl.ProductionLog(state / pl.DIRECTORY_NAME)
    log.append([pl.event("TEST.EMPTY", "nothing"), *events], barrier=True)
    log.close()


def entity(kind: str, **fields) -> dict:
    return pl.event("TEST.ENTITY", kind, entity=kind, key="x1", new={f"{kind}_id": "x1", **fields})


def enroll(state: Path, *endpoints: str) -> None:
    (state / "registry.json").write_text(json.dumps(
        {"schema_version": 1, "ppus": [{"endpoint": endpoint} for endpoint in endpoints]}))


def tree(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes()
            for path in sorted(root.rglob("*")) if path.is_file()}


def check(state: Path, manager_url: str, endpoint: str) -> subprocess.CompletedProcess[str]:
    """As plasmactl runs it: base Python, isolated, no installed release."""
    before = tree(state)
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), "--maintenance", "--state-dir", str(state),
         "--manager-url", manager_url, "--ppu-endpoint", endpoint],
        capture_output=True, text=True, timeout=60, check=False)
    assert "Traceback" not in result.stderr, result.stderr
    assert tree(state) == before
    return result


def allowed(result: subprocess.CompletedProcess[str], *notes: str) -> None:
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == "PASS: nothing is programming now"
    for note in notes:
        assert note in result.stdout


# ------------------------------------------------------- what is running now

@pytest.mark.parametrize("kind", ["batch", "run"])
def test_unfinished_work_refuses_only_while_the_manager_runs(tmp_path, serve, kind) -> None:
    write_log(tmp_path, entity(kind, outcome=None, **({"unit_count": 0} if kind == "batch" else {})))
    result = check(tmp_path, manager(serve), ppu(serve))
    assert result.returncode == 2 and f"the Manager is running {kind.capitalize()} x1" in result.stdout
    allowed(check(tmp_path, OFFLINE, ppu(serve)), "the Manager does not run", "stays open")


def test_a_batch_that_a_crash_interrupted_does_not_refuse(tmp_path, serve) -> None:
    """The restarted Manager closes it at its first Batch request only; until
    then the log still says unfinished."""
    write_log(tmp_path, entity("batch", outcome=None, unit_count=0))
    allowed(check(tmp_path, manager(serve, batch="finished"), ppu(serve)))
    # This Manager cannot open its records, so it dispatches nothing.
    blind = serve({"ok": True, "manager": "alive"}, only="/api/health/live")
    allowed(check(tmp_path, blind, ppu(serve)), "the Manager cannot show Batch x1 (HTTP 404)")


@pytest.mark.parametrize("execution, reservation, refused", [
    ({"busy": True, "active_job_count": 1, "owner_kind": "rest_client"}, "NONE", True),
    ({}, "ACTIVE", True), ({}, "ACQUIRING", True), ({}, "RELEASING", True),
    ({}, "NONE", False), ({}, "EXPIRED", False), ({}, "RECOVERY_REQUIRED", False),
])
def test_a_working_ppu_refuses_and_a_blocked_one_does_not(
        tmp_path, serve, execution, reservation, refused) -> None:
    write_log(tmp_path)
    busy = ppu(serve, execution, reservation, operation_state="RECOVERY")
    # Not the configured one: every PPU of the registry is asked.
    enroll(tmp_path, ppu(serve), busy)
    result = check(tmp_path, manager(serve), ppu(serve))
    if refused:
        assert result.returncode == 2 and busy in result.stdout
    else:
        allowed(result)


# ------------------------------------------- what must never lock maintenance

@pytest.mark.parametrize("fields, note", [
    ({"outcome": "OUTCOME_UNKNOWN", "acknowledged": False}, "OUTCOME_UNKNOWN, not acknowledged"),
    ({"outcome": "PASS", "receipt": {"evidence_ack_pending": True}}, "evidence ACK pending"),
])
def test_open_results_are_reported_and_kept(tmp_path, serve, fields, note) -> None:
    write_log(tmp_path, entity("run", **fields))
    allowed(check(tmp_path, manager(serve), ppu(serve)), "stays open: Run x1", note)


def test_nothing_reachable_and_no_log_yet(tmp_path) -> None:
    allowed(check(tmp_path, OFFLINE, OFFLINE), "the Manager does not run", "no production log",
            f"PPU {OFFLINE} gave no usable status")


@pytest.mark.parametrize("damage", ["head", "line", "file", "all"])
def test_a_lost_or_damaged_log(tmp_path, serve, damage) -> None:
    write_log(tmp_path, entity("run", outcome=None))
    directory = tmp_path / pl.DIRECTORY_NAME
    log = next(directory.glob("*.log"))
    if damage == "head":
        (directory / pl.HEAD_NAME).write_text("{")
    elif damage == "line":
        log.write_bytes(b"garbage\n" + log.read_bytes())
    elif damage == "file":
        log.unlink()
    else:
        for path in directory.iterdir():
            path.unlink()
    note = "no production log" if damage == "all" else "the production log cannot be read"
    allowed(check(tmp_path, manager(serve), ppu(serve)), note)
    # The PPU still answers for itself.
    busy = ppu(serve, {"busy": True, "active_job_count": 1})
    assert check(tmp_path, manager(serve), busy).returncode == 2


@pytest.mark.parametrize("text", ["{", "[]", '{"ppus": [{}]}'])
def test_an_unreadable_registry_asks_the_configured_ppu(tmp_path, serve, text) -> None:
    (tmp_path / "registry.json").write_text(text)
    allowed(check(tmp_path, manager(serve), ppu(serve)), "PPU registry is unreadable")
    busy = ppu(serve, reservation="ACTIVE")
    assert check(tmp_path, manager(serve), busy).returncode == 2


def test_the_check_needs_only_the_standard_library() -> None:
    code = ("import runpy, sys; sys.modules['yaml'] = None; "
            f"m = runpy.run_path({str(SCRIPT)!r}); m['candidate_log_reader']()")
    assert subprocess.run([sys.executable, "-I", "-S", "-B", "-c", code], check=False).returncode == 0


# --------------------------------------------- the real deploy and restart

PROFILE = r"""
set -Eeuo pipefail
source "$BACKEND" help >/dev/null
base_python="$PYTHON"
ppu_endpoint="$PPU"
manager_port="$MANAGER_PORT"
rebuild_catalog="${REBUILD:-0}"
require_linux_user_runtime() { :; }
require_clean_source() { :; }
resolve_base_python() { :; }
current_sha() { echo "$SHA"; }
validate_release_selector() { [[ ! -e "$1/selector-broken" ]]; }
wait_for_http() { [[ "${FAIL_START:-0}" != 1 ]]; }
verify_profile() { echo VERIFY >> "$HOME/events"; }
write_units() {
  mkdir -p "$unit_dir"
  for unit in "$manager_unit" "$console_unit" "$mock_ppu_unit"; do printf '%s\n# new\n' "$unit_marker" > "$unit"; done
}
seed_release_catalog() { echo "SEED $1" >> "$HOME/events"; echo product > "$catalog_sqlite"; }
systemctl() {
  local line="${*#--user}"; line="${line# }"
  echo "$line" >> "$HOME/events"
  # Work that starts at the very moment the Console stops.
  [[ -z "${ON_STOP:-}" || "$line" != "stop plasma-control-station.service" ]] || echo "$ON_STOP" > "$registry_state"
  [[ "$*" != *is-active* ]] || [[ "$*" != *mock* && "${ACTIVE:-1}" == 1 ]]
}
# Only the build itself is a stand-in: it makes the same release again.
ensure_nvm_node22_path() {
  echo "BUILD $release" >> "$HOME/events"
  cp -a "$HOME/built" "$release"
  prepared_release="$release"
  build_done=1
}
require_command() { [[ "$1" != npm ]] || return 0; }
eval "$(declare -f prepare_release | sed 's/^    ensure_nvm_node22_path;$/    ensure_nvm_node22_path; return 0;/')"
"$@"
"""


class Profile:
    """An installed profile in its own HOME."""
    old, new = "a" * 40, "b" * 40

    def __init__(self, home: Path, manager_url: str, endpoint: str) -> None:
        self.home, self.endpoint = home, endpoint
        self.manager_port = manager_url.rsplit(":", 1)[1]
        self.data = home / ".local/share/plasma/local-control-station"
        self.state = home / ".local/state/plasma/local-control-station"
        self.config = home / ".config/plasma/local-control-station"
        self.units = home / ".config/systemd/user"
        self.current, self.record = self.data / "current", self.state / "install.json"
        self.catalog = self.state / "catalog.sqlite3"
        for path in (self.data / "releases", self.state, self.config, self.units):
            path.mkdir(parents=True)
        self.release(self.data / "releases" / self.old[:12], self.old)
        self.release(home / "built", self.new)
        self.current.symlink_to(self.data / "releases" / self.old[:12])
        self.record.write_text(json.dumps({"git_sha": self.old, "release_id": self.old[:12]}))
        self.catalog.write_text("catalog with saved Profiles")
        (self.config / "profile.env").write_text("# old\n")
        (self.config / "manager.yaml").write_text("# old\n")
        for name in ("plasma-local-manager.service", "plasma-control-station.service"):
            (self.units / name).write_text("# Managed by Plasma local-control-station profile\n# old\n")
        write_log(self.state)

    @staticmethod
    def release(path: Path, sha: str) -> None:
        for name in ("venv/bin", "web", "ppu-control-plane"):
            (path / name).mkdir(parents=True)
        (path / "web/server.js").touch()
        (path / "ppu-control-plane/ppu-bootstrap-service.py").touch()
        (path / "release.json").write_text(json.dumps({"schema_version": 2, "git_sha": sha}))
        python = path / "venv/bin/python"
        python.write_text(f'#!/bin/bash\n[[ "$*" != *create_app* ]] || exit 0\nshift\n[[ "$1" != -B ]] || shift\n'
                          f'PYTHONPATH="{":".join(filter(None, sys.path))}" exec "{sys.executable}" -B "$@"\n')
        python.chmod(0o755)

    def run(self, command: str, sha: str | None = None, **env) -> subprocess.CompletedProcess[str]:
        (self.home / "events").unlink(missing_ok=True)
        base = {key: value for key, value in os.environ.items() if not key.startswith(("PLASMA", "XDG_"))}
        return subprocess.run(
            ["bash", "-c", PROFILE, "profile", command], capture_output=True, text=True, timeout=90, check=False,
            env={**base, "HOME": str(self.home), "BACKEND": str(BACKEND), "PYTHON": sys.executable,
                 "PPU": self.endpoint, "MANAGER_PORT": self.manager_port, "SHA": sha or self.new, **env})

    @property
    def events(self) -> list[str]:
        path = self.home / "events"
        return path.read_text().splitlines() if path.exists() else []

    def files(self) -> dict[str, bytes]:
        return {name: data for name, data in tree(self.home).items() if name != "events"}


@pytest.fixture()
def profile(tmp_path, serve) -> Profile:
    return Profile(tmp_path / "home", manager(serve), ppu(serve))


def succeeded(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 0, result.stdout + result.stderr


def test_deploy_and_restart_with_everything_offline(profile) -> None:
    profile.endpoint, profile.manager_port = OFFLINE, "9"
    succeeded(profile.run("restart_profile", ACTIVE="0"))
    succeeded(profile.run("deploy_profile", ACTIVE="0"))
    assert profile.current.resolve().name == profile.new[:12]
    assert json.loads(profile.record.read_text())["git_sha"] == profile.new


@pytest.mark.parametrize("command", ["deploy_profile", "restart_profile"])
def test_running_work_changes_nothing(profile, serve, command) -> None:
    enroll(profile.state, profile.endpoint, ppu(serve, reservation="ACTIVE"))
    before = profile.files()
    result = profile.run(command)
    assert result.returncode != 0 and "Reservation ACTIVE" in result.stdout
    assert "maintenance refused" in result.stderr
    assert profile.files() == before
    assert not [event for event in profile.events if "restart" in event or "stop plasma-local-manager" in event]
    # Where the Console was stopped for the last check, it runs again.
    stopped = [event for event in profile.events if event.startswith(("stop", "start"))]
    assert stopped == ([] if command == "deploy_profile" else
                       ["stop plasma-control-station.service", CONSOLE_AGAIN])


def test_work_started_during_the_build_is_seen_with_the_console_stopped(profile, serve) -> None:
    busy = ppu(serve, {"busy": True, "active_job_count": 1})
    registry = json.dumps({"schema_version": 1, "ppus": [{"endpoint": busy}]})
    result = profile.run("deploy_profile", ON_STOP=registry)
    assert result.returncode != 0 and "1 active Job(s)" in result.stdout, result.stdout + result.stderr
    assert profile.current.resolve().name == profile.old[:12]
    assert profile.events[-1] == CONSOLE_AGAIN
    assert not [event for event in profile.events if event.startswith("restart")]


@pytest.mark.parametrize("damage", ["head", "gone"])
def test_a_lost_log_locks_neither_deploy_nor_restart(profile, damage) -> None:
    head = profile.state / pl.DIRECTORY_NAME / pl.HEAD_NAME
    head.write_text("{") if damage == "head" else head.unlink()
    before = tree(profile.state / pl.DIRECTORY_NAME)
    succeeded(profile.run("restart_profile"))
    succeeded(profile.run("deploy_profile"))
    assert tree(profile.state / pl.DIRECTORY_NAME) == before


DAMAGE = {
    "record lost": lambda p: p.record.unlink(),
    "record unreadable": lambda p: p.record.write_text("{"),
    "record of another release": lambda p: p.record.write_text(
        json.dumps({"git_sha": p.new, "release_id": p.new[:12]})),   # killed between link and record
    "link lost": lambda p: p.current.unlink(),
    "python lost": lambda p: (p.current / "venv/bin/python").unlink(),
    "release record lost": lambda p: (p.current / "release.json").unlink(),
    "unit lost": lambda p: (p.units / "plasma-local-manager.service").unlink(),
    "configuration lost": lambda p: (p.config / "manager.yaml").unlink(),
}


@pytest.mark.parametrize("damage", DAMAGE)
def test_restart_names_deploy_and_deploy_repairs(profile, damage) -> None:
    DAMAGE[damage](profile)
    kept = {name: data for name, data in tree(profile.state).items() if name != "install.json"}
    result = profile.run("restart_profile")
    assert result.returncode != 0 and "plasmactl deploy local-control-station" in result.stderr
    assert not [event for event in profile.events if event.startswith(("stop", "restart"))]
    result = profile.run("deploy_profile")
    succeeded(result)
    assert "incomplete or damaged" in result.stdout
    assert {name: data for name, data in tree(profile.state).items() if name != "install.json"} == kept
    succeeded(profile.run("restart_profile"))


@pytest.mark.parametrize("damage", ["python lost", "release record lost"])
def test_the_damaged_active_release_is_rebuilt_beside_itself(profile, damage) -> None:
    DAMAGE[damage](profile)
    broken = profile.current.resolve()
    before = tree(broken)
    profile.release(profile.home / "again", profile.old)
    for _ in range(2):                              # the second one uses the repaired release
        (profile.home / "built").rename(profile.home / "other")
        (profile.home / "again").rename(profile.home / "built")
        succeeded(profile.run("deploy_profile", sha=profile.old))
        (profile.home / "built").rename(profile.home / "again")
        (profile.home / "other").rename(profile.home / "built")
        assert profile.current.resolve() == broken.with_name(broken.name + "-2")
        assert json.loads(profile.record.read_text())["release_id"] == broken.name + "-2"
        assert tree(broken) == before
    assert not [event for event in profile.events if event.startswith("BUILD")]
    succeeded(profile.run("restart_profile"))


def test_a_failed_repair_restores_what_was_there(profile) -> None:
    profile.record.unlink()
    (profile.units / "plasma-control-station.service").unlink()
    before = {name: data for name, data in profile.files().items() if "/releases/" not in name}
    result = profile.run("deploy_profile", FAIL_START="1")
    assert result.returncode != 0 and "restoring previous" in result.stdout
    assert {name: data for name, data in profile.files().items() if "/releases/" not in name} == before
    assert profile.current.resolve().name == profile.old[:12]


def test_a_unit_of_someone_else_is_never_replaced(profile) -> None:
    profile.record.unlink()
    unit = profile.units / "plasma-local-manager.service"
    unit.write_text("[Service]\nExecStart=/usr/bin/other\n")
    result = profile.run("deploy_profile")
    assert result.returncode != 0 and "not owned by" in result.stderr
    assert "other" in unit.read_text()


def test_nothing_installed_is_not_repaired(profile) -> None:
    for path in (profile.record, profile.current, profile.units / "plasma-local-manager.service"):
        path.unlink()
    result = profile.run("deploy_profile")
    assert result.returncode != 0 and "is not installed" in result.stderr


def test_a_lost_catalog_is_rebuilt_only_on_confirmation(profile) -> None:
    profile.catalog.unlink()
    left = profile.catalog.with_name("catalog.sqlite3-wal")
    left.write_text("rows of the lost file")
    before = profile.files()
    result = profile.run("deploy_profile")
    assert result.returncode != 0
    assert "Programming Profiles saved in it cannot be recovered" in result.stderr
    assert "--rebuild-catalog" in result.stderr
    assert profile.files() == before and profile.events == []

    result = profile.run("deploy_profile", REBUILD="1")
    succeeded(result)
    assert "WARNING: Product Catalog rebuilt with product data only" in result.stdout
    assert profile.catalog.read_text() == "product\n" and not left.exists()
    kept = list(profile.state.glob("catalog.sqlite3-wal.lost.*"))
    assert [path.read_text() for path in kept] == ["rows of the lost file"]


def test_an_existing_catalog_is_never_rebuilt(profile) -> None:
    succeeded(profile.run("deploy_profile", REBUILD="1"))
    assert profile.catalog.read_text() == "catalog with saved Profiles"
    assert not [event for event in profile.events if event.startswith("SEED")]


def test_a_version_that_cannot_read_the_log_is_refused(profile) -> None:
    python = profile.home / "built/venv/bin/python"
    text = python.read_text()
    python.write_text(text.replace("shift\n", '[[ "$*" != *read_open_state* ]] || exit 1\nshift\n', 1))
    before = {name: data for name, data in profile.files().items() if "/releases/" not in name}
    result = profile.run("deploy_profile")
    assert result.returncode != 0 and "cannot read the production log" in result.stderr
    assert {name: data for name, data in profile.files().items() if "/releases/" not in name} == before
    assert profile.events[-1] == CONSOLE_AGAIN
    # The installed version cannot read it either: nothing gets worse.
    (profile.state / pl.DIRECTORY_NAME / pl.HEAD_NAME).write_text("{")
    succeeded(profile.run("deploy_profile"))


def test_rebuild_catalog_is_an_option_of_deploy_only() -> None:
    result = subprocess.run(["bash", str(BACKEND), "restart", "--rebuild-catalog"],
                            capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode != 0 and "valid only for deploy" in result.stderr
