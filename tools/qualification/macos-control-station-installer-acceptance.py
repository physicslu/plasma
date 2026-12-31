#!/usr/bin/env python3
"""Install and exercise the unsigned macOS Control Station installer pilot."""

from __future__ import annotations

import argparse
import base64
import contextlib
import getpass
import hashlib
import json
import os
import plistlib
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Iterator, Sequence
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

PRODUCT_ROOT = Path("/Library/Application Support/Plasma")
PACKAGE_ID = "com.plasma.control-station"
MANAGER_PORT = 18180
CONSOLE_PORT = 18000
_DIRECT_HTTP = build_opener(ProxyHandler({}))


class InstallerAcceptanceError(RuntimeError):
    pass


# Longer than a failed health wait plus the rollback, so the installer always reports itself.
INSTALL_TIMEOUT_S = 600


def _run(args: Sequence[str], *, check: bool = True, timeout: float = 60) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(list(args), check=check, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        output = getattr(exc, "stdout", None) or ""
        raise InstallerAcceptanceError(f"command failed: {' '.join(args)}: {exc}\n{output}") from exc


def _request_json(url: str, *, method: str = "GET", payload: dict[str, object] | None = None, timeout: float = 2) -> tuple[int, dict[str, object]]:
    body = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = Request(url, data=body, headers=headers, method=method)
    try:
        with _DIRECT_HTTP.open(request, timeout=timeout) as response:
            status = int(response.status)
            raw = response.read()
    except HTTPError as exc:
        status = int(exc.code)
        raw = exc.read()
    except (URLError, TimeoutError) as exc:
        raise InstallerAcceptanceError(f"request failed: {url}: {exc}") from exc
    try:
        decoded = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InstallerAcceptanceError(f"non-JSON response from {url}: status={status}") from exc
    if not isinstance(decoded, dict):
        raise InstallerAcceptanceError(f"JSON root is not an object: {url}")
    return status, decoded


def _wait_manager(deadline_s: float = 20) -> None:
    deadline = time.monotonic() + deadline_s
    last = "no response"
    while time.monotonic() < deadline:
        try:
            status, payload = _request_json(f"http://127.0.0.1:{MANAGER_PORT}/api/health/live", timeout=1)
            last = f"status={status} payload={payload}"
            if status == 200 and payload.get("ok") is True and payload.get("service") == "plasma-manager":
                return
        except InstallerAcceptanceError as exc:
            last = str(exc)
        time.sleep(0.2)
    raise InstallerAcceptanceError(f"Manager health did not become ready: {last}")


def _wait_console(deadline_s: float = 20) -> None:
    deadline = time.monotonic() + deadline_s
    url = f"http://127.0.0.1:{CONSOLE_PORT}/"
    last = "no response"
    while time.monotonic() < deadline:
        request = Request(url, headers={"Accept": "text/html"})
        try:
            with _DIRECT_HTTP.open(request, timeout=1) as response:
                status = int(response.status)
                last = f"status={status}"
                if status == 200:
                    return
        except (HTTPError, URLError, TimeoutError) as exc:
            last = str(exc)
        time.sleep(0.2)
    raise InstallerAcceptanceError(f"Console did not become ready: {last}")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _browser_fetch(node_path: Path, deadline_s: float = 20) -> None:
    script = r'''const url = process.argv[1];
const deadline = Date.now() + Number(process.argv[2]);
const payload = { endpoint: "ps", timeout_ms: 100, payload: "macos-installer-smoke" };
let last = "no response";
while (Date.now() < deadline) {
  try {
    const response = await fetch(url, {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(5000),
    });
    const text = await response.text();
    last = `status=${response.status} body=${text}`;
    let decoded = null;
    try { decoded = JSON.parse(text); } catch {}
    if (response.status === 504 && decoded?.error?.code === "ppu_transport_error") {
      console.log(last);
      process.exit(0);
    }
  } catch (error) {
    last = error?.message ?? String(error);
  }
  await new Promise((resolve) => setTimeout(resolve, 200));
}
console.error(last);
process.exit(2);'''
    result = _run([str(node_path), "--input-type=module", "-e", script, f"http://127.0.0.1:{CONSOLE_PORT}/api/manager/diagnostics/loopback", str(int(deadline_s * 1000))], check=False, timeout=deadline_s + 10)
    if result.returncode != 0:
        raise InstallerAcceptanceError(f"browser-style BFF relay failed: {result.stdout.strip()}")


def _write_smoke_config(home: Path) -> None:
    fake_ppu_port = _free_port()
    config_root = home / "Library" / "Application Support" / "Plasma" / "config"
    state_root = home / "Library" / "Application Support" / "Plasma" / "state"
    config_root.mkdir(parents=True, exist_ok=True)
    (config_root / "manager.yaml").write_text("\n".join(["manager:", "  host: 127.0.0.1", f"  port: {MANAGER_PORT}", "  request_timeout_s: 0.2", "  poll_interval_s: 60", f"  observation_db_path: {state_root / 'manager-observations.sqlite3'}", "ppus:", "  - alias: installer-smoke-ppu", f"    endpoint: http://127.0.0.1:{fake_ppu_port}", ""]), encoding="utf-8")
    (config_root / "selected-ppu-alias").write_text("installer-smoke-ppu\n", encoding="utf-8")


def _assert_launchagent(user_id: int, label: str) -> None:
    result = _run(["/bin/launchctl", "print", f"gui/{user_id}/{label}"], check=False)
    if result.returncode != 0:
        raise InstallerAcceptanceError(f"LaunchAgent is not loaded: {label}\n{result.stdout}")


def _assert_system_owned_immutable(path: Path, *, follow_symlinks: bool = True) -> None:
    info = path.stat() if follow_symlinks else path.lstat()
    if info.st_uid != 0:
        raise InstallerAcceptanceError(f"immutable system path is not root-owned: {path} uid={info.st_uid}")
    if stat.S_IMODE(info.st_mode) & 0o022:
        raise InstallerAcceptanceError(
            f"immutable system path is group/world writable: {path} mode={oct(stat.S_IMODE(info.st_mode))}"
        )


def _assert_user_owned(path: Path, user_id: int) -> None:
    info = path.stat()
    if info.st_uid != user_id:
        raise InstallerAcceptanceError(f"mutable user path has wrong owner: {path} uid={info.st_uid} expected={user_id}")


MOCK_ROLES = ("plasma_server.mock_ppu serve", "plasma_server.runtime_server",
              "ppu-bootstrap-service.py", "plasma_web.gateway_phase3")
MOCK_CYCLES = 20


def _mock_processes() -> dict[str, int]:
    """Command role to pid of every Mock process on this Mac."""
    found = {}
    for line in _run(["/bin/ps", "-axo", "pid=,command="]).stdout.splitlines():
        pid, _, command = line.strip().partition(" ")
        for role in MOCK_ROLES:
            if role in command:
                found[role] = int(pid)
    return found


def _mock_fleet(action: str = "", *, through_console: bool = False) -> tuple[int, dict[str, object]]:
    url = (f"http://127.0.0.1:{CONSOLE_PORT}/api/manager/mock-fleet" if through_console
           else f"http://127.0.0.1:{MANAGER_PORT}/api/mock-fleet") + (f"/{action}" if action else "")
    return _request_json(url, method="POST" if action else "GET", payload={} if action else None, timeout=60)


def _wait_mock(state: str, deadline_s: float = 90) -> None:
    deadline, shown = time.monotonic() + deadline_s, None
    while time.monotonic() < deadline:
        shown = _mock_fleet()[1].get("mock_fleet")
        if isinstance(shown, dict) and shown.get("state") == state:
            if (state == "running") == bool(_mock_processes()):
                return
        time.sleep(0.25)
    raise InstallerAcceptanceError(f"Mock did not become {state}: {shown} processes={_mock_processes()}")


def _mock_action(action: str, state: str, **kwargs: bool) -> None:
    # Right after a Batch the PPU still releases its Reservation, and a Stop is
    # correctly refused as busy until then. No other refusal is waited for.
    deadline = time.monotonic() + 30
    while True:
        status, payload = _mock_fleet(action, **kwargs)
        code = payload.get("error", {}).get("code") if status == 409 else None
        if action != "stop" or code != "mock_fleet_busy" or time.monotonic() > deadline:
            break
        time.sleep(0.5)
    if status != 202:
        raise InstallerAcceptanceError(f"Mock {action} was refused: {status} {payload}")
    _wait_mock(state)


def _mock_batch() -> None:
    """8 Sites x MOCK_CYCLES of Erase/Program/Verify; a Stop meanwhile is refused."""
    api = f"http://127.0.0.1:{MANAGER_PORT}/api/programming"
    issued = _request_json(f"{api}/starts", method="POST", payload={"kind": "batch"}, timeout=30)[1]
    status, accepted = _request_json(f"{api}/batches", method="POST", timeout=120, payload={
        "start_id": issued["start"]["start_id"], "icpn": "STM32F103C8T6",
        "targets": [{"ppu_alias": "mock-ppu-01", "site_ids": list(range(1, 9))}],
        "operations": ["erase", "program", "verify"], "repeat": MOCK_CYCLES,
        "replace_ic_before_next_cycle": False, "image_filename": "macos-acceptance.bin",
        "image_base64": base64.b64encode(bytes(range(256)) * 16).decode("ascii")})
    if status != 202:
        raise InstallerAcceptanceError(f"Mock Batch was not accepted: {status} {accepted}")
    refused, reason = _mock_fleet("stop")
    if refused != 409 or reason.get("error", {}).get("code") != "mock_fleet_busy":
        raise InstallerAcceptanceError(f"a Stop during a Batch was not refused: {refused} {reason}")
    url, deadline = f"{api}/batches/{accepted['batch']['batch_id']}", time.monotonic() + 300
    while time.monotonic() < deadline:
        batch = _request_json(url, timeout=10)[1].get("batch") or {}
        if batch.get("state") == "finished":
            break
        time.sleep(0.5)
    records = _request_json(f"{url}/cycles?limit={MOCK_CYCLES}", timeout=30)[1]
    if batch.get("outcome") != "PASS" or any(u.get("outcome") != "PASS" for u in batch["units"]):
        raise InstallerAcceptanceError(f"Mock Batch did not pass: {json.dumps(batch)[:3000]}")
    print(f"macOS built-in Mock Batch 8 Sites x {MOCK_CYCLES} Cycles, Stop refused meanwhile: PASS "
          f"{json.dumps({k: v for k, v in records.items() if not isinstance(v, (list, dict))})}", flush=True)


def _mock_acceptance(pkg: Path, host: dict[str, str]) -> None:
    """The installed built-in Mock: off by default, then only as asked."""
    _wait_mock("stopped", 10)
    print("macOS built-in Mock is loaded and not running after installation: PASS", flush=True)
    manager = _service_pid("com.plasma.manager")
    _mock_action("start", "running", through_console=True)
    fleet = _mock_fleet()[1]["mock_fleet"]
    if (fleet["ready_ppus"], fleet["expected_ppus"]) != (1, 1) or set(_mock_processes()) != set(MOCK_ROLES):
        raise InstallerAcceptanceError(f"Mock started incompletely: {fleet} {_mock_processes()}")
    _assert_own_runtimes((PRODUCT_ROOT / "current").resolve(),
                         {role: str(pid) for role, pid in _mock_processes().items()}, host)
    _mock_batch()
    _mock_action("stop", "stopped", through_console=True)
    for _ in range(9):
        _mock_action("start", "running")
        _mock_action("stop", "stopped")
    print("macOS built-in Mock 10 start/stop cycles, no process left: PASS", flush=True)
    _mock_action("start", "running")
    os.kill(_mock_processes()[MOCK_ROLES[0]], signal.SIGKILL)
    _wait_mock("failed", 15)
    _mock_action("stop", "stopped")
    _mock_action("start", "running")
    if _service_pid("com.plasma.manager") != manager:
        raise InstallerAcceptanceError("the Manager restarted during the Mock acceptance")
    print("macOS built-in Mock killed launcher: no process left, failed, startable again: PASS", flush=True)
    # The same package again, while the Mock runs: an update never leaves it behind.
    _run(["sudo", "installer", "-pkg", str(pkg), "-target", "/"], timeout=INSTALL_TIMEOUT_S)
    _wait_manager()
    _wait_console()
    _wait_mock("stopped", 10)
    print("macOS reinstall ends a running Mock: PASS", flush=True)


def _service_pid(label: str) -> str:
    shown = _run(["/bin/launchctl", "print", f"gui/{os.getuid()}/{label}"]).stdout
    return next(line for line in shown.splitlines() if line.startswith("\tpid = ")).rpartition(" ")[2]


def _assert_bundled_runtimes(release: Path) -> None:
    """The installed programs are the ones the installer manifest names; no path of the Mac is recorded."""
    manifest = json.loads((release / "macos-installer.json").read_text(encoding="utf-8"))
    if "external_prerequisites" in manifest or manifest.get("runtime_ownership") != "bundled":
        raise InstallerAcceptanceError("the package does not bring its own runtimes")
    for name in ("python", "node"):
        runtime = manifest["bundled_runtimes"][name]
        shown = _run([str(release / runtime["executable"]), "--version"]).stdout.strip()
        if shown.removeprefix("Python ").removeprefix("v") != runtime["version"]:
            raise InstallerAcceptanceError(f"bundled {name} is not {runtime['version']}: {shown}")
        if (PRODUCT_ROOT / "install" / f"{name}-path").exists():
            raise InstallerAcceptanceError(f"a {name} of the Mac is still recorded")


def _host_runtimes() -> dict[str, str]:
    """The Python and Node.js that this Mac already had, with the Python packages."""
    found = {}
    for name in ("python3", "node"):
        path = shutil.which(name)
        if path is None:
            raise InstallerAcceptanceError(f"this check needs a {name} of the Mac itself")
        path = os.path.realpath(path)
        with open(path, "rb") as stream:
            found[path] = hashlib.file_digest(stream, "sha256").hexdigest()
        found[path + " version"] = _run([path, "--version"]).stdout.strip()
        if name == "python3":
            found[path + " packages"] = _run([path, "-I", "-m", "pip", "list", "--format=freeze"]).stdout
    return found


def _assert_own_runtimes(release: Path, pids: dict[str, str], host: dict[str, str]) -> None:
    """Each process runs a program of the release and maps no file of the Mac's own runtimes."""
    foreign = {str(Path(path).parent.parent) + "/" for path in host if os.path.isfile(path)} - {"/usr/"}
    for role, pid in pids.items():
        shown = _run(["/usr/sbin/lsof", "-a", "-p", pid, "-d", "txt", "-Fn"]).stdout
        mapped = [line[1:] for line in shown.splitlines() if line.startswith("n")]
        if not mapped or not mapped[0].startswith(f"{release}/"):
            raise InstallerAcceptanceError(f"{role} does not run a program of the release: {mapped[:3]}")
        used = [path for path in mapped if path.startswith(tuple(foreign))]
        if used:
            raise InstallerAcceptanceError(f"{role} uses a runtime of the Mac: {used[:3]}")
        print(f"{role} runs {mapped[0].removeprefix(str(release) + '/')}", flush=True)


def _assert_customer_environment_is_ignored(release: Path) -> None:
    """Start the services with settings that would break a Node.js or Python that reads them."""
    hostile = {"NODE_OPTIONS": "--require=/plasma-missing/customer.cjs", "NODE_PATH": "/plasma-missing",
               "PYTHONHOME": "/plasma-missing", "PYTHONPATH": "/plasma-missing"}
    agents = Path.home() / "Library" / "LaunchAgents"
    originals = {agents / f"com.plasma.{name}.plist": b"" for name in ("manager", "console", "mock")}
    originals = {path: path.read_bytes() for path in originals}
    control = str(release / "bin" / "service-control.sh")
    launcher = release / "bin" / "run-console.sh"
    product = launcher.read_text(encoding="utf-8")
    without = re.sub(r"(?m)^unset NODE_OPTIONS.*\n", "", product)
    if without == product:
        raise InstallerAcceptanceError("the Console launcher does not clear the Node.js settings")

    def write_launcher(text: str) -> None:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            _run(["sudo", "/bin/cp", stream.name, str(launcher)])  # cp keeps owner and mode

    try:
        for path, content in originals.items():
            agent = plistlib.loads(content)
            agent["EnvironmentVariables"] = {**agent.get("EnvironmentVariables", {}), **hostile}
            path.write_bytes(plistlib.dumps(agent))
        _run([control, "restart"], timeout=60)
        _wait_manager()
        _wait_console()
        _mock_action("start", "running")
        _mock_action("stop", "stopped")
        # Control: without that line of the product the same settings stop the Console.
        write_launcher(without)
        _run([control, "restart"], timeout=60)
        _wait_manager()
        try:
            _wait_console(10)
        except InstallerAcceptanceError:
            pass
        else:
            raise InstallerAcceptanceError("the settings of the Mac do not reach the service: this check proves nothing")
    finally:
        write_launcher(product)
        for path, content in originals.items():
            path.write_bytes(content)
        _run([control, "restart"], timeout=60)
    _wait_manager()
    _wait_console()
    print("macOS installer ignores the Python and Node.js settings of the Mac: PASS", flush=True)


def run_acceptance(pkg: Path) -> None:
    if sys.platform != "darwin":
        raise InstallerAcceptanceError("macOS installer acceptance requires Darwin")
    pkg = pkg.resolve()
    if not pkg.is_file():
        raise InstallerAcceptanceError(f"package does not exist: {pkg}")

    user = getpass.getuser()
    if user == "root":
        raise InstallerAcceptanceError("acceptance must run from a non-root login user with passwordless sudo")
    home = Path.home().resolve()
    user_id = os.getuid()
    mutable_root = home / "Library" / "Application Support" / "Plasma"
    log_root = home / "Library" / "Logs" / "Plasma"
    launch_root = home / "Library" / "LaunchAgents"

    uninstall = PRODUCT_ROOT / "current" / "bin" / "uninstall-pilot.sh"
    if uninstall.is_file():
        _run(["sudo", str(uninstall), "--user", user], check=False)

    host = _host_runtimes()
    install = _run(["sudo", "installer", "-pkg", str(pkg), "-target", "/"], check=False, timeout=INSTALL_TIMEOUT_S)
    if install.returncode != 0:
        raise InstallerAcceptanceError(f"installer failed:\n{install.stdout}")

    current = PRODUCT_ROOT / "current"
    if not current.is_symlink():
        raise InstallerAcceptanceError("installer did not create the current release symlink")
    immutable_paths = (
        current / "runtime" / "console" / "server.js",
        current / "runtime" / "manager" / "run-manager.py",
        current / "manager-venv" / ".plasma-wheel-lock",
        current / "manager-venv" / "pyvenv.cfg",
        current / "host-runtime" / "python" / "bin" / "python3.12",
        current / "host-runtime" / "python" / "lib" / "python3.12" / "os.py",
        current / "host-runtime" / "node" / "bin" / "node",
        current / "host-runtime" / "node" / "LICENSE",
        current / "THIRD_PARTY_LICENSES" / "Python-components.txt",
    )
    user_paths = (
        launch_root / "com.plasma.manager.plist",
        launch_root / "com.plasma.console.plist",
        launch_root / "com.plasma.mock.plist",
        mutable_root / "config" / "manager.yaml",
        mutable_root / "config" / "selected-ppu-alias",
    )
    for required in (*immutable_paths, *user_paths):
        if not required.exists():
            raise InstallerAcceptanceError(f"installed path is missing: {required}")

    _assert_system_owned_immutable(PRODUCT_ROOT)
    _assert_system_owned_immutable(current, follow_symlinks=False)
    for path in immutable_paths:
        _assert_system_owned_immutable(path)
    for path in user_paths:
        _assert_user_owned(path, user_id)
    print("macOS installer ownership boundary: PASS", flush=True)

    release = current.resolve(strict=True)
    node_path = release / "host-runtime" / "node" / "bin" / "node"
    _assert_bundled_runtimes(release)

    venv_python = current / "manager-venv" / "bin" / "python"
    _run([str(venv_python), "-I", "-c",
          "import os, sys, fastapi, uvicorn, pydantic_core; "
          "assert os.path.realpath(sys.base_prefix) == sys.argv[1], sys.base_prefix",
          str(release / "host-runtime" / "python")])
    if (current / "runtime" / "manager" / "manager.pyz").exists():
        raise InstallerAcceptanceError("legacy Manager zipapp shipped in new installer")

    _assert_launchagent(user_id, "com.plasma.manager")
    _assert_launchagent(user_id, "com.plasma.console")
    _wait_manager()
    _wait_console()
    print("macOS installer initial launch: PASS", flush=True)
    _assert_own_runtimes(release, {name: _service_pid(f"com.plasma.{name}") for name in ("manager", "console")}, host)
    _mock_acceptance(pkg, host)
    _assert_customer_environment_is_ignored(release)

    _write_smoke_config(home)
    service_control = current / "bin" / "service-control.sh"
    _run([str(service_control), "restart"], timeout=60)
    _wait_manager()
    _wait_console()
    _browser_fetch(node_path)
    print("macOS installer Browser -> Console/BFF -> Manager: PASS", flush=True)

    _run([str(service_control), "restart"], timeout=60)
    _wait_manager()
    _wait_console()
    _browser_fetch(node_path)
    print("macOS installer launchd restart persistence: PASS", flush=True)

    _mock_fleet("start")
    deadline = time.monotonic() + 30
    while set(_mock_processes()) != set(MOCK_ROLES):
        if time.monotonic() > deadline:
            raise InstallerAcceptanceError(f"Mock did not start before the service stop: {_mock_processes()}")
        time.sleep(0.25)
    _run([str(service_control), "stop"], timeout=60)
    time.sleep(0.5)
    if _mock_processes():
        raise InstallerAcceptanceError(f"stop left Mock processes: {_mock_processes()}")
    for label in ("com.plasma.manager", "com.plasma.console", "com.plasma.mock"):
        result = _run(["/bin/launchctl", "print", f"gui/{user_id}/{label}"], check=False)
        if result.returncode == 0:
            raise InstallerAcceptanceError(f"stop did not unload {label}")
    _run([str(service_control), "start"], timeout=60)
    _wait_manager()
    _wait_console()
    print("macOS installer service stop/start: PASS", flush=True)

    uninstall = current / "bin" / "uninstall-pilot.sh"
    result = _run(["sudo", str(uninstall), "--user", user], check=False, timeout=60)
    if result.returncode != 0:
        raise InstallerAcceptanceError(f"uninstall failed:\n{result.stdout}")
    if PRODUCT_ROOT.joinpath("current").exists() or PRODUCT_ROOT.joinpath("current").is_symlink():
        raise InstallerAcceptanceError("uninstall left the current runtime activation link")
    if list(launch_root.glob("com.plasma.*.plist")) or _mock_processes():
        raise InstallerAcceptanceError("uninstall left LaunchAgent definitions or Mock processes")
    receipt = _run(["/usr/sbin/pkgutil", "--pkg-info", PACKAGE_ID], check=False)
    if receipt.returncode == 0:
        raise InstallerAcceptanceError("uninstall left the package receipt registered")
    if not mutable_root.exists() or not log_root.exists():
        raise InstallerAcceptanceError("pilot uninstall should preserve mutable user config/state/logs")
    print("macOS installer basic uninstall: PASS", flush=True)
    if _host_runtimes() != host:
        raise InstallerAcceptanceError("the Python or Node.js of the Mac changed")
    print("macOS installer leaves the Python and Node.js of the Mac unchanged: PASS", flush=True)

    shutil.rmtree(mutable_root, ignore_errors=True)
    shutil.rmtree(log_root, ignore_errors=True)



LEGACY_BASELINE_SHA = "d3679f42c0bc4b5e79e5050035691e52e3da3fd5"


def _verify_installer_digest(path: Path) -> None:
    sidecar = path.with_suffix(path.suffix + ".sha256")
    if not path.is_file() or not sidecar.is_file():
        raise InstallerAcceptanceError(f"installer or SHA-256 sidecar missing: {path}")
    fields = sidecar.read_text(encoding="utf-8").strip().split(maxsplit=1)
    with path.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if fields != [actual, path.name]:
        raise InstallerAcceptanceError(f"installer SHA-256 identity mismatch: {path}")
    print(f"Verified installer {path.name}: sha256={actual}", flush=True)


def _assert_release_source(release: Path, manifest_name: str, expected_sha: str) -> None:
    manifest = json.loads((release / manifest_name).read_text(encoding="utf-8"))
    if manifest.get("source_release", {}).get("git_sha") != expected_sha:
        raise InstallerAcceptanceError(f"installed release source SHA mismatch: {release}")
    print(f"Installed release source: {expected_sha}", flush=True)


def _assert_upgrade_registry() -> None:
    status, payload = _request_json(f"http://127.0.0.1:{MANAGER_PORT}/api/registry")
    ppus = payload.get("ppus", [])
    if (status != 200 or payload.get("mutable") is not True
            or not isinstance(ppus, list)
            or not any(isinstance(ppu, dict) and ppu.get("alias") == "installer-smoke-ppu"
                       for ppu in ppus)):
        raise InstallerAcceptanceError(f"upgrade registry contract failed: {status} {payload}")


def _snapshot_mutable_state(root: Path) -> dict[str, bytes]:
    paths = ("config/manager.yaml", "config/selected-ppu-alias", "state/manager-registry.json")
    result = {}
    for relative in paths:
        path = root / relative
        if not path.is_file():
            raise InstallerAcceptanceError(f"durable upgrade state missing: {path}")
        result[relative] = path.read_bytes()
    return result


def _verify_upgrade_state(root: Path, expected: dict[str, bytes]) -> None:
    if _snapshot_mutable_state(root) != expected:
        raise InstallerAcceptanceError("upgrade modified preserved configuration or registry")
    _assert_upgrade_registry()


def run_upgrade_acceptance(pkg: Path, previous: Path, candidate_sha: str, failure_pkg: Path | None = None) -> None:
    """Real legacy PKG -> wheel PKG transition on a clean, disposable CI host."""
    if sys.platform != "darwin" or getpass.getuser() == "root":
        raise InstallerAcceptanceError("upgrade acceptance requires a non-root macOS login user")
    pkg, previous = pkg.resolve(), previous.resolve()
    if pkg == previous or candidate_sha == LEGACY_BASELINE_SHA:
        raise InstallerAcceptanceError("upgrade requires distinct source releases")
    for artifact in (pkg, previous):
        _verify_installer_digest(artifact)
    user, home = getpass.getuser(), Path.home().resolve()
    mutable = home / "Library" / "Application Support" / "Plasma"
    current = PRODUCT_ROOT / "current"
    if current.exists() or current.is_symlink() or mutable.exists():
        raise InstallerAcceptanceError("upgrade acceptance requires the clean disposable host after native smoke")
    _write_registry_config(home)
    _run(["sudo", "installer", "-pkg", str(previous), "-target", "/"], timeout=INSTALL_TIMEOUT_S)
    old = current.resolve(strict=True)
    _assert_release_source(old, "macos-installer.json", LEGACY_BASELINE_SHA)
    if not (old / "runtime/manager/manager.pyz").is_file():
        raise InstallerAcceptanceError("legacy baseline does not use the historical Manager zipapp")
    _wait_manager()
    _wait_console()
    _assert_upgrade_registry()
    preserved = _snapshot_mutable_state(mutable)
    if failure_pkg is not None:
        failure_pkg = failure_pkg.resolve()
        if failure_pkg in (pkg, previous) or failure_pkg.parent.name != "controller-rollback-fixture":
            raise InstallerAcceptanceError("rollback fixture must be distinct and non-publishable")
        _verify_installer_digest(failure_pkg)
        result = _run(["sudo", "installer", "-verboseR", "-pkg", str(failure_pkg), "-target", "/"],
                      check=False, timeout=240)
        if result.returncode == 0:
            raise InstallerAcceptanceError("rollback fault package unexpectedly installed")
        logs = _run(["sudo", "/usr/bin/tail", "-n", "500", "/var/log/install.log"], check=False)
        evidence = result.stdout + "\n" + logs.stdout
        if ("PLASMA_ROLLBACK_TEST_AFTER_PREPARE" not in evidence
                or "previous activation restored" not in evidence):
            raise InstallerAcceptanceError(f"rollback fault/restore evidence missing:\n{evidence}")
        if current.resolve(strict=True) != old:
            raise InstallerAcceptanceError("activation rollback did not restore legacy release")
        _assert_release_source(old, "macos-installer.json", LEGACY_BASELINE_SHA)
        _assert_launchagent(os.getuid(), "com.plasma.manager")
        _assert_launchagent(os.getuid(), "com.plasma.console")
        _wait_manager()
        _wait_console()
        _verify_upgrade_state(mutable, preserved)
        _browser_fetch(Path((PRODUCT_ROOT / "install/node-path").read_text(encoding="utf-8").strip()))
        print("macOS injected activation failure -> automatic legacy rollback: PASS", flush=True)
    _run(["sudo", "installer", "-pkg", str(pkg), "-target", "/"], timeout=INSTALL_TIMEOUT_S)
    new = current.resolve(strict=True)
    _assert_release_source(new, "macos-installer.json", candidate_sha)
    if new == old or not old.is_dir():
        raise InstallerAcceptanceError("upgrade did not switch releases while retaining the old release")
    if (new / "runtime/manager/manager.pyz").exists() or not (new / "manager-venv/.plasma-wheel-lock").is_file():
        raise InstallerAcceptanceError("upgrade did not activate the offline wheel environment")
    _wait_manager()
    _wait_console()
    _verify_upgrade_state(mutable, preserved)
    _assert_bundled_runtimes(new)
    _browser_fetch(new / "host-runtime/node/bin/node")
    status, payload = _request_json(
        f"http://127.0.0.1:{MANAGER_PORT}/api/devices/search?q=STM32F103C8T6&limit=1",
        timeout=30,
    )
    if status != 200 or not payload.get("results"):
        raise InstallerAcceptanceError("upgraded Product Catalog Selector unavailable")
    print("macOS legacy PKG -> wheel PKG upgrade, registry/config preservation and BFF: PASS", flush=True)
    _run(["sudo", str(new / "bin/uninstall-pilot.sh"), "--user", user], timeout=90)
    if current.exists() or current.is_symlink() or _snapshot_mutable_state(mutable) != preserved:
        raise InstallerAcceptanceError("post-upgrade uninstall did not preserve mutable state")
    print("macOS post-upgrade uninstall state preservation: PASS", flush=True)


CONNECT = "import socket; socket.create_connection(('1.1.1.1', 443), 5).close()"


def _reaches_the_network(*prefix: str) -> bool:
    return _run([*prefix, sys.executable, "-I", "-c", CONNECT], check=False).returncode == 0


@contextlib.contextmanager
def _no_network(what: str) -> Iterator[None]:
    """The firewall of macOS refuses everything that leaves this Mac, for every account; loopback stays.

    One short window for each action: a CI host that is away for long is lost, with its log.
    """
    if not (_reaches_the_network() and _reaches_the_network("sudo")):
        raise InstallerAcceptanceError("this Mac has no network: blocking it would prove nothing")
    print(f"network off: {what}", flush=True)
    time.sleep(5)  # the CI host sends this line first
    began = time.monotonic()
    with tempfile.TemporaryDirectory() as folder:
        rules, window = Path(folder) / "rules", Path(folder) / "window"
        # Only the renewal of the address of this Mac may pass.
        rules.write_text("set skip on lo0\npass out quick proto udp from any port 68 to any port 67\nblock return out quick all\n")
        window.touch()
        # If the action hangs, the network comes back, and the check below fails.
        subprocess.Popen(["sudo", "/bin/sh", "-c", f"sleep 300; [ ! -e '{window}' ] || /sbin/pfctl -d"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            _run(["sudo", "/sbin/pfctl", "-E", "-f", str(rules)])
            _run(["sudo", "/sbin/pfctl", "-F", "states"])
            if _reaches_the_network() or _reaches_the_network("sudo"):
                raise InstallerAcceptanceError("the firewall does not block the network")
            yield
            if _reaches_the_network() or _reaches_the_network("sudo"):
                raise InstallerAcceptanceError(f"the network came back during the test: {what}")
        finally:
            window.unlink()
            _run(["sudo", "/sbin/pfctl", "-f", "/etc/pf.conf"], check=False)
            _run(["sudo", "/sbin/pfctl", "-d"], check=False)
    print(f"isolated macOS {what}, {time.monotonic() - began:.0f} s without a network: PASS", flush=True)
    deadline = time.monotonic() + 60
    while not _reaches_the_network() and time.monotonic() < deadline:
        time.sleep(1)
    time.sleep(20)  # the CI host connects again


def _usable_host_runtimes() -> list[str]:
    """Every Python and Node.js that the operator or an installer would find, and that runs."""
    folders = dict.fromkeys([*os.environ["PATH"].split(":"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"])
    found = [path for folder in folders if Path(folder).is_dir() for path in sorted(Path(folder).iterdir())
             if re.fullmatch(r"(python|pypy)[0-9.]*|node|nodejs", path.name)]
    return [str(path) for path in found
            if path.exists() and _run([str(path), "--version"], check=False).returncode == 0]


@contextlib.contextmanager
def _no_host_runtimes() -> Iterator[None]:
    """Take the Python and Node.js of this disposable Mac away; this test runs on a copy of its own."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise InstallerAcceptanceError("only a disposable CI host may lose its runtimes")
    if not _usable_host_runtimes():
        raise InstallerAcceptanceError("this Mac has no runtimes: taking them away would prove nothing")
    developer = _run(["/usr/bin/xcode-select", "-p"]).stdout.strip()
    # /usr/bin/python3 starts the Python of these tools, or else the one of an Xcode.
    tools = Path("/Library/Developer/CommandLineTools")
    home, cache = Path.home(), Path(os.environ["RUNNER_TOOL_CACHE"])
    places = [*(cache / name for name in ("Python", "PyPy", "node")), home / ".nvm", home / ".pyenv", tools,
              *sorted(Path("/Applications").glob("Xcode*.app")), Path("/opt/homebrew"), Path("/Library/Frameworks/Python.framework"),
              *(path for name in ("python*", "node*") for path in Path("/usr/local/bin").glob(name))]
    hidden = []
    try:
        _run(["sudo", "/usr/bin/xcode-select", "-s", str(tools)])
        for path in places:
            if path.exists() or path.is_symlink():
                _run(["sudo", "/bin/mv", str(path), f"{path}.plasma-hidden"])
                hidden.append(path)
        if left := _usable_host_runtimes():
            raise InstallerAcceptanceError(f"runtimes of this Mac still run: {left}")
        print(f"this Mac has no usable Python or Node.js, {len(hidden)} places hidden: PASS", flush=True)
        yield
        if left := _usable_host_runtimes():
            raise InstallerAcceptanceError(f"a Python or Node.js was installed on this Mac: {left}")
    finally:
        for path in reversed(hidden):
            _run(["sudo", "/bin/mv", f"{path}.plasma-hidden", str(path)])
        _run(["sudo", "/usr/bin/xcode-select", "-s", developer])


def run_isolated_acceptance(pkg: Path, earlier: Path, failure: Path, candidate_sha: str) -> None:
    """The real PKG without a network and without a Python or Node.js of the Mac."""
    for artifact in (pkg, earlier, failure):
        _verify_installer_digest(artifact)
    home = Path.home().resolve()
    mutable, current = home / "Library/Application Support/Plasma", PRODUCT_ROOT / "current"
    if current.exists() or current.is_symlink() or mutable.exists():
        raise InstallerAcceptanceError("the isolated acceptance needs a host without the product")
    _write_registry_config(home)
    config = mutable / "config/manager.yaml"  # the Mock Batch needs the times of the product
    config.write_text(config.read_text().replace("request_timeout_s: 0.2", "request_timeout_s: 2.0").replace("poll_interval_s: 60", "poll_interval_s: 2.0"))

    def install(package: Path, check: bool = True) -> str:
        done = _run(["sudo", "installer", "-verboseR", "-pkg", str(package), "-target", "/"], check=False, timeout=INSTALL_TIMEOUT_S)
        if check != (done.returncode == 0):
            raise InstallerAcceptanceError(f"unexpected installer result {done.returncode}: {package.name}\n{done.stdout}")
        return done.stdout

    def works(release: Path) -> None:
        _wait_manager()
        _wait_console()
        _browser_fetch(release / "host-runtime/node/bin/node")
        _assert_own_runtimes(release, {name: _service_pid(f"com.plasma.{name}") for name in ("manager", "console")}, {})

    with _no_host_runtimes():
        with _no_network("installation and start"):
            install(earlier)
            old = current.resolve(strict=True)
            works(old)
        with _no_network("Mock Batch"):
            _mock_action("start", "running")
            _mock_batch()
            _mock_action("stop", "stopped")
        preserved = _snapshot_mutable_state(mutable)

        with _no_network("failed upgrade with automatic rollback"):
            install(failure, check=False)
            if current.resolve(strict=True) != old:
                raise InstallerAcceptanceError("the failed upgrade did not bring the earlier release back")
            works(old)
            _verify_upgrade_state(mutable, preserved)
            log = _run(["sudo", "/usr/bin/tail", "-n", "500", "/var/log/install.log"], check=False).stdout
            if "PLASMA_ROLLBACK_TEST_AFTER_PREPARE" not in log or "previous activation restored" not in log:
                raise InstallerAcceptanceError("the rollback left no record")

        with _no_network("upgrade and restart"):
            install(pkg)
            new = current.resolve(strict=True)
            _assert_release_source(new, "macos-installer.json", candidate_sha)
            if new == old:
                raise InstallerAcceptanceError("the upgrade did not switch the release")
            works(new)
            _verify_upgrade_state(mutable, preserved)
            _run([str(new / "bin/service-control.sh"), "restart"], timeout=60)
            works(new)

        with _no_network("uninstall"):
            _run(["sudo", str(new / "bin/uninstall-pilot.sh"), "--user", getpass.getuser()], timeout=90)
            if current.exists() or current.is_symlink() or _mock_processes() or _snapshot_mutable_state(mutable) != preserved:
                raise InstallerAcceptanceError("the uninstall left the product or changed operator data")
    shutil.rmtree(mutable, ignore_errors=True)
    shutil.rmtree(home / "Library/Logs/Plasma", ignore_errors=True)


def _write_registry_config(home: Path) -> None:
    _write_smoke_config(home)
    mutable = home / "Library" / "Application Support" / "Plasma"
    config = mutable / "config" / "manager.yaml"
    text = config.read_text(encoding="utf-8")
    config.write_text(text.replace("ppus:\n", f"  registry_state_path: {mutable / 'state/manager-registry.json'}\nppus:\n"),
                      encoding="utf-8")


def _print_installer_log() -> None:
    """What every postinstall of this host recorded, passed or failed."""
    result = _run(["sudo", "/usr/bin/grep", "-aE",
                   r"\./postinstall: Plasma Control Station|PackageKit: (Executing script|Install Failed).*plasma",
                   "/var/log/install.log"], check=False)
    print("--- installer log ---\n" + "\n".join(result.stdout.splitlines()[-200:]), file=sys.stderr, flush=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Accept the Plasma macOS Control Station installer pilot")
    parser.add_argument("--pkg", required=True, type=Path)
    parser.add_argument("--previous-pkg", type=Path)
    parser.add_argument("--candidate-sha")
    parser.add_argument("--failure-pkg", type=Path)
    parser.add_argument("--isolated", action="store_true",
                        help="without a network and without a Python or Node.js of the Mac")
    args = parser.parse_args(argv)
    if bool(args.previous_pkg) != bool(args.candidate_sha):
        parser.error("--previous-pkg and --candidate-sha must be supplied together")
    if args.failure_pkg and not args.previous_pkg:
        parser.error("--failure-pkg requires a previous release")
    if args.isolated and not args.failure_pkg:
        parser.error("--isolated requires all three packages")
    try:
        if args.isolated:
            run_isolated_acceptance(args.pkg.resolve(), args.previous_pkg.resolve(), args.failure_pkg.resolve(), args.candidate_sha)
        elif args.previous_pkg:
            run_upgrade_acceptance(args.pkg, args.previous_pkg, args.candidate_sha, args.failure_pkg)
        else:
            run_acceptance(args.pkg)
    except InstallerAcceptanceError as exc:
        print(f"macos-control-station-installer-acceptance: {exc}", file=sys.stderr)
        _print_installer_log()
        for name in ("manager.log", "console.log", "mock.log"):
            path = Path.home() / "Library" / "Logs" / "Plasma" / name
            if path.is_file():
                print(f"--- {name} ---", file=sys.stderr)
                print(path.read_text(encoding="utf-8", errors="replace"), file=sys.stderr)
        return 2
    _print_installer_log()
    print("macOS Control Station Installer Pilot: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
