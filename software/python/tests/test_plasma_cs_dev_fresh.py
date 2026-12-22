"""Host-only mock of developer fresh-State CLI cutover (never touches real systemd)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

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


def invoke(tmp_path: Path, mode: str, *, paired: bool = False, fresh: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", HARNESS, "test-fresh", str(BACKEND), str(tmp_path)],
        capture_output=True, text=True, timeout=30,
        env={"MODE": mode, "PAIRING": "1" if paired else "0", "FRESH": "1" if fresh else "0",
             "PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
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
    assert "SYSTEMCTL --user restart plasma-local-manager.service" in events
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
# Deployment-build and native systemd are fixture-controlled; no host services
# or physical PPU endpoints are touched.
def test_production_log_cutover_coordinator(tmp_path):
    import hashlib
    import importlib.util
    import os
    import sys

    from plasma_manager import production_log as current
    from plasma_manager.config import PPURegistryEntry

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
    units = tmp_path / "config/systemd/user"
    releases = tmp_path / "releases"
    current_link = tmp_path / "current"
    archive = state.with_name(state.name + ".production-log-v1")
    for directory in (state, config, units, releases):
        directory.mkdir(parents=True)
    log = old_log.ProductionLog(state / "production-log", free_bytes=lambda _: 10**10)
    for index in range(3):
        log.history_record({"batch_id": f"old-{index}", "outcome": "PASS" if index != 1 else "FAIL"})
    log.close()
    original = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in (state / "production-log").iterdir()}
    ppus = (PPURegistryEntry(endpoint="http://one", alias="one"),
            PPURegistryEntry(endpoint="http://two", alias="two"))
    registry = PPURegistryStore(ppus, state / "registry.json")
    (state / "catalog.sqlite3").write_text("catalog fixture unchanged")
    (config / "profile.env").write_text("# fixture")
    (config / "manager.yaml").write_text(f'manager:\n  registry_state_path: "{state}/registry.json"\n')
    for name in ("plasma-local-manager.service", "plasma-control-station.service"):
        (units / name).write_text("# Managed by Plasma local-control-station profile\n")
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
sys.path[:0] = {sys.path!r}
root = Path(os.environ["FIXTURE_ROOT"])
state = root / "statehome/plasma/local-control-station"
archive = state.with_name(state.name + ".production-log-v1")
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
module.http_json = http
sys.argv = args
rc = module.main()
if rc == 0 and "--legacy-seal" in args and os.environ.get("INTERRUPT") == "1":
    os.kill(os.getppid(), signal.SIGKILL)
sys.exit(rc)
""")
        else:
            exe.write_text(prefix + common + """
args = [a for a in sys.argv[1:] if a not in ("-I", "-B")]
if args[0] == "-c":
    exec(args[1])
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
    (bin_dir / "node").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "node").chmod(0o700)
    systemctl = bin_dir / "systemctl"
    systemctl.write_text(prefix + common + f"""
args = sys.argv[2:]
status_path = root / "systemctl.json"
states = json.loads(status_path.read_text())
with (root / "events").open("a") as stream:
    stream.write("SYSTEMCTL " + " ".join(args) + "\\n")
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
        if not list(log.scan(events=("RUN.RESULT",))):
            log.append([pl.event("RUN.ACCEPTED", "new fixture", entity="run", key="one",
                                new={{"run_id":"one", "state":"accepted", "outcome":None}})], barrier=True)
            log.append([pl.event("RUN.RESULT", "new fixture PASS", entity="run", key="one",
                                set={{"state":"finished", "outcome":"PASS"}}, close=True)], barrier=True)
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
unit_dir="$root/config/systemd/user"
manager_unit="$unit_dir/plasma-local-manager.service"
console_unit="$unit_dir/plasma-control-station.service"
mock_ppu_unit="$unit_dir/plasma-mock-ppu.service"
release_root="$root/releases"
current_link="$root/current"
evidence="$state_dir/install.json"
base_python="$FIXTURE_PYTHON"
ppu_alias=one
ppu_endpoint=http://one
manager_host=127.0.0.1
manager_port=18280
mock_ppu=0
dev_fresh_state="${TEST_FRESH:-0}"
require_linux_user_runtime() { :; }
require_clean_source() { :; }
resolve_base_python() { :; }
current_sha() { printf '%s\n' "$TARGET_SHA"; }
prepare_release() { prepared_release="$(release_dir_for_sha "$1")"; }
wait_for_http() { :; }
verify_profile() { :; }
"${TEST_COMMAND:-deploy_profile}"
"""
    env = {**os.environ, "PATH": str(bin_dir) + ":" + os.environ["PATH"],
           "FIXTURE_ROOT": str(tmp_path), "FIXTURE_PYTHON": sys.executable, "TARGET_SHA": new_sha}
    def run(**overrides):
        return subprocess.run(["bash", "-c", harness, "test-cutover", str(BACKEND)],
                              env={**env, **overrides}, capture_output=True, text=True, timeout=60)

    import fcntl
    lock_fd = os.open(state.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        blocked = run()
        assert blocked.returncode != 0 and "another Control Station maintenance" in blocked.stderr
        assert not (tmp_path / "events").exists()
    finally:
        os.close(lock_fd)
    failed = run(BUSY_AFTER_STOP="1")
    assert failed.returncode != 0 and "PPU has active/unknown execution owner" in failed.stdout
    assert (archive / "pending.json").is_file()
    assert not (archive / "production-log").exists()
    assert current_link.resolve().name == old_sha[:12]

    interrupted = run(INTERRUPT="1")
    assert interrupted.returncode < 0, interrupted.stdout + interrupted.stderr
    assert (archive / "pending.json").is_file() and (archive / "production-log").is_dir()
    assert not (state / "production-log").exists()
    assert current_link.resolve().name == old_sha[:12]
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
    fresh = run(TEST_FRESH="1")
    assert fresh.returncode != 0 and "dev-fresh is not allowed" in fresh.stderr
    head = state / "production-log/HEAD.json"
    detached = head.with_suffix(".saved")
    head.rename(detached)
    blocked = run(TEST_COMMAND="restart_profile")
    assert blocked.returncode != 0 and "HEAD missing" in blocked.stderr
    assert (tmp_path / "events").read_text().count("restart plasma-local-manager.service") == 1
    detached.rename(head)
    log = current.ProductionLog(state / "production-log")
    try:
        assert len(list(log.scan(events=("RUN.RESULT",)))) == 1
    finally:
        log.close()
