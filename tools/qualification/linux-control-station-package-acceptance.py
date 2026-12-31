#!/usr/bin/env python3
"""Install, use, update, go back and uninstall the Linux package. Disposable CI hosts only.

Runs as root and creates its own operator account. systemd denies every address
but localhost to the installer and to all services of that account.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import pwd
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

# HTTP, Mock and Batch checks are the ones of the macOS acceptance.
_spec = importlib.util.spec_from_file_location(
    "plasma_control_station_checks", Path(__file__).with_name("macos-control-station-installer-acceptance.py"))
checks = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(checks)
Failure = checks.InstallerAcceptanceError

OPERATOR = "plasma-operator"
PRODUCT = Path("/opt/plasma/control-station")
ENVIRONMENT = Path("/etc/environment")
MANAGER, CONSOLE, MOCK = "plasma-cs-manager", "plasma-cs-console", "plasma-cs-mock"
OFFLINE = ("-p", "IPAddressDeny=any", "-p", "IPAddressAllow=localhost")
CONNECT = "import socket; socket.create_connection(('1.1.1.1', 443), 5)"


def run(*args: object, check: bool = True, timeout: float = 60) -> subprocess.CompletedProcess[str]:
    try:
        done = subprocess.run([str(arg) for arg in args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, timeout=timeout, cwd="/")
    except subprocess.TimeoutExpired as exc:
        raise Failure(f"no answer after {timeout:.0f} s: {' '.join(map(str, args))}") from exc
    if check and done.returncode:
        raise Failure(f"command failed ({done.returncode}): {' '.join(map(str, args))}\n{done.stdout}")
    return done


def passed(text: str) -> None:
    print(f"Linux package: {text}: PASS", flush=True)


class Host:
    def __init__(self) -> None:
        # The GitHub image gives the session paths of its own account to every account.
        self.environment = ENVIRONMENT.read_bytes()
        lines = self.environment.decode().splitlines(keepends=True)
        foreign = [line for line in lines if re.match(r"(XDG_|DBUS_)", line)]
        ENVIRONMENT.write_text("".join(line for line in lines if line not in foreign))
        print(f"  removed from {ENVIRONMENT} for this test: {[line.strip() for line in foreign]}", flush=True)
        with tempfile.TemporaryDirectory() as empty:  # /etc/skel of the GitHub image has whole toolchains
            run("useradd", "--create-home", "--skel", empty, "--shell", "/bin/bash", OPERATOR)
        account = pwd.getpwnam(OPERATOR)
        self.uid, self.home = account.pw_uid, Path(account.pw_dir)
        self.dropin = Path(f"/etc/systemd/system/user@{self.uid}.service.d")
        self.dropin.mkdir(parents=True)
        (self.dropin / "offline.conf").write_text("[Service]\nIPAddressDeny=any\nIPAddressAllow=localhost\n")
        run("systemctl", "daemon-reload")

    def user(self, *args: object, check: bool = True, timeout: float = 90) -> str:
        return run("runuser", "-u", OPERATOR, "--", "env", f"XDG_RUNTIME_DIR=/run/user/{self.uid}", *args,
                   check=check, timeout=timeout).stdout

    def install(self, package: Path, *, refused: str = "") -> str:
        done = run("systemd-run", "--quiet", "--wait", "--pipe", "--collect", *OFFLINE,
                   package / "install.sh", "--user", OPERATOR, check=False, timeout=600)
        if bool(done.returncode) != bool(refused) or refused not in done.stdout:
            raise Failure(f"installer: expected {refused or 'success'!r}, exit {done.returncode}\n{done.stdout}")
        return done.stdout

    def active(self, unit: str) -> bool:
        return self.user("systemctl", "--user", "is-active", unit, check=False).strip() == "active"

    def ready(self) -> None:
        checks._wait_manager(60)
        checks._wait_console(60)

    def restart(self) -> None:
        self.user("systemctl", "--user", "restart", MANAGER, CONSOLE, timeout=200)

    def data(self) -> dict[str, str]:
        """The settings of the operator and the PPUs in the registry."""
        config = self.home / ".config/plasma/control-station"
        registry = (self.home / ".local/state/plasma/control-station/manager-registry.json").read_text()
        ppus = sorted(set(re.findall(r'"(?:alias|endpoint)": *"[^"]*"', registry)))
        if not any("acceptance-ppu" in ppu for ppu in ppus):
            raise Failure(f"the registry lost the PPU of the operator: {registry[:500]}")
        return {"ppus": "\n".join(ppus), **{name: (config / name).read_text() for name in ("manager.yaml", "console.env")}}

    def cleanup(self) -> None:
        ENVIRONMENT.write_bytes(self.environment)
        run("loginctl", "disable-linger", OPERATOR, check=False)
        run("systemctl", "stop", f"user@{self.uid}.service", check=False)
        shutil.rmtree(self.dropin, ignore_errors=True)
        run("systemctl", "daemon-reload", check=False)
        run("userdel", "--remove", OPERATOR, check=False)


def unpack(package: Path, target: Path) -> Path:
    fields = Path(f"{package}.sha256").read_text(encoding="utf-8").split()
    if fields != [hashlib.sha256(package.read_bytes()).hexdigest(), package.name]:
        raise Failure(f"package SHA-256 does not match: {package}")
    target.mkdir()
    with tarfile.open(package) as archive:
        archive.extractall(target)
    return next(target.iterdir())


def variant(package: Path, target: Path, name: str, change, *, sums: bool) -> Path:
    """A changed copy of a package under its own release identity; sums decides if its hashes are right."""
    copy = target / name
    shutil.copytree(package, copy, symlinks=True)
    change(copy / "release")
    script = copy / "install.sh"
    script.write_text(re.sub(r'(?m)^release_id="[^"]+"$', f'release_id="{name}"', script.read_text()), encoding="utf-8")
    if sums:
        lines = [line.split("  ", 1)[1] for line in (copy / "release/SHA256SUMS").read_text().splitlines()]
        (copy / "release/SHA256SUMS").write_text("".join(
            f"{hashlib.sha256((copy / 'release' / path).read_bytes()).hexdigest()}  {path}\n" for path in lines))
    return copy


def current() -> Path:
    return (PRODUCT / "current").resolve(strict=True)


def computer() -> dict[str, str]:
    """The Python and Node.js of this computer, and its packages."""
    found = {"packages": run("dpkg-query", "-W").stdout}
    for name in ("python3", "node"):
        path = shutil.which(name)
        if path:
            path = os.path.realpath(path)
            found[path] = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    return found


def assert_own_runtimes(pids: dict[str, int]) -> None:
    release = current()
    for role, pid in pids.items():
        program = os.path.realpath(f"/proc/{pid}/exe")
        mapped = {line.split(None, 5)[5].strip() for line in Path(f"/proc/{pid}/maps").read_text().splitlines()
                  if len(line.split(None, 5)) == 6}
        foreign = sorted(path for path in mapped if path.startswith("/") and re.search(r"python|node", path) and not path.startswith(f"{release}/"))
        if not program.startswith(f"{release}/") or foreign:
            raise Failure(f"{role} uses a runtime of this computer: {program} {foreign[:3]}")
        print(f"  {role} runs {program[len(str(release)) + 1:]}", flush=True)


def mock_processes(host: Host) -> dict[str, int]:
    group = host.user("systemctl", "--user", "show", MOCK, "-p", "ControlGroup", "--value").strip()
    members = Path(f"/sys/fs/cgroup{group}/cgroup.procs")
    if not group or not members.is_file():
        return {}
    return {Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode().split(" -m ")[-1][:60]: int(pid)
            for pid in members.read_text().split()}


def mock(host: Host, action: str, state: str) -> None:
    deadline = time.monotonic() + 30
    while True:  # a Stop right after a Batch is refused until the Reservation is released
        status, payload = checks._mock_fleet(action, through_console=True)
        if status != 409 or payload["error"]["code"] != "mock_fleet_busy" or time.monotonic() > deadline:
            break
        time.sleep(0.5)
    if status != 202:
        raise Failure(f"Mock {action} was refused: {status} {payload}")
    deadline = time.monotonic() + 120
    while True:
        shown = checks._mock_fleet()[1]["mock_fleet"]
        if shown["state"] == state and bool(mock_processes(host)) == (state == "running"):
            return
        if time.monotonic() > deadline:
            raise Failure(f"Mock did not become {state}: {shown}")
        time.sleep(0.5)


def assert_installed(host: Host, package: Path) -> None:
    release = current()
    manifest = json.loads((release / "linux-installer.json").read_text())
    wanted = json.loads((package / "release/linux-installer.json").read_text())
    if manifest != wanted or release.name != wanted["release_id"]:
        raise Failure(f"active release is {release.name}, expected {wanted['release_id']}")
    for path in (PRODUCT.parent, PRODUCT, *PRODUCT.rglob("*")):
        info = path.lstat()
        if info.st_uid != 0 or (not path.is_symlink() and info.st_mode & 0o022):
            raise Failure(f"path can be changed by others: {path} uid={info.st_uid} mode={info.st_mode:o}")
    if not (host.active(MANAGER) and host.active(CONSOLE)):
        raise Failure("the services are not active")
    host.ready()


def assert_settings_are_ignored(host: Host) -> None:
    hostile = {"NODE_OPTIONS": "--require=/plasma-missing.cjs", "NODE_PATH": "/plasma-missing",
               "PYTHONHOME": "/plasma-missing", "PYTHONPATH": "/plasma-missing"}
    control = host.home / f".config/systemd/user/{CONSOLE}.service.d/control.conf"
    host.user("systemctl", "--user", "set-environment", *(f"{key}={value}" for key, value in hostile.items()))
    try:
        host.restart()
        host.ready()
        mock(host, "start", "running")
        mock(host, "stop", "stopped")
        # Control: without the line of the product the same settings stop the Console.
        control.parent.mkdir(parents=True)
        control.write_text("[Service]\nUnsetEnvironment=\n")
        host.user("systemctl", "--user", "daemon-reload")
        host.user("systemctl", "--user", "restart", CONSOLE, check=False)
        try:
            checks._wait_console(8)
        except Failure:
            pass
        else:
            raise Failure("the settings do not reach the service: this check proves nothing")
    finally:
        shutil.rmtree(control.parent, ignore_errors=True)
        host.user("systemctl", "--user", "unset-environment", *hostile)
        host.user("systemctl", "--user", "daemon-reload")
        host.user("systemctl", "--user", "reset-failed", check=False)
    host.restart()
    host.ready()


def accept(host: Host, candidate_package: Path, earlier_package: Path, work: Path) -> None:
    candidate, earlier = unpack(candidate_package, work / "candidate"), unpack(earlier_package, work / "earlier")
    before = computer()

    run("python3", "-I", "-c", CONNECT)
    if not run("systemd-run", "--quiet", "--wait", "--pipe", "--collect", *OFFLINE,
               "/usr/bin/python3", "-I", "-c", CONNECT, check=False).returncode:
        raise Failure("the installer could reach the network: nothing here would be proved")
    passed("this computer has a network, the installer has none")

    source_unit = host.home / ".config/systemd/user/plasma-local-manager.service"
    source_unit.parent.mkdir(parents=True)
    source_unit.write_text("[Service]\nExecStart=/bin/true\n")
    host.install(candidate, refused="already runs a Control Station from source")
    shutil.rmtree(host.home / ".config")

    def damage(release: Path) -> None:
        with (release / "runtime/console/server.js").open("a") as stream:
            stream.write("\n")
    host.install(variant(candidate, work, "damaged", damage, sums=False), refused="the package is damaged")
    with socket.socket() as taken:
        taken.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        taken.bind(("127.0.0.1", 18000))
        taken.listen()
        host.install(candidate, refused="port 18000 is used by another program")
    if PRODUCT.exists() or list(Path("/etc/systemd/user").glob("plasma-cs-*")):
        raise Failure("a refused installation left files")
    if run("loginctl", "show-user", OPERATOR, "-p", "Linger", "--value", check=False).stdout.strip() == "yes":
        raise Failure("a refused installation left lingering on")
    passed("refuses a source installation, a damaged package and a used port, and leaves nothing")

    host.install(earlier)
    assert_installed(host, earlier)
    if not host.user("/usr/bin/python3", "-I", "-c", "print('ran')").strip() == "ran":
        raise Failure("operator commands do not run")
    if not run("runuser", "-u", OPERATOR, "--", "env", f"XDG_RUNTIME_DIR=/run/user/{host.uid}", "systemd-run", "--user",
               "--quiet", "--wait", "--pipe", "--collect", "/usr/bin/python3", "-I", "-c", CONNECT, check=False).returncode:
        raise Failure("the services could reach the network: nothing here would be proved")
    pids = {unit: int(host.user("systemctl", "--user", "show", unit, "-p", "MainPID", "--value")) for unit in (MANAGER, CONSOLE)}
    if host.active(MOCK) or mock_processes(host):
        raise Failure("the Mock runs after installation")
    mock(host, "start", "running")
    assert_own_runtimes({**pids, **mock_processes(host)})
    passed("installs without a network and runs only its own Python and Node.js")
    deadline = time.monotonic() + 60
    while checks._mock_fleet()[1]["mock_fleet"].get("ready_ppus") != 8:
        if time.monotonic() > deadline:
            raise Failure(f"the Mock PPUs are not ready: {checks._mock_fleet()}")
        time.sleep(0.5)
    checks._mock_batch()
    mock(host, "stop", "stopped")

    assert_settings_are_ignored(host)
    passed("ignores the Python and Node.js settings of the operator")
    status, answer = checks._request_json(f"http://127.0.0.1:{checks.MANAGER_PORT}/api/registry", method="POST", timeout=10,
                                          payload={"alias": "acceptance-ppu", "endpoint": "http://127.0.0.1:9"})
    if status != 201:
        raise Failure(f"the operator cannot register a PPU: {status} {answer}")
    # As at a boot: the session is gone, with its directory, before it starts again.
    run("systemctl", "stop", f"user@{host.uid}.service", timeout=120)
    deadline = time.monotonic() + 30
    while Path(f"/run/user/{host.uid}").exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    run("systemctl", "start", f"user@{host.uid}.service", timeout=120)
    host.ready()
    if host.active(MOCK):
        raise Failure("the Mock starts by itself")
    passed("starts without a login, the Mock does not")

    config = host.home / ".config/plasma/control-station/manager.yaml"
    config.write_text(config.read_text().replace("poll_interval_s: 2.0", "poll_interval_s: 3.0"))
    data, was = host.data(), current()

    def break_console(release: Path) -> None:
        (release / "runtime/console/server.js").write_text("process.exit(1);\n")
    mock(host, "start", "running")
    print(host.install(variant(candidate, work, "broken", break_console, sums=True), refused="the previous release runs again"))
    assert_installed(host, earlier)
    if current() != was or host.data() != data or (PRODUCT / "releases/broken").exists() or mock_processes(host):
        raise Failure("the failed update changed something")
    passed("a release that does not start brings the previous one back")

    host.install(candidate)
    assert_installed(host, candidate)
    if host.data() != data or not was.is_dir():
        raise Failure("the update changed operator data")
    status, payload = checks._request_json(
        f"http://127.0.0.1:{checks.MANAGER_PORT}/api/devices/search?q=STM32F103C8T6&limit=1", timeout=30)
    if status != 200 or not payload.get("results"):
        raise Failure(f"the Product Catalog does not answer: {status}")
    host.install(candidate)
    host.install(earlier)
    assert_installed(host, earlier)
    host.install(candidate)
    assert_installed(host, candidate)
    passed("update, repeat, and return to the earlier release keep operator data")

    print(run(current() / "bin/uninstall.sh", timeout=120).stdout)
    leftovers = [path for path in (PRODUCT, *Path("/etc/systemd/user").glob("plasma-cs-*"),
                                   *(host.home / ".config/systemd/user").rglob("plasma-cs-*")) if path.exists() or path.is_symlink()]
    if leftovers or host.data() != data:
        raise Failure(f"uninstall left {leftovers} or changed operator data")
    if run("loginctl", "show-user", OPERATOR, "-p", "Linger", "--value", check=False).stdout.strip() == "yes":
        raise Failure("uninstall left lingering on")
    if computer() != before:
        raise Failure("the Python, Node.js or packages of this computer changed")
    passed("uninstall keeps operator data; Python, Node.js and packages of this computer are unchanged")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", required=True, type=Path)
    parser.add_argument("--earlier", required=True, type=Path)
    args = parser.parse_args()
    if os.geteuid() != 0 or os.environ.get("SUDO_USER") != "runner" or PRODUCT.parent.exists():
        parser.error("only for a clean, disposable GitHub Actions host, with sudo")
    host = Host()
    try:
        with tempfile.TemporaryDirectory(prefix="plasma-linux-acceptance-") as work:
            os.chmod(work, 0o755)
            accept(host, args.package.resolve(), args.earlier.resolve(), Path(work))
    except Failure as exc:
        print(f"linux-control-station-package-acceptance: {exc}", file=sys.stderr)
        for journal in (f"_UID={host.uid}", f"--unit=user@{host.uid}.service", f"--unit=user-runtime-dir@{host.uid}.service"):
            print(run("journalctl", journal, "-n", "60", "--no-pager", check=False).stdout, file=sys.stderr)
        return 2
    finally:
        host.cleanup()
    print("Linux Control Station package: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
