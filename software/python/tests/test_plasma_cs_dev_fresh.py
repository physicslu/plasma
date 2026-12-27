"""Host-only mock of developer fresh-State CLI cutover (never touches real systemd)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from plasma_manager import production_log as pl
from plasma_manager.bootstrap import BootstrapCredentialStore
from plasma_manager.registry import PPURegistryStore


ROOT = Path(__file__).resolve().parents[3]
BACKEND = ROOT / "utilities/plasmactl/backends/plasmactl-local-control-station"
HARNESS = r"""
set -Eeuo pipefail
source "$1" help >/dev/null
root="$2"
state_home="$root/statehome"
state_dir="$state_home/plasma/local-control-station"
catalog_sqlite="$state_dir/catalog.sqlite3"
if [[ "${MODE:-success}" == "external" ]]; then
  catalog_sqlite="$root/external.sqlite3"
fi
config_home="$root/config"
config_dir="$config_home/plasma/local-control-station"
config_file="$config_dir/profile.env"
manager_config="$config_dir/manager.yaml"
unit_dir="$config_home/systemd/user"
manager_unit="$unit_dir/plasma-local-manager.service"
console_unit="$unit_dir/plasma-control-station.service"
evidence="$state_dir/install.json"
release_root="$root/releases"
current_link="$root/current"
mkdir -p "$state_dir" "$config_dir" "$unit_dir" "$release_root/old" "$release_root/new"
printf 'ORIGINAL_HISTORY\n' > "$state_dir/old-journal.json"
printf 'ORIGINAL_CATALOG\n' > "$catalog_sqlite"
printf 'OLD_INSTALL\n' > "$evidence"
printf 'OLD_PROFILE\n' > "$config_file"
printf 'OLD_MANAGER_CONFIG\n' > "$manager_config"
printf 'OLD_MANAGER_UNIT\n' > "$manager_unit"
printf 'OLD_CONSOLE_UNIT\n' > "$console_unit"
if [[ "${PAIRING:-0}" == 1 ]]; then
  printf '%s\n' '{"schema_version":1,"ppus":[{"endpoint":"http://z2.local:18080","alias":"z2","lifecycle":"commissioned","registered_at":"2026-01-01T00:00:00Z","updated_at":"2026-01-01T00:00:00Z"}]}' > "$state_dir/registry.json"
  printf '%s\n' '{"schema_version":2,"credentials":{"z2":{"device_id":"ppu-device-z2-0001","token":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","updated_at":"2026-01-01T00:00:00Z","generation":7,"controller_id":"controller-1"}}}' > "$state_dir/bootstrap-credentials.json"
  chmod 600 "$state_dir/bootstrap-credentials.json"
fi
if [[ "${MODE:-success}" == "symlink" ]]; then
  ln -sfn "$state_dir/old-journal.json" "$state_dir/registry.json"
fi
ln -s "$release_root/old" "$current_link"
dev_fresh_state="${FRESH:-1}"
current_sha() { printf '%040d\n' 0; }
prepare_release() { prepared_release="$release_root/new"; }
seed_release_catalog() {
  printf 'SEED_CATALOG\n' >> "$root/events"
  [[ ! -e "$catalog_sqlite" ]] || return 1
  if [[ "${MODE:-success}" == "seed-failure" ]]; then
    printf 'PARTIAL_CATALOG\n' > "$catalog_sqlite"
    return 1
  fi
  printf 'NEW_PRODUCT_CATALOG\n' > "$catalog_sqlite"
}
if [[ "${REAL_LOG:-0}" != 1 ]]; then
  check_no_open_transactions() { printf 'OPEN_CHECK\n' >> "$root/events"; }
  start_new_production_log() { printf 'NEW_LOG %s\n' "$2" >> "$root/events"; }
