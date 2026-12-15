#!/usr/bin/env python3
"""Install and exercise the unsigned Windows Control Station MSI pilot."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

MANAGER_SERVICE = "PlasmaManager"
CONSOLE_SERVICE = "PlasmaControlStationConsole"
MANAGER_PORT = 18180
CONSOLE_PORT = 18000
_DIRECT_HTTP = build_opener(ProxyHandler({}))
_ASSET_REF_RE = re.compile(
    r'''(?:href|src)=["']([^"']+\.(?:css|js)(?:\?[^"']*)?)["']''',
    re.IGNORECASE,
)


class InstallerAcceptanceError(RuntimeError):
    pass


def _run(args: Sequence[str], *, check: bool = True, timeout: float = 120) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(args), check=check, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise InstallerAcceptanceError(f"command failed: {' '.join(args)}: {exc}") from exc


def _powershell(script: str, *, check: bool = True, timeout: float = 60) -> subprocess.CompletedProcess[str]:
    return _run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        check=check, timeout=timeout,
    )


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


def _wait_manager(deadline_s: float = 30) -> None:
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
        time.sleep(0.25)
    raise InstallerAcceptanceError(f"Manager health did not become ready: {last}")


def _wait_console(deadline_s: float = 30) -> None:
    deadline = time.monotonic() + deadline_s
    url = f"http://127.0.0.1:{CONSOLE_PORT}/"
    last = "no response"
    while time.monotonic() < deadline:
        try:
            with _DIRECT_HTTP.open(Request(url, headers={"Accept": "text/html"}), timeout=1) as response:
                last = f"status={response.status}"
                if int(response.status) == 200:
                    return
        except (HTTPError, URLError, TimeoutError) as exc:
            last = str(exc)
        time.sleep(0.25)
    raise InstallerAcceptanceError(f"Console did not become ready: {last}")


def _console_asset_paths(html: str) -> tuple[str, ...]:
    return tuple(sorted({match.group(1) for match in _ASSET_REF_RE.finditer(html)}))


def _assert_console_static_assets(route: str = "/",
                                  marker: str = 'data-route-marker="Choose a Demo"') -> None:
    root_url = f"http://127.0.0.1:{CONSOLE_PORT}{route}"
    try:
        with _DIRECT_HTTP.open(Request(root_url, headers={"Accept": "text/html"}), timeout=2) as response:
            status = int(response.status)
            raw = response.read()
            charset = response.headers.get_content_charset() or "utf-8"
    except (HTTPError, URLError, TimeoutError) as exc:
        raise InstallerAcceptanceError(f"Console HTML request failed while checking static assets: {exc}") from exc
    if status != 200:
        raise InstallerAcceptanceError(f"Console HTML returned status {status} while checking static assets")
    try:
        html = raw.decode(charset)
    except (LookupError, UnicodeDecodeError) as exc:
        raise InstallerAcceptanceError(f"Console HTML could not be decoded as {charset}: {exc}") from exc

    if marker not in html:
        raise InstallerAcceptanceError(f"Console route {route} did not render its packaged marker")
    if "SITE MATRIX" in html or "PPU CONTROL" in html:
        raise InstallerAcceptanceError("Console root still exposes the retired Single PPU Programming UI")

    assets = _console_asset_paths(html)
    stylesheets = [path for path in assets if path.split("?", 1)[0].lower().endswith(".css")]
    scripts = [path for path in assets if path.split("?", 1)[0].lower().endswith(".js")]
    if not stylesheets:
        raise InstallerAcceptanceError("Console HTML does not reference any packaged CSS assets")
    if not scripts:
        raise InstallerAcceptanceError("Console HTML does not reference any packaged JavaScript assets")

    for asset in assets:
        if asset.startswith(("http://", "https://", "//")):
            raise InstallerAcceptanceError(f"Console product HTML references a non-local static asset: {asset}")
        asset_url = urljoin(root_url, asset)
        try:
            with _DIRECT_HTTP.open(Request(asset_url, headers={"Accept": "*/*"}), timeout=2) as response:
                asset_status = int(response.status)
                payload = response.read()
        except HTTPError as exc:
            raise InstallerAcceptanceError(
                f"Console static asset returned HTTP {exc.code}: {asset}"
            ) from exc
        except (URLError, TimeoutError) as exc:
            raise InstallerAcceptanceError(f"Console static asset request failed: {asset}: {exc}") from exc
        if asset_status != 200 or not payload:
            raise InstallerAcceptanceError(
                f"Console static asset is not servable: {asset}: status={asset_status} bytes={len(payload)}"
            )


def _assert_packaged_mock(venv_python: Path) -> None:
    # Scope: the installed Console route and portable Mock provider. The
    # standalone Mock PPU / PS supervisor still runs separately on POSIX.
    _assert_console_static_assets("/fleet/mock", 'data-mock-only="true"')
    probe = r'''import asyncio, tempfile
from plasma_core.mock_image_store import SharedImageStore
from plasma_interfaces import MockInterface

async def run(root):
    mock = MockInterface(flash_size=4096, progress_steps=1, image_store=SharedImageStore(root))
    image = bytes(range(256))
    await mock.erase()
    await mock.program(image)
    await mock.verify(image)
    assert await mock.read(0, len(image)) == image
    await mock.erase()
    assert await mock.read(0, len(image)) == bytes([255]) * len(image)

with tempfile.TemporaryDirectory(prefix="plasma-msi-mock-") as root:
    asyncio.run(run(root))
'''
    _run([str(venv_python), "-I", "-B", "-c", probe], timeout=20)
    print("Windows installer /fleet/mock assets and installed Mock provider E/P/V/Read: PASS", flush=True)


def _assert_clean_install_managed_routing() -> None:
    status, payload = _request_json(f"http://127.0.0.1:{CONSOLE_PORT}/api/manager/ppu")
    if status != 503:
        raise InstallerAcceptanceError(
            f"clean-install Manager routing discovery returned HTTP {status}; expected 503 without a selected PPU"
        )
    if payload.get("managed") is not True or payload.get("configured") is not False:
        raise InstallerAcceptanceError(
            f"clean-install Console is not fail-closed in managed mode: {payload}"
        )
    error = payload.get("error")
    if not isinstance(error, dict) or error.get("code") != "manager_bff_misconfigured":
        raise InstallerAcceptanceError(
            f"clean-install managed routing returned an unexpected error contract: {payload}"
        )


def _managed_mock_identity(deadline_s: float = 180) -> tuple[tuple[str, str, str, int, int], ...]:
    """Require all eight authenticated devices and all eight Sites per device."""
    origin = f"http://127.0.0.1:{CONSOLE_PORT}/api/manager"
    expected = {f"mock-ppu-{i:02d}": f"127.0.80.{i}" if i != 1 else "127.0.0.1"
                for i in range(1, 9)}
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        try:
            _, fleet = _request_json(f"http://127.0.0.1:{CONSOLE_PORT}/api/fleet")
            ppus = fleet.get("ppus")
            if not isinstance(ppus, list) or len(ppus) != 8:
                time.sleep(0.5)
                continue
            by_alias = {ppu.get("alias"): ppu for ppu in ppus}
            if set(by_alias) != set(expected):
                raise InstallerAcceptanceError("clean MSI did not register the expected eight Mock aliases")
            if not all(
                ppu.get("ppu_class") == "mock"
                and ppu.get("execution_state") == "ready"
                and ppu.get("transport_state") == "reachable"
                and ppu.get("identity_conflict") is False
                and (ppu.get("observation") or {}).get("state") == "current"
                and (ppu.get("current_capacity") or {}).get("site_count") == 8
                and (ppu.get("current_capacity") or {}).get("enabled_site_count") == 8
                and (ppu.get("topology") or {}).get("source") == "current"
                and [site.get("site_id") for site in (ppu.get("topology") or {}).get("sites") or []]
                    == list(range(1, 9))
                for ppu in ppus
            ):
                time.sleep(0.5)
                continue
            _, registry = _request_json(f"{origin}/registry")
            entries = {entry.get("alias"): entry for entry in registry.get("registry", registry).get("ppus") or []}
            identities = []
            for alias, host in expected.items():
                endpoint = urlsplit(entries.get(alias, {}).get("endpoint") or "")
                if (endpoint.scheme != "http" or endpoint.hostname != host or endpoint.port != 18080
                        or endpoint.username is not None or endpoint.password is not None):
                    raise InstallerAcceptanceError("installed Mock registry endpoint is not its assigned native PPU")
                status, response = _request_json(f"{origin}/registry/{quote(alias, safe='')}/bootstrap", timeout=10)
                pairing = response.get("pairing") or {}
                device, controller = pairing.get("device_id"), pairing.get("controller_id")
                generation = pairing.get("controller_generation")
                if not (status == 200 and pairing.get("paired") is True
                        and pairing.get("device_authenticated") is True and pairing.get("ppu_class") == "mock"
                        and isinstance(device, str) and device and isinstance(controller, str) and controller
                        and type(generation) is int and generation > 0):
                    break
                identities.append((alias, device, controller, generation, endpoint.port))
            if len(identities) == 8 and len({item[1] for item in identities}) == 8:
                return tuple(identities)
        except InstallerAcceptanceError:
            # Only read-only observation is repeated during initial enrollment.
            pass
        time.sleep(0.5)
    raise InstallerAcceptanceError("clean MSI did not report 8 authenticated ready Mock PPUs x 8 Sites")


def _runtime_memory_sample(release: Path) -> dict:
    prefix = (str(release) + chr(92)).replace("'", "''")
    result = _powershell(
        f"$prefix='{prefix}'; "
        "$p=@(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object "
        "{ $_.ExecutablePath -and $_.ExecutablePath.StartsWith($prefix, 'OrdinalIgnoreCase') }); "
        "@{processes=$p.Count; working_set_bytes=($p | Measure-Object WorkingSetSize -Sum).Sum; "
        "private_bytes=($p | Measure-Object PrivatePageCount -Sum).Sum} | ConvertTo-Json -Compress"
    )
    sample = json.loads(result.stdout)
    if sample.get("processes", 0) <= 0 or any(
            type(sample.get(key)) not in (int, float) or sample[key] <= 0
            for key in ("working_set_bytes", "private_bytes")):
        raise InstallerAcceptanceError("installed runtime memory measurement unavailable")
    return sample


def _assert_managed_mock_batch(node: Path, e2e: Path, release: Path) -> int:
    identities = _managed_mock_identity()
    cli = e2e / "node_modules" / "@playwright" / "test" / "cli.js"
    if not cli.is_file():
        raise InstallerAcceptanceError(f"pinned Browser acceptance dependency not prepared: {cli}")
    samples = [_runtime_memory_sample(release)]
    stopped = threading.Event()
    sample_errors = []

    def observe_memory():
        while not stopped.wait(2):
            try:
                samples.append(_runtime_memory_sample(release))
            except (InstallerAcceptanceError, ValueError) as exc:
                sample_errors.append(type(exc).__name__)
                return

    sampler = threading.Thread(target=observe_memory, daemon=True)
    sampler.start()
    try:
        result = subprocess.run(
            [str(node), str(cli), "test", "--config=playwright.mock-cd.config.ts",
             "installed-mock-batch.spec.ts", "--reporter=line"],
            cwd=e2e, env={**os.environ, "CI": "1", "MOCK_CD_WEB_URL": f"http://127.0.0.1:{CONSOLE_PORT}",
                          "PLASMA_INSTALLED_MOCK_FLEET": "8x8"},
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
            errors="replace", check=False, timeout=660,
        )
    finally:
        stopped.set()
        sampler.join(timeout=65)
    # Playwright emits Unicode even when a redirected Windows console uses cp1252.
    output_encoding = sys.stdout.encoding or "utf-8"
    print(result.stdout.rstrip().encode(output_encoding, "backslashreplace").decode(output_encoding), flush=True)
    proofs = re.findall(r"Installed Control Station Mock Batch: (\\{[^\\r\\n]+\\})", result.stdout)
    if result.returncode or len(proofs) != 1:
        raise InstallerAcceptanceError("installed Windows Browser Batch did not return one passing proof")
    proof = json.loads(proofs[0])
    expected = {(item[0], site) for item in identities for site in range(1, 9)}
    jobs = proof.get("jobs", [])
    if (proof["outcome"] != "PASS" or proof["operations"] != ["erase", "program", "verify"]
            or not re.fullmatch(r"[0-9a-f]{32}", proof["batch_id"])
            or len(jobs) != 64 or {(job["ppu_alias"], job["site_id"]) for job in jobs} != expected
            or len({job["job_id"] for job in jobs}) != 64
            or len({job["run_id"] for job in jobs}) != 64
            or not all(job["safe_off"] is True and re.fullmatch(r"[0-9a-f]{64}", job["record_id"]) for job in jobs)):
        raise InstallerAcceptanceError("installed Windows Browser Batch proof did not cover all 64 Mock Sites")
    if sampler.is_alive() or sample_errors or len(samples) < 2:
        raise InstallerAcceptanceError("installed runtime memory sampling did not complete")
    print("Windows installed Mock 8x8 memory (sampled cohort, not an OS peak): " + json.dumps({
        "samples": len(samples), "idle": samples[0],
        "max_working_set_bytes": max(s["working_set_bytes"] for s in samples),
        "max_private_bytes": max(s["private_bytes"] for s in samples),
        "max_processes": max(s["processes"] for s in samples),
    }), flush=True)
    _stop_services()
    _start_services()
    if _managed_mock_identity() != identities:
        raise InstallerAcceptanceError("Windows SCM restart changed Mock fleet enrollment identity or generation")
    status, batch = _request_json(
        f"http://127.0.0.1:{CONSOLE_PORT}/api/manager/programming/batches/{proof['batch_id']}")
    batch = batch.get("batch", batch)
    if (status != 200 or batch.get("batch_id") != proof["batch_id"] or batch.get("outcome") != "PASS"
            or len(batch.get("units", [])) != 64):
        raise InstallerAcceptanceError("the 64-Site Browser Batch terminal result did not survive Windows SCM restart")
    print("Windows installer 8x8 authenticated Mock registration, Browser Batch and restart recovery: PASS", flush=True)
    return 18080


def _assert_managed_mock_uninstalled(release: Path, gateway_port: int) -> None:
    prefix = (str(release) + chr(92)).replace("'", "''")
    _powershell(
        f"$prefix='{prefix}'; "
        "$left=Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object "
        "{ $_.ExecutablePath -and $_.ExecutablePath.StartsWith($prefix, 'OrdinalIgnoreCase') }; "
        "if ($left) { throw ('Uninstall left installed runtime processes: ' + ($left.ProcessId -join ', ')) }; "
        f"$listener=Get-NetTCPConnection -State Listen -ErrorAction Stop | Where-Object "
        f"{{ $_.LocalPort -in @({gateway_port},18081,18082) -and "
        "($_.LocalAddress -eq '127.0.0.1' -or $_.LocalAddress -match '^127\\.0\\.80\\.[1-8]
    )
    print("Windows installer Mock Gateway and owned runtime process cleanup: PASS", flush=True)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _service_state(name: str) -> str | None:
    result = _powershell(
        f"$s=Get-Service -Name '{name}' -ErrorAction SilentlyContinue; if ($s) {{$s.Status.ToString()}} else {{'MISSING'}}",
        check=False,
    )
    state = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else "MISSING"
    return None if state == "MISSING" else state


def _wait_service(name: str, expected: str, deadline_s: float = 30) -> None:
    deadline = time.monotonic() + deadline_s
    last = None
    while time.monotonic() < deadline:
        last = _service_state(name)
        if last == expected:
            return
        time.sleep(0.25)
    raise InstallerAcceptanceError(f"service {name} did not become {expected}: last={last}")


def _stop_services() -> None:
    for name in (CONSOLE_SERVICE, MANAGER_SERVICE):
        _powershell(f"Stop-Service -Name '{name}' -Force -ErrorAction SilentlyContinue", check=False)
    for name in (CONSOLE_SERVICE, MANAGER_SERVICE):
        if _service_state(name) is not None:
            _wait_service(name, "Stopped")


def _start_services() -> None:
    _powershell(f"Start-Service -Name '{MANAGER_SERVICE}'")
    _wait_service(MANAGER_SERVICE, "Running")
    _powershell(f"Start-Service -Name '{CONSOLE_SERVICE}'")
    _wait_service(CONSOLE_SERVICE, "Running")
    _wait_manager()
    _wait_console()


def _write_smoke_config(program_data: Path) -> None:
    fake_ppu_port = _free_port()
    config = program_data / "config"
    state = program_data / "state"
    config.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    (config / "manager.yaml").write_text(
        "\n".join([
            "manager:", "  host: 127.0.0.1", f"  port: {MANAGER_PORT}",
            "  request_timeout_s: 0.2", "  poll_interval_s: 60",
            f"  observation_db_path: {state / 'manager-observations.sqlite3'}", "ppus:",
            "  - alias: installer-smoke-ppu", f"    endpoint: http://127.0.0.1:{fake_ppu_port}", "",
        ]), encoding="utf-8",
    )
    (config / "selected-ppu-alias").write_text("installer-smoke-ppu\n", encoding="utf-8")


def _assert_preserved_config_registry_fallback(program_data: Path) -> None:
    config_path = program_data / "config" / "manager.yaml"
    text = config_path.read_text(encoding="utf-8")
    if "registry_state_path:" in text:
        raise InstallerAcceptanceError(
            "preserved-config fallback acceptance requires manager.yaml without registry_state_path"
        )
    status, payload = _request_json(f"http://127.0.0.1:{MANAGER_PORT}/api/registry")
    if status != 200 or payload.get("mutable") is not True or payload.get("storage") != "file":
        raise InstallerAcceptanceError(
            f"Windows preserved-config registry fallback did not enable file-backed runtime registry: "
            f"status={status} payload={payload}"
        )
    ppus = payload.get("ppus")
    if not isinstance(ppus, list) or not any(
        isinstance(item, dict) and item.get("alias") == "installer-smoke-ppu"
        for item in ppus
    ):
        raise InstallerAcceptanceError(
            f"Windows preserved-config registry fallback did not seed preserved ppus: {payload}"
        )
    state_path = program_data / "state" / "manager-registry.json"
    if not state_path.is_file():
        raise InstallerAcceptanceError(
            f"Windows preserved-config registry fallback did not create state file: {state_path}"
        )


def _browser_fetch(node: Path, deadline_s: float = 25) -> None:
    if not node.is_file():
        raise InstallerAcceptanceError(f"bundled Node.js is unavailable for browser-style Fetch smoke: {node}")
    script = r'''const url = process.argv[1];
const deadline = Date.now() + Number(process.argv[2]);
const payload = { endpoint: "ps", timeout_ms: 100, payload: "windows-installer-smoke" };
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
  } catch (error) { last = error?.message ?? String(error); }
  await new Promise((resolve) => setTimeout(resolve, 250));
}
console.error(last);
process.exit(2);'''
    result = _run(
        [str(node), "--input-type=module", "-e", script,
         f"http://127.0.0.1:{CONSOLE_PORT}/api/manager/diagnostics/loopback", str(int(deadline_s * 1000))],
        check=False, timeout=deadline_s + 10,
    )
    if result.returncode != 0:
        raise InstallerAcceptanceError(f"browser-style BFF relay failed: {result.stdout.strip()}")


def _find_release(program_files: Path) -> Path:
    releases = program_files / "Plasma" / "releases"
    candidates = [path.parent for path in releases.glob("*/windows-installer.json") if path.is_file()]
    if len(candidates) != 1:
        raise InstallerAcceptanceError(f"expected one installed release, found {len(candidates)} under {releases}")
    return candidates[0]


def _assert_bundled_runtime_contract(release: Path) -> tuple[Path, Path]:
    manifest_path = release / "windows-installer.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise InstallerAcceptanceError(f"cannot read installed Windows manifest: {exc}") from exc
    if manifest.get("runtime_ownership") != "bundled":
        raise InstallerAcceptanceError("installed Windows manifest does not declare bundled runtime ownership")
    if "external_prerequisites" in manifest:
        raise InstallerAcceptanceError("installed Windows manifest still declares external runtime prerequisites")

    python = release / "host-runtime" / "python" / "python.exe"
    node = release / "host-runtime" / "node" / "node.exe"
    for path in (python, node):
        if not path.is_file():
            raise InstallerAcceptanceError(f"bundled runtime executable is missing: {path}")

    manager_probe = _powershell(f"& '{release / 'bin' / 'run-manager.ps1'}' -PreflightOnly")
    expected_python = f"Plasma Manager bundled Python runtime: {python.resolve()}"
    if expected_python not in manager_probe.stdout:
        raise InstallerAcceptanceError(
            f"Manager launcher did not bind to installed bundled Python: {manager_probe.stdout.strip()}"
        )
    console_probe = _powershell(f"& '{release / 'bin' / 'run-console.ps1'}' -PreflightOnly")
    expected_node = f"Plasma Console bundled Node.js runtime: {node.resolve()}"
    if expected_node not in console_probe.stdout:
        raise InstallerAcceptanceError(
            f"Console launcher did not bind to installed bundled Node.js: {console_probe.stdout.strip()}"
        )
    return python, node


def _assert_os_offline(release: Path) -> None:
    if os.environ.get("PLASMA_REQUIRE_OS_OFFLINE") != "1":
        return
    python = release / "manager-venv" / "Scripts" / "python.exe"
    node = release / "host-runtime" / "node" / "node.exe"
    python_probe = (
        "import socket; "
        "s=socket.socket(); s.settimeout(3); "
        "result=s.connect_ex(('1.1.1.1', 443)); s.close(); "
        "raise SystemExit(0 if result else 1)"
    )
    node_probe = (
        "const s=require('net').connect(443,'1.1.1.1');"
        "s.setTimeout(3000);s.on('connect',()=>process.exit(1));"
        "s.on('error',()=>process.exit(0));s.on('timeout',()=>process.exit(0));"
    )
    for command in ([str(python), "-I", "-B", "-c", python_probe],
                    [str(node), "-e", node_probe]):
        result = _run(command, check=False, timeout=10)
        if result.returncode != 0:
            raise InstallerAcceptanceError(f"OS outbound denial failed for {command[0]}: {result.stdout}")
    _wait_manager()
    _wait_console()
    print("Windows OS firewall denies packaged Manager and BFF Internet; loopback services: PASS", flush=True)


def run_acceptance(msi: Path, *, mock_browser_tests: Path | None = None) -> None:
    if sys.platform != "win32":
        raise InstallerAcceptanceError("Windows installer acceptance requires Windows")
    msi = msi.resolve()
    if not msi.is_file():
        raise InstallerAcceptanceError(f"MSI does not exist: {msi}")

    program_files = Path(os.environ["ProgramFiles"])
    program_data = Path(os.environ["ProgramData"]) / "Plasma"
    log_path = msi.with_suffix(".install.log")
    install = _run(["msiexec.exe", "/i", str(msi), "/qn", "/norestart", "/l*v", str(log_path)], check=False, timeout=180)
    if install.returncode != 0:
        raise InstallerAcceptanceError(f"msiexec install failed with {install.returncode}; log={log_path}")

    release = _find_release(program_files)
    required = (
        release / "runtime" / "console" / "server.js", release / "runtime" / "manager" / "run-manager.py",
        release / "manager-venv" / ".plasma-wheel-lock", release / "manager-venv" / "Scripts" / "python.exe",
        release / "host-runtime" / "python" / "python.exe", release / "host-runtime" / "python" / "LICENSE.txt",
        release / "host-runtime" / "node" / "node.exe", release / "host-runtime" / "node" / "LICENSE.txt",
        release / "bin" / "plasma-manager-service.exe", release / "bin" / "plasma-manager-service.xml",
        release / "bin" / "plasma-console-service.exe", release / "bin" / "plasma-console-service.xml",
        release / "THIRD_PARTY_LICENSES" / "WinSW.txt", program_data / "config" / "manager.yaml",
        program_data / "config" / "selected-ppu-alias",
    )
    for path in required:
        if not path.exists():
            raise InstallerAcceptanceError(f"installed path is missing: {path}")
    _, bundled_node = _assert_bundled_runtime_contract(release)
    venv_python = release / "manager-venv" / "Scripts" / "python.exe"
    _run([str(venv_python), "-I", "-B", "-c", "import sys, fastapi, uvicorn, pydantic_core; assert sys.prefix != sys.base_prefix"])
    if (release / "runtime" / "manager" / "manager.pyz").exists():
        raise InstallerAcceptanceError("legacy Manager zipapp shipped in new installer")
    if _service_state(MANAGER_SERVICE) != "Running" or _service_state(CONSOLE_SERVICE) != "Running":
        raise InstallerAcceptanceError("MSI did not register and start both SCM services")
    _wait_manager()
    _wait_console()
    _assert_os_offline(release)
    _assert_console_static_assets()
    _assert_clean_install_managed_routing()
    _assert_packaged_mock(venv_python)
    gateway_port = (_assert_managed_mock_batch(bundled_node, mock_browser_tests.resolve(), release)
                    if mock_browser_tests is not None else None)
    print("Windows installer self-contained runtime binding: PASS", flush=True)
    print("Windows installer initial SCM launch: PASS", flush=True)
    print("Windows installer Control Station product entry and static assets: PASS", flush=True)
    print("Windows installer clean-install managed routing: PASS", flush=True)

    # Simulate an older MSI-preserved Manager config that predates both
    # registry_state_path and the runtime registry state file. The current
    # launcher must recover the product-owned mutable registry path, seed it
    # from the preserved ppus list, and avoid rewriting manager.yaml.
    _stop_services()
    (program_data / "state" / "manager-registry.json").unlink(missing_ok=True)
    _write_smoke_config(program_data)
    _start_services()
    _assert_preserved_config_registry_fallback(program_data)
    _assert_console_static_assets()
    _browser_fetch(bundled_node)
    print("Windows installer preserved-config mutable registry fallback: PASS", flush=True)
    print("Windows installer Browser -> Console/BFF -> Manager: PASS", flush=True)

    _stop_services()
    _start_services()
    _assert_console_static_assets()
    _browser_fetch(bundled_node)
    print("Windows installer Control Station entry/assets after SCM restart: PASS", flush=True)
    print("Windows installer SCM restart persistence: PASS", flush=True)

    _stop_services()
    if _service_state(MANAGER_SERVICE) != "Stopped" or _service_state(CONSOLE_SERVICE) != "Stopped":
        raise InstallerAcceptanceError("service stop did not reach Stopped state")
    _start_services()
    _assert_console_static_assets()
    print("Windows installer SCM stop/start: PASS", flush=True)

    mutable_config = (program_data / "config" / "manager.yaml").read_text(encoding="utf-8")
    uninstall_log = msi.with_suffix(".uninstall.log")
    uninstall = _run(["msiexec.exe", "/x", str(msi), "/qn", "/norestart", "/l*v", str(uninstall_log)], check=False, timeout=180)
    if uninstall.returncode != 0:
        raise InstallerAcceptanceError(f"msiexec uninstall failed with {uninstall.returncode}; log={uninstall_log}")
    if _service_state(MANAGER_SERVICE) is not None or _service_state(CONSOLE_SERVICE) is not None:
        raise InstallerAcceptanceError("uninstall left SCM services registered")
    if gateway_port is not None:
        _assert_managed_mock_uninstalled(release, gateway_port)
    if release.exists():
        remaining = sorted(str(path.relative_to(release)) for path in release.rglob("*"))
        excerpt = "\n".join(remaining[:100])
        raise InstallerAcceptanceError(
            f"uninstall left immutable release directory: {release}; "
            f"{len(remaining)} remaining entries\n{excerpt}\nMSI log: {uninstall_log}"
        )
    if not (program_data / "config" / "manager.yaml").is_file():
        raise InstallerAcceptanceError("uninstall removed persistent Manager configuration")
    if (program_data / "config" / "manager.yaml").read_text(encoding="utf-8") != mutable_config:
        raise InstallerAcceptanceError("uninstall mutated persistent Manager configuration")
    print("Windows installer basic uninstall with mutable config preservation: PASS", flush=True)
    if mock_browser_tests is not None:
        # Keep the completed native phase, including its private enrollment and
        # durable Batch evidence. The genuine pinned legacy fixture must not
        # be asked to load credentials it never supported on Windows.
        if os.environ.get("GITHUB_ACTIONS") == "true":
            retained = program_data.with_name("Plasma-native-smoke-retained")
            if retained.exists() or program_data.is_symlink():
                raise InstallerAcceptanceError("native acceptance state archive already exists or is untrusted")
            program_data.rename(retained)  # Same volume; no credential reads or deletion.
            print(f"Completed native acceptance state retained at {retained}", flush=True)
    else:
        shutil.rmtree(program_data, ignore_errors=True)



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


def run_upgrade_acceptance(msi: Path, previous: Path, candidate_sha: str, failure_msi: Path | None = None) -> None:
    """Real legacy MSI -> wheel MSI major upgrade on a disposable CI host."""
    if sys.platform != "win32":
        raise InstallerAcceptanceError("upgrade acceptance requires Windows")
    msi, previous = msi.resolve(), previous.resolve()
    if msi == previous or candidate_sha == LEGACY_BASELINE_SHA:
        raise InstallerAcceptanceError("upgrade requires distinct source releases")
    for artifact in (msi, previous):
        _verify_installer_digest(artifact)
    program_files = Path(os.environ["ProgramFiles"])
    mutable = Path(os.environ["ProgramData"]) / "Plasma"
    if mutable.exists() or any((program_files / "Plasma/releases").glob("*/windows-installer.json")):
        raise InstallerAcceptanceError("upgrade acceptance requires the clean disposable host after native smoke")
    retained = mutable.with_name("Plasma-native-smoke-retained")
    if retained.exists():
        if os.environ.get("GITHUB_ACTIONS") != "true" or retained.is_symlink():
            raise InstallerAcceptanceError("native/legacy fixture state isolation requires the disposable CI host")
        _assert_managed_mock_uninstalled(program_files / "Plasma" / "releases", 18080)
        # Carry forward only the public registry, byte for byte. The native
        # PPU identity, credentials and Production Log stay untouched in the
        # completed phase; no legacy reader, conversion or data reset ships.
        registry = (retained / "state/manager-registry.json").read_bytes()
        (mutable / "state").mkdir(parents=True)
        (mutable / "state/manager-registry.json").write_bytes(registry)
        print("Legacy fixture uses separate state with the exact retained public registry", flush=True)
    _write_smoke_config(mutable)
    def install(artifact: Path) -> None:
        log = artifact.with_suffix(".upgrade-install.log")
        result = _run(["msiexec.exe", "/i", str(artifact), "/qn", "/norestart", "/l*v", str(log)],
                      check=False, timeout=240)
        if result.returncode:
            raise InstallerAcceptanceError(f"upgrade install failed: {result.returncode}; log={log}")
    install(previous)
    old = _find_release(program_files)
    _assert_release_source(old, "windows-installer.json", LEGACY_BASELINE_SHA)
    if not (old / "runtime/manager/manager.pyz").is_file():
        raise InstallerAcceptanceError("legacy baseline does not use the historical Manager zipapp")
    _wait_manager()
    _wait_console()
    _assert_upgrade_registry()
    preserved = _snapshot_mutable_state(mutable)
    if failure_msi is not None:
        failure_msi = failure_msi.resolve()
        if failure_msi in (msi, previous) or failure_msi.parent.name != "controller-rollback-fixture":
            raise InstallerAcceptanceError("rollback fixture must be distinct and non-publishable")
        _verify_installer_digest(failure_msi)
        log = failure_msi.with_suffix(".rollback-test.log")
        result = _run(["msiexec.exe", "/i", str(failure_msi), "/qn", "/norestart", "/l*v", str(log)],
                      check=False, timeout=240)
        if result.returncode != 1603 or not log.is_file():
            raise InstallerAcceptanceError(f"rollback fault did not fail as expected: {result.returncode}; log={log}")
        evidence = log.read_text(encoding="utf-16", errors="replace")
        if ("Action start" not in evidence or "InjectAcceptanceFailure" not in evidence
                or "PLASMA_ROLLBACK_TEST_AFTER_PREPARE" not in evidence):
            raise InstallerAcceptanceError(f"rollback fault action evidence missing; log={log}")
        restored = _find_release(program_files)
        if restored != old:
            raise InstallerAcceptanceError("MSI rollback did not restore legacy release")
        _assert_release_source(restored, "windows-installer.json", LEGACY_BASELINE_SHA)
        if any(_service_state(name) != "Running" for name in (MANAGER_SERVICE, CONSOLE_SERVICE)):
            raise InstallerAcceptanceError("MSI rollback did not restore running legacy services")
        _wait_manager()
        _wait_console()
        _verify_upgrade_state(mutable, preserved)
        _, node = _assert_bundled_runtime_contract(restored)
        _browser_fetch(node)
        print("Windows injected deferred action failure -> automatic legacy rollback: PASS", flush=True)
    install(msi)
    new = _find_release(program_files)
    _assert_release_source(new, "windows-installer.json", candidate_sha)
    if new == old or old.exists():
        raise InstallerAcceptanceError(f"upgrade left legacy immutable release installed: {old}")
    if (new / "runtime/manager/manager.pyz").exists() or not (new / "manager-venv/.plasma-wheel-lock").is_file():
        raise InstallerAcceptanceError("upgrade did not activate the offline wheel environment")
    _wait_manager()
    _wait_console()
    _assert_os_offline(new)
    _verify_upgrade_state(mutable, preserved)
    _, node = _assert_bundled_runtime_contract(new)
    _browser_fetch(node)
    status, payload = _request_json(
        f"http://127.0.0.1:{MANAGER_PORT}/api/devices/search?q=STM32F103C8T6&limit=1",
        timeout=30,
    )
    if status != 200 or not payload.get("results"):
        raise InstallerAcceptanceError("upgraded Product Catalog Selector unavailable")
    print("Windows legacy MSI -> wheel MSI upgrade, registry/config preservation and BFF: PASS", flush=True)
    log = msi.with_suffix(".uninstall.log")
    result = _run(["msiexec.exe", "/x", str(msi), "/qn", "/norestart", "/l*v", str(log)],
                  check=False, timeout=240)
    if result.returncode or new.exists() or _snapshot_mutable_state(mutable) != preserved:
        raise InstallerAcceptanceError(f"post-upgrade uninstall failed; log={log}")
    if any(_service_state(name) is not None for name in (MANAGER_SERVICE, CONSOLE_SERVICE)):
        raise InstallerAcceptanceError("post-upgrade uninstall left SCM services registered")
    print("Windows post-upgrade uninstall state preservation: PASS", flush=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Accept the Plasma Windows Control Station MSI pilot")
    parser.add_argument("--msi", required=True, type=Path)
    parser.add_argument("--previous-msi", type=Path)
    parser.add_argument("--candidate-sha")
    parser.add_argument("--failure-msi", type=Path)
    parser.add_argument("--mock-browser-tests", type=Path, help="existing Playwright workspace with pinned browsers installed")
    args = parser.parse_args(argv)
    if bool(args.previous_msi) != bool(args.candidate_sha):
        parser.error("--previous-msi and --candidate-sha must be supplied together")
    if args.failure_msi and not args.previous_msi:
        parser.error("--failure-msi requires a previous release")
    if args.mock_browser_tests and args.previous_msi:
        parser.error("--mock-browser-tests requires a clean installation rather than an upgrade")
    try:
        if args.previous_msi:
            run_upgrade_acceptance(args.msi, args.previous_msi, args.candidate_sha, args.failure_msi)
        else:
            run_acceptance(args.msi, mock_browser_tests=args.mock_browser_tests)
    except InstallerAcceptanceError as exc:
        print(f"windows-control-station-installer-acceptance: {exc}", file=sys.stderr)
        uninstall_log = args.msi.resolve().with_suffix(".uninstall.log")
        if uninstall_log.is_file():
            lines = uninstall_log.read_text(encoding="utf-16", errors="replace").splitlines()
            relevant = [line for line in lines if any(key in line for key in (
                "RemoveManagerVenv", "RestoreRemovedManagerVenv", "Return value 3", "RemoveFiles",
            ))]
            print("--- MSI uninstall actions ---", file=sys.stderr)
            print("\n".join(relevant[-100:]), file=sys.stderr)
        data_root = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Plasma"
        for directory in ("logs", "mock-logs"):
            log_root = data_root / directory
            if log_root.is_dir():
                for path in sorted(log_root.glob("*")):
                    if path.is_file():
                        print(f"--- {directory}/{path.name} ---", file=sys.stderr)
                        print(path.read_text(encoding="utf-8", errors="replace")[-12000:], file=sys.stderr)
        return 2
    print("Windows Control Station Installer Pilot: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
) }; "
        "if ($listener) { throw 'Uninstall left a Windows Mock service listening' }"
    )
    print("Windows installer Mock Gateway and owned runtime process cleanup: PASS", flush=True)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _service_state(name: str) -> str | None:
    result = _powershell(
        f"$s=Get-Service -Name '{name}' -ErrorAction SilentlyContinue; if ($s) {{$s.Status.ToString()}} else {{'MISSING'}}",
        check=False,
    )
    state = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else "MISSING"
    return None if state == "MISSING" else state


def _wait_service(name: str, expected: str, deadline_s: float = 30) -> None:
    deadline = time.monotonic() + deadline_s
    last = None
    while time.monotonic() < deadline:
        last = _service_state(name)
        if last == expected:
            return
        time.sleep(0.25)
    raise InstallerAcceptanceError(f"service {name} did not become {expected}: last={last}")


def _stop_services() -> None:
    for name in (CONSOLE_SERVICE, MANAGER_SERVICE):
        _powershell(f"Stop-Service -Name '{name}' -Force -ErrorAction SilentlyContinue", check=False)
    for name in (CONSOLE_SERVICE, MANAGER_SERVICE):
        if _service_state(name) is not None:
            _wait_service(name, "Stopped")


def _start_services() -> None:
    _powershell(f"Start-Service -Name '{MANAGER_SERVICE}'")
    _wait_service(MANAGER_SERVICE, "Running")
    _powershell(f"Start-Service -Name '{CONSOLE_SERVICE}'")
    _wait_service(CONSOLE_SERVICE, "Running")
    _wait_manager()
    _wait_console()


def _write_smoke_config(program_data: Path) -> None:
    fake_ppu_port = _free_port()
    config = program_data / "config"
    state = program_data / "state"
    config.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    (config / "manager.yaml").write_text(
        "\n".join([
            "manager:", "  host: 127.0.0.1", f"  port: {MANAGER_PORT}",
            "  request_timeout_s: 0.2", "  poll_interval_s: 60",
            f"  observation_db_path: {state / 'manager-observations.sqlite3'}", "ppus:",
            "  - alias: installer-smoke-ppu", f"    endpoint: http://127.0.0.1:{fake_ppu_port}", "",
        ]), encoding="utf-8",
    )
    (config / "selected-ppu-alias").write_text("installer-smoke-ppu\n", encoding="utf-8")


def _assert_preserved_config_registry_fallback(program_data: Path) -> None:
    config_path = program_data / "config" / "manager.yaml"
    text = config_path.read_text(encoding="utf-8")
    if "registry_state_path:" in text:
        raise InstallerAcceptanceError(
            "preserved-config fallback acceptance requires manager.yaml without registry_state_path"
        )
    status, payload = _request_json(f"http://127.0.0.1:{MANAGER_PORT}/api/registry")
    if status != 200 or payload.get("mutable") is not True or payload.get("storage") != "file":
        raise InstallerAcceptanceError(
            f"Windows preserved-config registry fallback did not enable file-backed runtime registry: "
            f"status={status} payload={payload}"
        )
    ppus = payload.get("ppus")
    if not isinstance(ppus, list) or not any(
        isinstance(item, dict) and item.get("alias") == "installer-smoke-ppu"
        for item in ppus
    ):
        raise InstallerAcceptanceError(
            f"Windows preserved-config registry fallback did not seed preserved ppus: {payload}"
        )
    state_path = program_data / "state" / "manager-registry.json"
    if not state_path.is_file():
        raise InstallerAcceptanceError(
            f"Windows preserved-config registry fallback did not create state file: {state_path}"
        )


def _browser_fetch(node: Path, deadline_s: float = 25) -> None:
    if not node.is_file():
        raise InstallerAcceptanceError(f"bundled Node.js is unavailable for browser-style Fetch smoke: {node}")
    script = r'''const url = process.argv[1];
const deadline = Date.now() + Number(process.argv[2]);
const payload = { endpoint: "ps", timeout_ms: 100, payload: "windows-installer-smoke" };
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
  } catch (error) { last = error?.message ?? String(error); }
  await new Promise((resolve) => setTimeout(resolve, 250));
}
console.error(last);
process.exit(2);'''
    result = _run(
        [str(node), "--input-type=module", "-e", script,
         f"http://127.0.0.1:{CONSOLE_PORT}/api/manager/diagnostics/loopback", str(int(deadline_s * 1000))],
        check=False, timeout=deadline_s + 10,
    )
    if result.returncode != 0:
        raise InstallerAcceptanceError(f"browser-style BFF relay failed: {result.stdout.strip()}")


def _find_release(program_files: Path) -> Path:
    releases = program_files / "Plasma" / "releases"
    candidates = [path.parent for path in releases.glob("*/windows-installer.json") if path.is_file()]
    if len(candidates) != 1:
        raise InstallerAcceptanceError(f"expected one installed release, found {len(candidates)} under {releases}")
    return candidates[0]


def _assert_bundled_runtime_contract(release: Path) -> tuple[Path, Path]:
    manifest_path = release / "windows-installer.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise InstallerAcceptanceError(f"cannot read installed Windows manifest: {exc}") from exc
    if manifest.get("runtime_ownership") != "bundled":
        raise InstallerAcceptanceError("installed Windows manifest does not declare bundled runtime ownership")
    if "external_prerequisites" in manifest:
        raise InstallerAcceptanceError("installed Windows manifest still declares external runtime prerequisites")

    python = release / "host-runtime" / "python" / "python.exe"
    node = release / "host-runtime" / "node" / "node.exe"
    for path in (python, node):
        if not path.is_file():
            raise InstallerAcceptanceError(f"bundled runtime executable is missing: {path}")

    manager_probe = _powershell(f"& '{release / 'bin' / 'run-manager.ps1'}' -PreflightOnly")
    expected_python = f"Plasma Manager bundled Python runtime: {python.resolve()}"
    if expected_python not in manager_probe.stdout:
        raise InstallerAcceptanceError(
            f"Manager launcher did not bind to installed bundled Python: {manager_probe.stdout.strip()}"
        )
    console_probe = _powershell(f"& '{release / 'bin' / 'run-console.ps1'}' -PreflightOnly")
    expected_node = f"Plasma Console bundled Node.js runtime: {node.resolve()}"
    if expected_node not in console_probe.stdout:
        raise InstallerAcceptanceError(
            f"Console launcher did not bind to installed bundled Node.js: {console_probe.stdout.strip()}"
        )
    return python, node


def _assert_os_offline(release: Path) -> None:
    if os.environ.get("PLASMA_REQUIRE_OS_OFFLINE") != "1":
        return
    python = release / "manager-venv" / "Scripts" / "python.exe"
    node = release / "host-runtime" / "node" / "node.exe"
    python_probe = (
        "import socket; "
        "s=socket.socket(); s.settimeout(3); "
        "result=s.connect_ex(('1.1.1.1', 443)); s.close(); "
        "raise SystemExit(0 if result else 1)"
    )
    node_probe = (
        "const s=require('net').connect(443,'1.1.1.1');"
        "s.setTimeout(3000);s.on('connect',()=>process.exit(1));"
        "s.on('error',()=>process.exit(0));s.on('timeout',()=>process.exit(0));"
    )
    for command in ([str(python), "-I", "-B", "-c", python_probe],
                    [str(node), "-e", node_probe]):
        result = _run(command, check=False, timeout=10)
        if result.returncode != 0:
            raise InstallerAcceptanceError(f"OS outbound denial failed for {command[0]}: {result.stdout}")
    _wait_manager()
    _wait_console()
    print("Windows OS firewall denies packaged Manager and BFF Internet; loopback services: PASS", flush=True)


def run_acceptance(msi: Path, *, mock_browser_tests: Path | None = None) -> None:
    if sys.platform != "win32":
        raise InstallerAcceptanceError("Windows installer acceptance requires Windows")
    msi = msi.resolve()
    if not msi.is_file():
        raise InstallerAcceptanceError(f"MSI does not exist: {msi}")

    program_files = Path(os.environ["ProgramFiles"])
    program_data = Path(os.environ["ProgramData"]) / "Plasma"
    log_path = msi.with_suffix(".install.log")
    install = _run(["msiexec.exe", "/i", str(msi), "/qn", "/norestart", "/l*v", str(log_path)], check=False, timeout=180)
    if install.returncode != 0:
        raise InstallerAcceptanceError(f"msiexec install failed with {install.returncode}; log={log_path}")

    release = _find_release(program_files)
    required = (
        release / "runtime" / "console" / "server.js", release / "runtime" / "manager" / "run-manager.py",
        release / "manager-venv" / ".plasma-wheel-lock", release / "manager-venv" / "Scripts" / "python.exe",
        release / "host-runtime" / "python" / "python.exe", release / "host-runtime" / "python" / "LICENSE.txt",
        release / "host-runtime" / "node" / "node.exe", release / "host-runtime" / "node" / "LICENSE.txt",
        release / "bin" / "plasma-manager-service.exe", release / "bin" / "plasma-manager-service.xml",
        release / "bin" / "plasma-console-service.exe", release / "bin" / "plasma-console-service.xml",
        release / "THIRD_PARTY_LICENSES" / "WinSW.txt", program_data / "config" / "manager.yaml",
        program_data / "config" / "selected-ppu-alias",
    )
    for path in required:
        if not path.exists():
            raise InstallerAcceptanceError(f"installed path is missing: {path}")
    _, bundled_node = _assert_bundled_runtime_contract(release)
    venv_python = release / "manager-venv" / "Scripts" / "python.exe"
    _run([str(venv_python), "-I", "-B", "-c", "import sys, fastapi, uvicorn, pydantic_core; assert sys.prefix != sys.base_prefix"])
    if (release / "runtime" / "manager" / "manager.pyz").exists():
        raise InstallerAcceptanceError("legacy Manager zipapp shipped in new installer")
    if _service_state(MANAGER_SERVICE) != "Running" or _service_state(CONSOLE_SERVICE) != "Running":
        raise InstallerAcceptanceError("MSI did not register and start both SCM services")
    _wait_manager()
    _wait_console()
    _assert_os_offline(release)
    _assert_console_static_assets()
    _assert_clean_install_managed_routing()
    _assert_packaged_mock(venv_python)
    gateway_port = (_assert_managed_mock_batch(bundled_node, mock_browser_tests.resolve(), release)
                    if mock_browser_tests is not None else None)
    print("Windows installer self-contained runtime binding: PASS", flush=True)
    print("Windows installer initial SCM launch: PASS", flush=True)
    print("Windows installer Control Station product entry and static assets: PASS", flush=True)
    print("Windows installer clean-install managed routing: PASS", flush=True)

    # Simulate an older MSI-preserved Manager config that predates both
    # registry_state_path and the runtime registry state file. The current
    # launcher must recover the product-owned mutable registry path, seed it
    # from the preserved ppus list, and avoid rewriting manager.yaml.
    _stop_services()
    (program_data / "state" / "manager-registry.json").unlink(missing_ok=True)
    _write_smoke_config(program_data)
    _start_services()
    _assert_preserved_config_registry_fallback(program_data)
    _assert_console_static_assets()
    _browser_fetch(bundled_node)
    print("Windows installer preserved-config mutable registry fallback: PASS", flush=True)
    print("Windows installer Browser -> Console/BFF -> Manager: PASS", flush=True)

    _stop_services()
    _start_services()
    _assert_console_static_assets()
    _browser_fetch(bundled_node)
    print("Windows installer Control Station entry/assets after SCM restart: PASS", flush=True)
    print("Windows installer SCM restart persistence: PASS", flush=True)

    _stop_services()
    if _service_state(MANAGER_SERVICE) != "Stopped" or _service_state(CONSOLE_SERVICE) != "Stopped":
        raise InstallerAcceptanceError("service stop did not reach Stopped state")
    _start_services()
    _assert_console_static_assets()
    print("Windows installer SCM stop/start: PASS", flush=True)

    mutable_config = (program_data / "config" / "manager.yaml").read_text(encoding="utf-8")
    uninstall_log = msi.with_suffix(".uninstall.log")
    uninstall = _run(["msiexec.exe", "/x", str(msi), "/qn", "/norestart", "/l*v", str(uninstall_log)], check=False, timeout=180)
    if uninstall.returncode != 0:
        raise InstallerAcceptanceError(f"msiexec uninstall failed with {uninstall.returncode}; log={uninstall_log}")
    if _service_state(MANAGER_SERVICE) is not None or _service_state(CONSOLE_SERVICE) is not None:
        raise InstallerAcceptanceError("uninstall left SCM services registered")
    if gateway_port is not None:
        _assert_managed_mock_uninstalled(release, gateway_port)
    if release.exists():
        remaining = sorted(str(path.relative_to(release)) for path in release.rglob("*"))
        excerpt = "\n".join(remaining[:100])
        raise InstallerAcceptanceError(
            f"uninstall left immutable release directory: {release}; "
            f"{len(remaining)} remaining entries\n{excerpt}\nMSI log: {uninstall_log}"
        )
    if not (program_data / "config" / "manager.yaml").is_file():
        raise InstallerAcceptanceError("uninstall removed persistent Manager configuration")
    if (program_data / "config" / "manager.yaml").read_text(encoding="utf-8") != mutable_config:
        raise InstallerAcceptanceError("uninstall mutated persistent Manager configuration")
    print("Windows installer basic uninstall with mutable config preservation: PASS", flush=True)
    if mock_browser_tests is not None:
        # Keep the completed native phase, including its private enrollment and
        # durable Batch evidence. The genuine pinned legacy fixture must not
        # be asked to load credentials it never supported on Windows.
        if os.environ.get("GITHUB_ACTIONS") == "true":
            retained = program_data.with_name("Plasma-native-smoke-retained")
            if retained.exists() or program_data.is_symlink():
                raise InstallerAcceptanceError("native acceptance state archive already exists or is untrusted")
            program_data.rename(retained)  # Same volume; no credential reads or deletion.
            print(f"Completed native acceptance state retained at {retained}", flush=True)
    else:
        shutil.rmtree(program_data, ignore_errors=True)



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


def run_upgrade_acceptance(msi: Path, previous: Path, candidate_sha: str, failure_msi: Path | None = None) -> None:
    """Real legacy MSI -> wheel MSI major upgrade on a disposable CI host."""
    if sys.platform != "win32":
        raise InstallerAcceptanceError("upgrade acceptance requires Windows")
    msi, previous = msi.resolve(), previous.resolve()
    if msi == previous or candidate_sha == LEGACY_BASELINE_SHA:
        raise InstallerAcceptanceError("upgrade requires distinct source releases")
    for artifact in (msi, previous):
        _verify_installer_digest(artifact)
    program_files = Path(os.environ["ProgramFiles"])
    mutable = Path(os.environ["ProgramData"]) / "Plasma"
    if mutable.exists() or any((program_files / "Plasma/releases").glob("*/windows-installer.json")):
        raise InstallerAcceptanceError("upgrade acceptance requires the clean disposable host after native smoke")
    retained = mutable.with_name("Plasma-native-smoke-retained")
    if retained.exists():
        if os.environ.get("GITHUB_ACTIONS") != "true" or retained.is_symlink():
            raise InstallerAcceptanceError("native/legacy fixture state isolation requires the disposable CI host")
        _assert_managed_mock_uninstalled(program_files / "Plasma" / "releases", 18080)
        # Carry forward only the public registry, byte for byte. The native
        # PPU identity, credentials and Production Log stay untouched in the
        # completed phase; no legacy reader, conversion or data reset ships.
        registry = (retained / "state/manager-registry.json").read_bytes()
        (mutable / "state").mkdir(parents=True)
        (mutable / "state/manager-registry.json").write_bytes(registry)
        print("Legacy fixture uses separate state with the exact retained public registry", flush=True)
    _write_smoke_config(mutable)
    def install(artifact: Path) -> None:
        log = artifact.with_suffix(".upgrade-install.log")
        result = _run(["msiexec.exe", "/i", str(artifact), "/qn", "/norestart", "/l*v", str(log)],
                      check=False, timeout=240)
        if result.returncode:
            raise InstallerAcceptanceError(f"upgrade install failed: {result.returncode}; log={log}")
    install(previous)
    old = _find_release(program_files)
    _assert_release_source(old, "windows-installer.json", LEGACY_BASELINE_SHA)
    if not (old / "runtime/manager/manager.pyz").is_file():
        raise InstallerAcceptanceError("legacy baseline does not use the historical Manager zipapp")
    _wait_manager()
    _wait_console()
    _assert_upgrade_registry()
    preserved = _snapshot_mutable_state(mutable)
    if failure_msi is not None:
        failure_msi = failure_msi.resolve()
        if failure_msi in (msi, previous) or failure_msi.parent.name != "controller-rollback-fixture":
            raise InstallerAcceptanceError("rollback fixture must be distinct and non-publishable")
        _verify_installer_digest(failure_msi)
        log = failure_msi.with_suffix(".rollback-test.log")
        result = _run(["msiexec.exe", "/i", str(failure_msi), "/qn", "/norestart", "/l*v", str(log)],
                      check=False, timeout=240)
        if result.returncode != 1603 or not log.is_file():
            raise InstallerAcceptanceError(f"rollback fault did not fail as expected: {result.returncode}; log={log}")
        evidence = log.read_text(encoding="utf-16", errors="replace")
        if ("Action start" not in evidence or "InjectAcceptanceFailure" not in evidence
                or "PLASMA_ROLLBACK_TEST_AFTER_PREPARE" not in evidence):
            raise InstallerAcceptanceError(f"rollback fault action evidence missing; log={log}")
        restored = _find_release(program_files)
        if restored != old:
            raise InstallerAcceptanceError("MSI rollback did not restore legacy release")
        _assert_release_source(restored, "windows-installer.json", LEGACY_BASELINE_SHA)
        if any(_service_state(name) != "Running" for name in (MANAGER_SERVICE, CONSOLE_SERVICE)):
            raise InstallerAcceptanceError("MSI rollback did not restore running legacy services")
        _wait_manager()
        _wait_console()
        _verify_upgrade_state(mutable, preserved)
        _, node = _assert_bundled_runtime_contract(restored)
        _browser_fetch(node)
        print("Windows injected deferred action failure -> automatic legacy rollback: PASS", flush=True)
    install(msi)
    new = _find_release(program_files)
    _assert_release_source(new, "windows-installer.json", candidate_sha)
    if new == old or old.exists():
        raise InstallerAcceptanceError(f"upgrade left legacy immutable release installed: {old}")
    if (new / "runtime/manager/manager.pyz").exists() or not (new / "manager-venv/.plasma-wheel-lock").is_file():
        raise InstallerAcceptanceError("upgrade did not activate the offline wheel environment")
    _wait_manager()
    _wait_console()
    _assert_os_offline(new)
    _verify_upgrade_state(mutable, preserved)
    _, node = _assert_bundled_runtime_contract(new)
    _browser_fetch(node)
    status, payload = _request_json(
        f"http://127.0.0.1:{MANAGER_PORT}/api/devices/search?q=STM32F103C8T6&limit=1",
        timeout=30,
    )
    if status != 200 or not payload.get("results"):
        raise InstallerAcceptanceError("upgraded Product Catalog Selector unavailable")
    print("Windows legacy MSI -> wheel MSI upgrade, registry/config preservation and BFF: PASS", flush=True)
    log = msi.with_suffix(".uninstall.log")
    result = _run(["msiexec.exe", "/x", str(msi), "/qn", "/norestart", "/l*v", str(log)],
                  check=False, timeout=240)
    if result.returncode or new.exists() or _snapshot_mutable_state(mutable) != preserved:
        raise InstallerAcceptanceError(f"post-upgrade uninstall failed; log={log}")
    if any(_service_state(name) is not None for name in (MANAGER_SERVICE, CONSOLE_SERVICE)):
        raise InstallerAcceptanceError("post-upgrade uninstall left SCM services registered")
    print("Windows post-upgrade uninstall state preservation: PASS", flush=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Accept the Plasma Windows Control Station MSI pilot")
    parser.add_argument("--msi", required=True, type=Path)
    parser.add_argument("--previous-msi", type=Path)
    parser.add_argument("--candidate-sha")
    parser.add_argument("--failure-msi", type=Path)
    parser.add_argument("--mock-browser-tests", type=Path, help="existing Playwright workspace with pinned browsers installed")
    args = parser.parse_args(argv)
    if bool(args.previous_msi) != bool(args.candidate_sha):
        parser.error("--previous-msi and --candidate-sha must be supplied together")
    if args.failure_msi and not args.previous_msi:
        parser.error("--failure-msi requires a previous release")
    if args.mock_browser_tests and args.previous_msi:
        parser.error("--mock-browser-tests requires a clean installation rather than an upgrade")
    try:
        if args.previous_msi:
            run_upgrade_acceptance(args.msi, args.previous_msi, args.candidate_sha, args.failure_msi)
        else:
            run_acceptance(args.msi, mock_browser_tests=args.mock_browser_tests)
    except InstallerAcceptanceError as exc:
        print(f"windows-control-station-installer-acceptance: {exc}", file=sys.stderr)
        uninstall_log = args.msi.resolve().with_suffix(".uninstall.log")
        if uninstall_log.is_file():
            lines = uninstall_log.read_text(encoding="utf-16", errors="replace").splitlines()
            relevant = [line for line in lines if any(key in line for key in (
                "RemoveManagerVenv", "RestoreRemovedManagerVenv", "Return value 3", "RemoveFiles",
            ))]
            print("--- MSI uninstall actions ---", file=sys.stderr)
            print("\n".join(relevant[-100:]), file=sys.stderr)
        data_root = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Plasma"
        for directory in ("logs", "mock-logs"):
            log_root = data_root / directory
            if log_root.is_dir():
                for path in sorted(log_root.glob("*")):
                    if path.is_file():
                        print(f"--- {directory}/{path.name} ---", file=sys.stderr)
                        print(path.read_text(encoding="utf-8", errors="replace")[-12000:], file=sys.stderr)
        return 2
    print("Windows Control Station Installer Pilot: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