fi
require_linux_user_runtime() { :; }
require_command() { :; }
resolve_base_python() { :; }
validate_settings() { :; }
require_clean_source() { :; }
require_owned_installation() { :; }
systemctl() {
  printf 'SYSTEMCTL %s\n' "$*" >> "$root/events"
  return 0
}
check_development_ppu_idle() {
  printf 'PPU_IDLE_CHECK\n' >> "$root/events"
  [[ "${MODE:-success}" != "busy" ]]
}
run_deployment_preflight() {
  printf 'PREFLIGHT_CHECK\n' >> "$root/events"
  [[ "${MODE:-success}" == "ordinary" ]]
}
write_profile_config() { printf 'NEW_PROFILE\n' > "$config_file"; }
write_manager_config() {
  printf 'NEW_MANAGER_CONFIG\n' > "$manager_config"
  [[ "${MODE:-success}" != "rollback" ]]
}
write_units() {
  printf 'NEW_MANAGER_UNIT\n' > "$manager_unit"
  printf 'NEW_CONSOLE_UNIT\n' > "$console_unit"
}
write_evidence() { printf 'NEW_INSTALL\n' > "$evidence"; }
wait_for_http() { :; }
verify_profile() { printf 'VERIFY_OK\n' >> "$root/events"; }
deploy_profile
"""


def invoke(tmp_path: Path, mode: str, *, paired: bool = False, fresh: bool = True,
           real_log: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", HARNESS, "test-fresh", str(BACKEND), str(tmp_path)],
        capture_output=True, text=True, timeout=30,
        env={"MODE": mode, "PAIRING": "1" if paired else "0", "FRESH": "1" if fresh else "0",
             "REAL_LOG": "1" if real_log else "0", "PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
        check=False,
    )


def test_backend_shell_syntax() -> None:
    p = subprocess.run(["bash", "-n", str(BACKEND)], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr


def test_development_fresh_state_archives_and_activates_without_journal_migration(tmp_path: Path) -> None:
    result = invoke(tmp_path, "success")
    assert result.returncode == 0, result.stdout + result.stderr
    state = tmp_path / "statehome/plasma/local-control-station"
    assert (state / "install.json").read_text() == "NEW_INSTALL\n"
    assert not (state / "old-journal.json").exists()
    archive = list(state.parent.glob("local-control-station.archive.*"))
    assert len(archive) == 1
    assert (archive[0] / "old-journal.json").read_text() == "ORIGINAL_HISTORY\n"
    assert (archive[0] / "install.json").read_text() == "OLD_INSTALL\n"
    assert (archive[0] / "catalog.sqlite3").read_text() == "ORIGINAL_CATALOG\n"
    assert (state / "catalog.sqlite3").read_text() == "NEW_PRODUCT_CATALOG\n"
    assert not (state / "registry.json").exists()
    assert not (state / "bootstrap-credentials.json").exists()
    assert (tmp_path / "current").resolve() == tmp_path / "releases/new"
    events = (tmp_path / "events").read_text()
    assert events.count("PPU_IDLE_CHECK") == 3
    assert events.index("SYSTEMCTL --user stop plasma-control-station.service") < (
        events.index("SYSTEMCTL --user stop plasma-local-manager.service"))
    assert events.index("OPEN_CHECK") < events.index("SYSTEMCTL --user stop")
    assert events.index(f"NEW_LOG {archive[0]}") < events.index(
        "SYSTEMCTL --user restart plasma-local-manager.service")
    assert "SYSTEMCTL --user restart plasma-control-station.service" in events
    assert "PREFLIGHT_CHECK" not in events
    assert "VERIFY_OK" in events
    assert "dev-fresh PASS" in result.stdout


def test_development_fresh_state_preserves_pairing_identity(tmp_path: Path) -> None:
    result = invoke(tmp_path, "success", paired=True)
    assert result.returncode == 0, result.stdout + result.stderr
    state = tmp_path / "statehome/plasma/local-control-station"
    archive = next(state.parent.glob("local-control-station.archive.*"))
    for name in ("registry.json", "bootstrap-credentials.json"):
        assert (state / name).read_bytes() == (archive / name).read_bytes()
    credential = json.loads((state / "bootstrap-credentials.json").read_text())["credentials"]["z2"]
    assert credential["device_id"] == "ppu-device-z2-0001"
    assert credential["token"] == "a" * 32
    assert credential["generation"] == 7
    assert credential["controller_id"] == "controller-1"
    assert PPURegistryStore((), state / "registry.json").record_by_alias("z2") is not None
    loaded = BootstrapCredentialStore(state / "bootstrap-credentials.json").record_for("z2")
    assert (loaded.device_id, loaded.token, loaded.generation, loaded.controller_id) == (
        "ppu-device-z2-0001", "a" * 32, 7, "controller-1")
    assert (state / "bootstrap-credentials.json").stat().st_mode & 0o777 == 0o600
    assert not (state / "old-journal.json").exists()


def real_log_state(tmp_path: Path, *events: dict) -> Path:
    """A used Controller: real log and history, and the release's real Python."""
    state = tmp_path / "statehome/plasma/local-control-station"
    log = pl.ProductionLog(state / pl.DIRECTORY_NAME)
    log.append([pl.event("CYCLE.SETTLED", outcome, category="DAT", record={
        "type": "probe", "batch_id": "b1", "n": n, "outcome": outcome})
        for n, outcome in enumerate(("PASS", "OUTCOME_UNKNOWN"))], barrier=True)
    for item in events:
        log.append([item], barrier=True)
    log.close()
    python = tmp_path / "releases/new/venv/bin/python"
    python.parent.mkdir(parents=True)
    path = ":".join(entry for entry in sys.path if entry)
    python.write_text(f'#!/bin/bash\n[[ "$1 $2" == "-I -B" ]] || exit 9\n'
                      f'PYTHONPATH="{path}" exec "{sys.executable}" -B "${{@:3}}"\n')
    python.chmod(0o755)
    return state


def tree(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes() for path in sorted(root.rglob("*"))
            if path.is_file() and path.name != pl.LOCK_NAME}


def test_development_fresh_state_keeps_pairing_and_history_and_starts_a_real_log(tmp_path: Path) -> None:
    state = real_log_state(tmp_path)
    old = tree(state / pl.HISTORY_DIRECTORY_NAME)
    for turn in (1, 2):                                   # and again on the result
        result = invoke(tmp_path, "success", paired=True, real_log=True)
        assert result.returncode == 0, result.stdout + result.stderr
        history = tree(state / pl.HISTORY_DIRECTORY_NAME)
        assert old.items() <= history.items() and len(history) == len(old) + 1
        old = history
        assert PPURegistryStore((), state / "registry.json").record_by_alias("z2") is not None
        assert BootstrapCredentialStore(state / "bootstrap-credentials.json").paired("z2")
        # The Manager's own start on it: used before, and not a lost log.
        log = pl.ProductionLog(state / pl.DIRECTORY_NAME, established=True)
        assert log.fresh is False and not any(log.entities(kind) for kind in pl.ENTITY_KINDS)
        assert [line["data"]["record"]["outcome"] for line in log.scan(events=("CYCLE.SETTLED",))] == [
            "PASS", "OUTCOME_UNKNOWN"]
        log.close()
        seqs = [r["seq"] for name in pl._log_files(state / pl.HISTORY_DIRECTORY_NAME)
                for _o, _n, r in pl.iter_lines(state / pl.HISTORY_DIRECTORY_NAME / name)]
        assert seqs == list(range(1, len(seqs) + 1))
        old = tree(state / pl.HISTORY_DIRECTORY_NAME)
        assert len(list(state.parent.glob("local-control-station.archive.*"))) == turn


OPEN = {
    "running": {"outcome": None},
    "unknown": {"outcome": "OUTCOME_UNKNOWN", "acknowledged": False},
    "ack pending": {"outcome": "PASS", "receipt": {"evidence_ack_pending": True}},
}


def run_event(**fields) -> dict:
    return pl.event("RUN.ACCEPTED", "r1", entity="run", key="r1", new={"run_id": "r1", **fields})


def test_development_fresh_state_after_a_reclaim_keeps_all_history(tmp_path: Path) -> None:
    """Permanent files whose log file was reclaimed (#1957)."""
    state = real_log_state(tmp_path)
    log = pl.ProductionLog(state / pl.DIRECTORY_NAME)
    for _ in range(4):
        log.rotate("manual")
    log.close()
    old = tree(state / pl.HISTORY_DIRECTORY_NAME)
    assert len(pl._log_files(state / pl.DIRECTORY_NAME)) == 2 and len(old) == 6
    result = invoke(tmp_path, "success", paired=True, real_log=True)
    assert result.returncode == 0, result.stdout + result.stderr
    history = tree(state / pl.HISTORY_DIRECTORY_NAME)
    assert old.items() <= history.items() and len(history) == len(old) + 1
    log = pl.ProductionLog(state / pl.DIRECTORY_NAME, established=True)
    log.rotate("manual")
    log.rotate("manual")
    assert [line["data"]["record"]["outcome"] for line in log.scan(events=("CYCLE.SETTLED",))] == [
        "PASS", "OUTCOME_UNKNOWN"]
    log.close()
    seqs = [r["seq"] for name in pl._log_files(state / pl.HISTORY_DIRECTORY_NAME)
            for _o, _n, r in pl.iter_lines(state / pl.HISTORY_DIRECTORY_NAME / name)]
    assert seqs == sorted(set(seqs))


@pytest.mark.parametrize("kind", OPEN)
def test_development_fresh_state_refuses_open_work_before_any_change(tmp_path: Path, kind: str) -> None:
    state = real_log_state(tmp_path, run_event(**OPEN[kind]))
    before = {name: data for name, data in tree(state).items() if name.startswith("production-")}
    result = invoke(tmp_path, "success", paired=True, real_log=True)
    assert result.returncode != 0
    assert "PRODUCTION_LOG_OPEN_ITEMS" in result.stderr and "Run r1" in result.stderr
    assert {name: data for name, data in tree(state).items() if name.startswith("production-")} == before
    assert "SYSTEMCTL --user stop" not in (tmp_path / "events").read_text()
    assert not list(state.parent.glob("local-control-station.archive.*"))


def test_work_accepted_after_the_first_check_restores_the_old_state(tmp_path: Path) -> None:
    state = real_log_state(tmp_path, run_event(**OPEN["unknown"]))
    before = {name: data for name, data in tree(state).items() if name.startswith("production-")}
    python = tmp_path / "releases/new/venv/bin/python"     # the first check saw nothing yet
    python.write_text(python.read_text().replace(
        "exit 9\n", 'exit 9\n[[ "$5" != check-open ]] || exit 0\n'))
    result = invoke(tmp_path, "success", paired=True, real_log=True)
    assert result.returncode != 0 and "PRODUCTION_LOG_OPEN_ITEMS" in result.stderr
    assert {name: data for name, data in tree(state).items() if name.startswith("production-")} == before
    assert (tmp_path / "current").resolve() == tmp_path / "releases/old"
    assert "SYSTEMCTL --user restart plasma-local-manager.service" in (tmp_path / "events").read_text()


def test_development_fresh_state_is_the_way_out_of_a_damaged_log(tmp_path: Path) -> None:
    state = real_log_state(tmp_path, run_event(**OPEN["unknown"]))
    (state / pl.DIRECTORY_NAME / pl.HEAD_NAME).write_text("{")
    result = invoke(tmp_path, "success", paired=True, real_log=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "open results cannot be listed" in result.stdout
    history = "".join(path.read_text() for path in (state / pl.HISTORY_DIRECTORY_NAME).glob("*.log"))
    assert "open results are unknown" in history and "OUTCOME_UNKNOWN" in history


def test_ordinary_deploy_keeps_existing_state_and_preflight(tmp_path: Path) -> None:
    result = invoke(tmp_path, "ordinary", paired=True, fresh=False)
    assert result.returncode == 0, result.stdout + result.stderr
    state = tmp_path / "statehome/plasma/local-control-station"
    assert (state / "old-journal.json").read_text() == "ORIGINAL_HISTORY\n"
    assert (state / "registry.json").exists()
    assert (state / "bootstrap-credentials.json").exists()
    assert not list(state.parent.glob("local-control-station.archive.*"))
    events = (tmp_path / "events").read_text()
    assert (state / "catalog.sqlite3").read_text() == "ORIGINAL_CATALOG\n"
    assert "SEED_CATALOG" not in events
    assert events.count("PREFLIGHT_CHECK") == 2
    assert "PPU_IDLE_CHECK" not in events


def test_failed_development_cutover_restores_old_state_and_release(tmp_path: Path) -> None:
    result = invoke(tmp_path, "rollback", paired=True)
    assert result.returncode != 0
    assert "activation failed" in result.stdout
    state = tmp_path / "statehome/plasma/local-control-station"
    assert (state / "old-journal.json").read_text() == "ORIGINAL_HISTORY\n"
    assert (state / "install.json").read_text() == "OLD_INSTALL\n"
    assert (state / "registry.json").exists()
    assert (state / "bootstrap-credentials.json").exists()
    assert (tmp_path / "current").resolve() == tmp_path / "releases/old"
    assert (tmp_path / "config/plasma/local-control-station/manager.yaml").read_text() == (
        "OLD_MANAGER_CONFIG\n")
    events = (tmp_path / "events").read_text()
    assert "SYSTEMCTL --user restart plasma-local-manager.service" in events
    assert "SYSTEMCTL --user restart plasma-control-station.service" in events
    assert not list(state.parent.glob("local-control-station.archive.*"))
    assert len(list(state.parent.glob("local-control-station.failed.*"))) == 1


def test_development_fresh_state_rejects_symlink_pairing_file_and_restores_state(tmp_path: Path) -> None:
    result = invoke(tmp_path, "symlink", paired=True)
    assert result.returncode != 0
    assert "pairing state is not a regular file: registry.json" in result.stdout
    state = tmp_path / "statehome/plasma/local-control-station"
    assert (state / "registry.json").is_symlink()
    assert (state / "bootstrap-credentials.json").exists()
    assert (tmp_path / "current").resolve() == tmp_path / "releases/old"
    assert not list(state.parent.glob("local-control-station.archive.*"))


def test_busy_ppu_refuses_cutover_before_services_stop(tmp_path: Path) -> None:
    result = invoke(tmp_path, "busy")
    assert result.returncode != 0
    state = tmp_path / "statehome/plasma/local-control-station"
    assert (state / "old-journal.json").read_text() == "ORIGINAL_HISTORY\n"
    assert (tmp_path / "current").resolve() == tmp_path / "releases/old"
    assert not list(state.parent.glob("local-control-station.archive.*"))
    assert "SYSTEMCTL --user stop" not in (tmp_path / "events").read_text()

def test_failed_catalog_seed_restores_original_state_and_release(tmp_path: Path) -> None:
    result = invoke(tmp_path, "seed-failure", paired=True)
    assert result.returncode != 0
    assert "activation failed" in result.stdout
    state = tmp_path / "statehome/plasma/local-control-station"
    assert (state / "catalog.sqlite3").read_text() == "ORIGINAL_CATALOG\n"
    assert (state / "old-journal.json").read_text() == "ORIGINAL_HISTORY\n"
    assert (state / "registry.json").exists()
    assert (state / "bootstrap-credentials.json").exists()
    assert (tmp_path / "current").resolve() == tmp_path / "releases/old"
    failed = list(state.parent.glob("local-control-station.failed.*"))
    assert len(failed) == 1
    assert (failed[0] / "catalog.sqlite3").read_text() == "PARTIAL_CATALOG\n"
    assert not list(state.parent.glob("local-control-station.archive.*"))


def test_dev_fresh_rejects_external_catalog_before_service_changes(tmp_path: Path) -> None:
    result = invoke(tmp_path, "external")
    assert result.returncode != 0
    assert "dev-fresh cannot replace an external Catalog path" in result.stderr
    assert (tmp_path / "external.sqlite3").read_text() == "ORIGINAL_CATALOG\n"
    state = tmp_path / "statehome/plasma/local-control-station"
    assert (state / "old-journal.json").read_text() == "ORIGINAL_HISTORY\n"
    assert (tmp_path / "current").resolve() == tmp_path / "releases/old"
    assert not list(state.parent.glob("local-control-station.archive.*"))
    assert not (tmp_path / "events").exists()


# Integration through the real deploy_profile function and historical writer.
# Reuse the same Coordinator acceptance matrix with actual user-systemd on
# an empty GitHub-hosted Linux runner. The PPU/Manager HTTP and release build
# remain isolated software fixtures; never touch a real Control Station.
@pytest.mark.parametrize("native", [False, True], ids=["controlled", "native-systemd"])
def test_production_log_cutover_coordinator(tmp_path, native, request, monkeypatch):
    import hashlib
    import importlib.util
    import os
    import sys
    import shutil
    import socket
    import tempfile
    import threading
    import time
    import urllib.error
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from plasma_manager import production_log as current
    from plasma_manager.config import PPURegistryEntry

    manager_name = "plasma-local-manager.service"
    console_name = "plasma-control-station.service"
    manager_port = 18280
    endpoints = ["http://one", "http://two"]
    unit_dir = None
    real_systemctl = shutil.which("systemctl")

    def native_evidence(message):
        reporter = request.config.pluginmanager.getplugin("terminalreporter")
        if reporter is not None:
            reporter.write_line(f"PL02-PL04 NATIVE COORDINATOR: {message}")

    def native_ctl(*args, check=True):
        result = subprocess.run([real_systemctl, "--user", *args], capture_output=True,
                                text=True, check=False, timeout=30)
        if check and result.returncode:
            pytest.fail(f"native systemctl {args}: {result.stdout} {result.stderr}")
        return result

    def wait_until(predicate):
        for _ in range(100):
            if predicate():
                return
            time.sleep(0.1)
        status = native_ctl("show", "-p", "ActiveState", "-p", "MainPID", "-p", "Result",
                            manager_name, check=False)
        journal = subprocess.run(["journalctl", "--user", "-u", manager_name, "-n", "30", "--no-pager"],
                                 capture_output=True, text=True, check=False, timeout=15)
        pytest.fail(f"native test service did not reach its expected state:\n{status.stdout}\n{journal.stdout}")

    if native:
        if (os.environ.get("GITHUB_ACTIONS") != "true"
                or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
                or not sys.platform.startswith("linux") or not real_systemctl):
            native_evidence("NOT_RUN (not GitHub-hosted Linux)")
            pytest.skip("native acceptance requires an isolated GitHub-hosted Linux runner")
        runtime = Path(f"/run/user/{os.getuid()}")
        if (runtime / "bus").is_socket():
            monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
            monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime}/bus")
        probe = native_ctl("show-environment", check=False)
        if probe.returncode:
            native_evidence(f"NOT_RUN (user-systemd bus: {probe.stderr.strip()})")
            pytest.skip(f"native user-systemd bus unavailable: {probe.stderr.strip()}")
        unit_dir = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd/user"
        if not unit_dir.resolve().is_relative_to(Path.home().resolve()):
            pytest.skip("native user unit directory is outside the isolated runner home")
        names = (manager_name, console_name)
        for name in (*names, "plasma-mock-ppu.service"):
            assert native_ctl("show", "-p", "LoadState", "--value", name, check=False).stdout.strip() == "not-found", (
                f"refusing native test on a runner with existing unit {name}")
            assert not any(os.path.lexists(path) for path in
                           (unit_dir / name, unit_dir / (name + ".d"), unit_dir / "default.target.wants" / name))
        # Real systemd PrivateTmp must not hide fixture files beneath /tmp.
        owned = tempfile.TemporaryDirectory(prefix=".plasma-cutover-", dir=Path.home())
        request.addfinalizer(owned.cleanup)
        tmp_path = Path(owned.name)
        unit_dir.mkdir(parents=True, exist_ok=True)

        def cleanup_units():
            native_ctl("stop", *names, check=False)
            native_ctl("disable", *names, check=False)
            for name in names:
                (unit_dir / name).unlink(missing_ok=True)
            dropdir = unit_dir / (manager_name + ".d")
            (dropdir / "90-production-log-cutover.conf").unlink(missing_ok=True)
            if dropdir.exists():
                dropdir.rmdir()
            native_ctl("daemon-reload", check=False)

        request.addfinalizer(cleanup_units)
        with socket.socket() as port:
            port.bind(("127.0.0.1", 0))
            manager_port = port.getsockname()[1]

        def mock_ppu(index):
            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    busy = index == 1 and (tmp_path / "busy-second").exists()
                    data = json.dumps({"ppu": {"execution": {
                        "busy": busy, "active_job_count": int(busy),
                        "owner_kind": None, "owner_id": None}}}).encode()
                    self.send_response(200 if self.path == "/api/status" else 404)
                    self.end_headers()
                    self.wfile.write(data)

                def log_message(self, *args):
                    pass

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            request.addfinalizer(lambda: (server.shutdown(), server.server_close(), thread.join()))
            return f"http://127.0.0.1:{server.server_port}"

        endpoints = [mock_ppu(0), mock_ppu(1)]

    old_sha = "0550f89faab2a363ea75c5a038e3a45e5ec36c46"
    new_sha = "b" * 40
    historical = subprocess.check_output([
        "git", "-C", str(ROOT), "show",
        f"{old_sha}:controller/manager/src/plasma_manager/production_log.py",
    ])
    old_source = tmp_path / "historical.py"
    old_source.write_bytes(historical)
    spec = importlib.util.spec_from_file_location("legacy_cutover_fixture", old_source)
    assert spec and spec.loader
    old_log = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = old_log
    spec.loader.exec_module(old_log)

    state = tmp_path / "statehome/plasma/local-control-station"
    config = tmp_path / "config/plasma/local-control-station"
    units = unit_dir if native else tmp_path / "config/systemd/user"
    releases = tmp_path / "releases"
    current_link = tmp_path / "current"
    archive = state.with_name(state.name + ".production-log-v1")
    for directory in (state, config, units, releases):
        directory.mkdir(parents=True, exist_ok=True)
    log = old_log.ProductionLog(state / "production-log", free_bytes=lambda _: 10**10)
    for index in range(3):
        log.history_record({"batch_id": f"old-{index}", "outcome": "PASS" if index != 1 else "FAIL"})
    log.close()
    original = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in (state / "production-log").iterdir()}
    ppus = (PPURegistryEntry(endpoint=endpoints[0], alias="one"),
            PPURegistryEntry(endpoint=endpoints[1], alias="two"))
    registry = PPURegistryStore(ppus, state / "registry.json")
    (state / "catalog.sqlite3").write_text("catalog fixture unchanged")
    (config / "profile.env").write_text("# fixture")
    (config / "manager.yaml").write_text(f'manager:\n  registry_state_path: "{state}/registry.json"\n')
    for name in (manager_name, console_name):
        text = "# Managed by Plasma local-control-station profile\n"
        if native:
            command = (f"{current_link}/venv/bin/python -I -m plasma_manager.asgi --config {config}/manager.yaml"
                       if name == manager_name else "/usr/bin/sleep infinity")
            text += f"[Service]\nExecStart={command}\nKillMode=control-group\n[Install]\nWantedBy=default.target\n"
        if native:
            with (units / name).open("x") as fixture:
                fixture.write(text)
        else:
            (units / name).write_text(text)
    (state / "install.json").write_text(json.dumps({"git_sha": old_sha, "release_id": old_sha[:12]}))
    current_link.symlink_to(releases / old_sha[:12])
    status_path = tmp_path / "systemctl.json"
    status_path.write_text(json.dumps({"plasma-local-manager.service": "active",
                                       "plasma-control-station.service": "active"}))

    # These two tiny adapters execute real Python log/preflight code with fake
    # managed HTTP responses and systemd observations. They are test fixtures
    # only, never installed as service code.
    prefix = f"#!{sys.executable}\n"
    common = f"""
import sys, os, json
from pathlib import Path
sys.path[:0] = {[str(Path(item or os.getcwd()).resolve()) for item in sys.path]!r}
root = Path({str(tmp_path)!r})
state = root / "statehome/plasma/local-control-station"
archive = state.with_name(state.name + ".production-log-v1")
native = {native!r}

def produce_result(pl, log):
    if not list(log.scan(events=("RUN.RESULT",))):
        log.append([pl.event("RUN.ACCEPTED", "new fixture", entity="run", key="one",
                            new={{"run_id":"one", "state":"accepted", "outcome":None}})], barrier=True)
        log.append([pl.event("RUN.RESULT", "new fixture PASS", entity="run", key="one",
                            set={{"state":"finished", "outcome":"PASS"}}, close=True)], barrier=True)

def native_manager(pl, new):
    import signal
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            content = ({{"ok": True, "ppus": json.loads((state/"registry.json").read_text())["ppus"]}}
                       if self.path == "/api/registry" else {{"ok": True, "manager": "alive"}})
            self.send_response(200 if self.path in ("/api/registry", "/api/health/live") else 404)
            self.end_headers()
            self.wfile.write(json.dumps(content).encode())
        def log_message(self, *args):
            pass

    if new:
        assert not (archive/"pending.json").exists()
        assert (root/"current").resolve().name == "{new_sha[:12]}"
    log = pl.ProductionLog(state/"production-log")
    try:
        if new:
            produce_result(pl, log)
        with (root/"native-starts").open("a") as stream:
            stream.write(("v2" if new else "v1") + "\\n")
        server = HTTPServer(("127.0.0.1", {manager_port}), Handler)
        server.timeout = 0.1
        stopped = False
        def stop(*args):
            nonlocal stopped
            stopped = True
        signal.signal(signal.SIGTERM, stop)
        try:
            (root/("new-result.ready" if new else "old.ready")).touch()
            while not stopped:
                server.handle_request()
        finally:
            server.server_close()
    finally:
        log.close()
"""
    for sha in (old_sha, new_sha):
        release = releases / sha[:12]
        (release / "venv/bin").mkdir(parents=True)
        (release / "web").mkdir()
        (release / "web/server.js").touch()
        (release / "release.json").write_text(json.dumps({"schema_version": 2, "git_sha": sha}))
        exe = release / "venv/bin/python"
        if sha == old_sha:
            exe.write_text(prefix + common + f"""
import importlib.util, signal
import plasma_manager
spec = importlib.util.spec_from_file_location("plasma_manager.production_log", root / "historical.py")
old = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = old
spec.loader.exec_module(old)
plasma_manager.production_log = old
args = [a for a in sys.argv[1:] if a not in ("-I", "-B")]
if native and args[0] == "-m":
    native_manager(old, False)
    sys.exit(0)
spec = importlib.util.spec_from_file_location("preflight", args[0])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
def http(url):
    if url.endswith("/api/registry"):
        return {{"ok": True, "ppus": json.loads((state/"registry.json").read_text())["ppus"]}}
    if url.endswith("/api/health/live"):
        return {{"ok": True, "manager": "alive"}}
    busy = url.startswith("http://two") and os.environ.get("BUSY_AFTER_STOP") == "1" and "--legacy-seal" in args
    return {{"ppu": {{"execution": {{"busy": busy, "active_job_count": int(busy), "owner_kind": None, "owner_id": None}}}}}}
busy = native and os.environ.get("BUSY_AFTER_STOP") == "1" and "--legacy-seal" in args
if not native:
    module.http_json = http
elif busy:
    (root/"busy-second").touch()
sys.argv = args
try:
    rc = module.main()
finally:
    if busy:
        (root/"busy-second").unlink(missing_ok=True)
if rc == 0 and "--legacy-seal" in args and os.environ.get("INTERRUPT") == "1":
    os.kill(os.getppid(), signal.SIGKILL)
sys.exit(rc)
""")
        else:
            exe.write_text(prefix + common + """
args = [a for a in sys.argv[1:] if a not in ("-I", "-B")]
if args[0] == "-c":
    exec(args[1])
elif native and args[0] == "-m":
    from plasma_manager import production_log as pl
    native_manager(pl, True)
else:
    import runpy, signal
    sys.argv = args
    try:
        runpy.run_path(args[0], run_name="__main__")
    except SystemExit as exc:
        if exc.code == 0 and "--legacy-v2-seed" in args and os.environ.get("INTERRUPT_AFTER_SEED") == "1":
            os.kill(os.getppid(), signal.SIGKILL)
        raise
""")
        exe.chmod(0o700)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "node").write_text("#!/bin/sh\nexec /usr/bin/sleep infinity\n" if native else "#!/bin/sh\nexit 0\n")
    (bin_dir / "node").chmod(0o700)
    systemctl = bin_dir / "systemctl"
    systemctl.write_text(prefix + common + f"""
args = sys.argv[2:]
status_path = root / "systemctl.json"
states = json.loads(status_path.read_text())
with (root / "events").open("a") as stream:
    stream.write("SYSTEMCTL " + " ".join(args) + "\\n")
if native:
    import subprocess, signal
    result = subprocess.run([{real_systemctl!r}, *sys.argv[1:]])
    if (result.returncode == 0 and args[0] == "daemon-reload"
            and os.environ.get("INTERRUPT_AFTER_BIND") == "1"
            and (archive/"pending.json").exists() and (root/"current").resolve().name == "{new_sha[:12]}"):
        os.kill(os.getppid(), signal.SIGKILL)
    sys.exit(result.returncode)
if args[0] == "daemon-reload" and os.environ.get("INTERRUPT_AFTER_BIND") == "1":
    if (archive/"pending.json").exists() and (root/"current").resolve().name == "{new_sha[:12]}":
        import signal
        os.kill(os.getppid(), signal.SIGKILL)
elif args[0] == "show":
    name = args[1]
    unit = root / "config/systemd/user" / name
    guard = unit.with_name(unit.name + ".d") / "90-production-log-cutover.conf"
    print("ActiveState=" + states[name])
    print("MainPID=" + ("0" if states[name] == "inactive" else "42"))
    print("FragmentPath=" + str(unit))
    print("DropInPaths=" + (str(guard) if guard.is_file() else ""))
    print("KillMode=control-group")
    command = next((line.split("=", 1)[1] for line in unit.read_text().splitlines()
                    if line.startswith("ExecStart=")), "")
    print("ExecStart={{ argv[]=" + command + " ; }}")
elif args[0] == "is-active":
    sys.exit(0 if states[args[-1]] == "active" else 3)
elif args[0] == "stop":
    states[args[1]] = "inactive"
elif args[0] == "restart":
    if args[1] == "plasma-local-manager.service":
        assert not (archive/"pending.json").exists()
        assert (root/"current").resolve().name == "{new_sha[:12]}"
        from plasma_manager import production_log as pl
        log = pl.ProductionLog(state/"production-log")
        produce_result(pl, log)
        log.close()
        states[args[1]] = "active"
        status_path.write_text(json.dumps(states))
        if os.environ.get("FAIL_AFTER_RESULT") == "1":
            sys.exit(7)
    else:
        states[args[1]] = "active"
status_path.write_text(json.dumps(states))
""")
    systemctl.chmod(0o700)

    harness = r"""
set -Eeuo pipefail
source "$1" help >/dev/null
root="$FIXTURE_ROOT"
state_home="$root/statehome"
state_dir="$state_home/plasma/local-control-station"
catalog_sqlite="$state_dir/catalog.sqlite3"
registry_state="$state_dir/registry.json"
config_dir="$root/config/plasma/local-control-station"
config_file="$config_dir/profile.env"
manager_config="$config_dir/manager.yaml"
unit_dir="$FIXTURE_UNIT_DIR"
manager_unit="$unit_dir/plasma-local-manager.service"
console_unit="$unit_dir/plasma-control-station.service"
mock_ppu_unit="$unit_dir/plasma-mock-ppu.service"
release_root="$root/releases"
current_link="$root/current"
evidence="$state_dir/install.json"
base_python="$FIXTURE_PYTHON"
ppu_alias=one
ppu_endpoint="$FIXTURE_PPU"
manager_host=127.0.0.1
manager_port="$FIXTURE_MANAGER_PORT"
mock_ppu=0
dev_fresh_state="${TEST_FRESH:-0}"
if [[ "$FIXTURE_NATIVE" != 1 ]]; then require_linux_user_runtime() { :; }; fi
require_clean_source() { :; }
resolve_base_python() { :; }
current_sha() { printf '%s\n' "$TARGET_SHA"; }
prepare_release() { prepared_release="$(release_dir_for_sha "$1")"; }
wait_for_http() {
  if [[ "$FIXTURE_NATIVE" == 1 && "$2" == Manager ]]; then
    for attempt in {1..100}; do
      if [[ -f "$root/new-result.ready" ]] && curl -fsS --max-time 1 "$1" >/dev/null; then
        [[ "${FAIL_AFTER_RESULT:-0}" != 1 ]] || return 7
        return 0
      fi
      sleep 0.1
    done
    return 1
  fi
}
verify_profile() { :; }
"${TEST_COMMAND:-deploy_profile}"
"""
    env = {**os.environ, "PATH": str(bin_dir) + ":" + os.environ["PATH"],
           "FIXTURE_ROOT": str(tmp_path), "FIXTURE_PYTHON": sys.executable, "TARGET_SHA": new_sha,
           "FIXTURE_NATIVE": str(int(native)), "FIXTURE_UNIT_DIR": str(units),
           "FIXTURE_PPU": endpoints[0], "FIXTURE_MANAGER_PORT": str(manager_port)}
    if native:
        native_ctl("daemon-reload")
        native_ctl("start", manager_name, console_name)
        wait_until(lambda: (tmp_path / "old.ready").is_file())
        with urllib.request.urlopen(f"http://127.0.0.1:{manager_port}/api/health/live", timeout=2) as response:
            assert json.load(response)["ok"] is True
        import fcntl
        with (state / "production-log/.lock").open("rb") as old_lock:
            with pytest.raises(BlockingIOError):
                fcntl.flock(old_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        native_evidence("old v1 service active, HTTP listener and actual exclusive writer lock verified")
        original = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in (state / "production-log").iterdir()}

    def assert_native_fenced():
        if native:
            native_ctl("start", manager_name, check=False)
            assert native_ctl("show", "-p", "ActiveState", "--value", manager_name).stdout.strip() == "inactive"
            assert native_ctl("show", "-p", "MainPID", "--value", manager_name).stdout.strip() == "0"
            assert native_ctl("show", "-p", "ConditionResult", "--value", manager_name).stdout.strip() == "no"
            with pytest.raises(urllib.error.URLError):
                urllib.request.urlopen(f"http://127.0.0.1:{manager_port}/api/health/live", timeout=1)
            assert (tmp_path / "native-starts").read_text().splitlines() == ["v1"]
            native_evidence("systemd ConditionResult=no, inactive/PID0, no managed HTTP listener or second old start")

    def run(**overrides):
        return subprocess.run(["bash", "-c", harness, "test-cutover", str(BACKEND)],
                              env={**env, **overrides}, capture_output=True, text=True, timeout=60)

    import fcntl
    lock_fd = os.open(state.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        blocked = run()
        assert blocked.returncode != 0 and "another Control Station maintenance" in blocked.stderr
        events = tmp_path / "events"
        assert not events.exists() or events.read_text().splitlines() == ["SYSTEMCTL show-environment"]
    finally:
        os.close(lock_fd)
    failed = run(BUSY_AFTER_STOP="1")
    assert failed.returncode != 0 and "PPU has active/unknown execution owner" in failed.stdout
    assert (archive / "pending.json").is_file()
    assert not (archive / "production-log").exists()
    assert current_link.resolve().name == old_sha[:12]
    assert_native_fenced()

    interrupted = run(INTERRUPT="1")
    assert interrupted.returncode < 0, interrupted.stdout + interrupted.stderr
    assert (archive / "pending.json").is_file() and (archive / "production-log").is_dir()
    assert not (state / "production-log").exists()
    assert current_link.resolve().name == old_sha[:12]
    assert_native_fenced()
    assert not (state / "production-log").exists()
    mismatched = run(TARGET_SHA="c" * 40)
    assert mismatched.returncode != 0 and "exact original target SHA" in mismatched.stderr
    bound_interruption = run(INTERRUPT_AFTER_BIND="1")
    assert bound_interruption.returncode < 0, bound_interruption.stdout + bound_interruption.stderr
    assert (archive / "pending.json").is_file() and not (state / "production-log").exists()
    assert current_link.resolve().name == new_sha[:12]
    seeded_interruption = run(INTERRUPT_AFTER_SEED="1")
    assert seeded_interruption.returncode < 0, seeded_interruption.stdout + seeded_interruption.stderr
    assert (archive / "pending.json").is_file() and (archive / "v2-initial.json").is_file()
    assert (state / "production-log/HEAD.json").is_file()
    assert_native_fenced()
    seed_log = next((state / "production-log").glob("*.log"))
    initial_bytes = seed_log.read_bytes()
    seed_log.write_bytes(initial_bytes + b"unexpected")
    blocked = run()
    assert blocked.returncode != 0 and "initial v2 log differs" in blocked.stdout
    seed_log.write_bytes(initial_bytes)
    failed_after_start = run(FAIL_AFTER_RESULT="1")
    assert failed_after_start.returncode != 0, failed_after_start.stdout + failed_after_start.stderr
    assert "preserve both log epochs" in failed_after_start.stdout
    assert current_link.resolve().name == new_sha[:12]
    assert (archive / "activated.json").is_file() and not (archive / "pending.json").exists()
    assert (state / "catalog.sqlite3").read_text() == "catalog fixture unchanged"
    assert {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (archive / "production-log").iterdir()} == original
    assert len((archive / "history.jsonl").read_text().splitlines()) == 3
    assert registry.record_by_alias("two") is not None
    assert (tmp_path / "events").read_text().count("restart plasma-local-manager.service") == 1
    if native:
        assert native_ctl("is-active", manager_name).stdout.strip() == "active"
        assert (tmp_path / "native-starts").read_text().splitlines() == ["v1", "v2"]
        native_evidence("first v2 start wrote durable RUN.RESULT; simulated verification failure left v2 active, no v1 restart")
        native_ctl("stop", manager_name, console_name)
    fresh = run(TEST_FRESH="1")
    assert fresh.returncode != 0 and "dev-fresh is not allowed" in fresh.stderr
    head = state / "production-log/HEAD.json"
    detached = head.with_suffix(".saved")
    unit_text = (units / manager_name).read_text()
    assert f"ConditionPathExists={head}" in unit_text
    assert f"ConditionPathExists={archive / 'activated.json'}" in unit_text
    head.rename(detached)
    blocked = run(TEST_COMMAND="restart_profile")
    assert blocked.returncode != 0 and "HEAD missing" in blocked.stderr
    assert (tmp_path / "events").read_text().count("restart plasma-local-manager.service") == 1

    def assert_postactivation_start_blocked():
        native_ctl("start", manager_name, check=False)
        assert native_ctl("show", "-p", "ConditionResult", "--value", manager_name).stdout.strip() == "no"
        assert native_ctl("show", "-p", "ActiveState", "--value", manager_name).stdout.strip() == "inactive"
        assert native_ctl("show", "-p", "MainPID", "--value", manager_name).stdout.strip() == "0"
        assert (tmp_path / "native-starts").read_text().splitlines() == ["v1", "v2"]

    if native:
        # Direct systemd start models boot/automatic activation: the CLI is
        # not called at all and the temporary pending drop-in is gone.
        assert not (units / (manager_name + ".d") / "90-production-log-cutover.conf").exists()
        assert_postactivation_start_blocked()
        assert not head.exists()
        head.symlink_to(detached)
        assert_postactivation_start_blocked()
        head.unlink()
    detached.rename(head)
    receipt = archive / "activated.json"
    lost_receipt = archive / "activated.saved"
    receipt.rename(lost_receipt)
    blocked = run(TEST_COMMAND="restart_profile")
    assert blocked.returncode != 0 and "activation receipt missing" in blocked.stderr
    if native:
        assert_postactivation_start_blocked()
    lost_receipt.rename(receipt)
    if native:
        native_evidence("persistent startup fence rejects direct systemd starts with absent/symlink HEAD or lost activation receipt")
        native_ctl("start", manager_name)
        wait_until(lambda: (tmp_path / "native-starts").read_text().splitlines() == ["v1", "v2", "v2"])

        def restarted_health():
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{manager_port}/api/health/live", timeout=1) as response:
                    return json.load(response)["ok"] is True
            except urllib.error.URLError:
                return False

        wait_until(restarted_health)
        native_ctl("stop", manager_name)
        native_evidence("intact v2 automatic-start path restored, no return to old writer")
    log = current.ProductionLog(state / "production-log")
    try:
        assert len(list(log.scan(events=("RUN.RESULT",)))) == 1
    finally:
        log.close()
    if native:
        native_evidence("PASS: 3/3 old records exact, 1/1 v2 RESULT retained, busy Fleet, SIGKILL recovery, tamper and rollback fences")
