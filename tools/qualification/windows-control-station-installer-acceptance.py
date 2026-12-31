#!/usr/bin/env python3
"""Install and exercise the unsigned Windows Control Station MSI pilot."""

from __future__ import annotations

import argparse
import base64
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
from pathlib import Path, PureWindowsPath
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


def _managed_mock_identity(deadline_s: float = 180, *,
                           extra_registry: dict[str, str] | None = None
                           ) -> tuple[tuple[str, str, str, int, int], ...]:
    """Require eight authenticated Mock devices plus only the declared offline fixtures."""
    origin = f"http://127.0.0.1:{CONSOLE_PORT}/api/manager"
    expected = {f"mock-ppu-{i:02d}": f"127.0.80.{i}" if i != 1 else "127.0.0.1"
                for i in range(1, 9)}
    extras = extra_registry or {}
    all_aliases = set(expected) | set(extras)
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        try:
            _, fleet = _request_json(f"http://127.0.0.1:{CONSOLE_PORT}/api/fleet")
            ppus = fleet.get("ppus")
            if not isinstance(ppus, list) or len(ppus) != len(all_aliases):
                time.sleep(0.5)
                continue
            by_alias = {ppu.get("alias"): ppu for ppu in ppus}
            if set(by_alias) != all_aliases:
                raise InstallerAcceptanceError("MSI fleet aliases do not match the exact acceptance fixture")
            if any(by_alias[alias].get("ppu_class") == "mock"
                   or by_alias[alias].get("transport_state") != "unreachable"
                   for alias in extras):
                time.sleep(0.5)
                continue
            ppus = [by_alias[alias] for alias in expected]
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
            if set(entries) != all_aliases or any(
                entries[alias].get("endpoint") != endpoint
                or entries[alias].get("lifecycle") != "commissioned"
                for alias, endpoint in extras.items()
            ):
                raise InstallerAcceptanceError("mixed registry fixture was changed or lost")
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


def _mock_fleet(action: str = "", *, until: str | None = None, deadline_s: float = 90) -> dict:
    """Use the operator's own Console route; optionally wait for one state."""
    base = f"http://127.0.0.1:{CONSOLE_PORT}/api/manager/mock-fleet"
    status, payload = _request_json(base + (f"/{action}" if action else ""), timeout=15,
                                    **({"method": "POST", "payload": {}} if action else {}))
    if status != (202 if action else 200):
        raise InstallerAcceptanceError(f"Mock fleet {action or 'status'} returned {status}: {payload}")
    deadline = time.monotonic() + deadline_s
    while until is not None and payload["mock_fleet"]["state"] != until:
        if time.monotonic() > deadline:
            raise InstallerAcceptanceError(f"Mock fleet never became {until}: {payload}")
        time.sleep(0.2)
        _, payload = _request_json(base, timeout=15)
    return payload["mock_fleet"]


def _assert_mock_not_running(release: Path, *, registry: dict[str, str] | None = None) -> dict:
    """No Mock process, listener or registry entry; the rest of the product works."""
    _mock_fleet(until="stopped")
    sample = _runtime_memory_sample(release)
    if sample["role_process_candidates"]:
        raise InstallerAcceptanceError(f"Mock processes run without a request: {sample['role_process_candidates']}")
    _powershell("if (Get-NetTCPConnection -State Listen -LocalPort 18080,18081,18082 -ErrorAction SilentlyContinue "
                "| Where-Object { $_.LocalAddress -like '127.*' }) { throw 'a Mock listener is open' }")
    _, payload = _request_json(f"http://127.0.0.1:{CONSOLE_PORT}/api/manager/registry", timeout=10)
    entries = {item["alias"] for item in payload.get("registry", payload)["ppus"]}
    if entries != set(registry or {}):
        raise InstallerAcceptanceError(f"unexpected registry entries without a Mock: {sorted(entries)}")
    status, devices = _request_json(
        f"http://127.0.0.1:{CONSOLE_PORT}/api/manager/devices/search?q=STM32F103&limit=1", timeout=30)
    if status != 200:
        raise InstallerAcceptanceError(f"IC Selector is unavailable without the Mock: {status} {devices}")
    return sample


def _shared_role_workers(release: Path, matches: list[dict]) -> list[str]:
    """Count executing Runtime/Bootstrap/Gateway, not their native venv shims.

    Every candidate must be a bundled Python worker or its verified same-role
    venv parent. An extra worker, orphan shim, or unknown image still fails.
    The cohort memory sample includes both workers and shims.
    """
    root = PureWindowsPath(release)
    runtime = root / "host-runtime" / "python" / "python.exe"
    redirector = root / "manager-venv" / "Scripts" / "python.exe"
    workers = [item for item in matches if PureWindowsPath(item["image"] or "") == runtime]
    shims = [item for item in matches if PureWindowsPath(item["image"] or "") == redirector]
    roles = sorted(item["role"] for item in workers)
    if (roles != ["bootstrap", "gateway", "runtime"]
            or len(workers) + len(shims) != len(matches)
            or any(sum((worker["parent"] == shim["pid"] and worker["role"] == shim["role"])
                       for worker in workers) != 1 for shim in shims)):
        raise InstallerAcceptanceError(
            "8x8 Mock requires exactly three shared role workers; observed "
            + json.dumps(matches, sort_keys=True))
    return roles


def _runtime_memory_sample(release: Path) -> dict:
    prefix = (str(release) + chr(92)).replace("'", "''")
    result = _powershell(
        f"$prefix='{prefix}'; "
        "$all=@(Get-CimInstance Win32_Process -ErrorAction Stop); "
        "$ids=[System.Collections.Generic.HashSet[uint32]]::new(); "
        "foreach ($item in $all) { if ($item.ExecutablePath -and "
        "$item.ExecutablePath.StartsWith($prefix, 'OrdinalIgnoreCase') -and "
        "$item.Name -in @('plasma-manager-service.exe','plasma-console-service.exe')) "
        "{ [void]$ids.Add($item.ProcessId) } }; "
        "if ($ids.Count -ne 2) { throw 'installed SCM service ownership roots not found' }; "
        "do { $before=$ids.Count; foreach ($item in $all) { "
        "if ($ids.Contains($item.ParentProcessId)) { [void]$ids.Add($item.ProcessId) } } "
        "} while ($ids.Count -ne $before); "
        "$p=@($all | Where-Object { $ids.Contains($_.ProcessId) }); "
        "$match='(?:^|\\s)-m\\s+\"?plasma_server[.]mock_fleet_role\"?\\s+--role\\s+\"?(runtime|bootstrap|gateway)\"?(?:\\s|$)'; "
        "$roles=@(foreach ($process in $p) { if ($process.CommandLine -match $match) { "
        "@{role=$Matches[1];pid=$process.ProcessId;parent=$process.ParentProcessId;"
        "image=$process.ExecutablePath} } }); "
        "$memory=@(foreach ($process in $p) { "
        "@{pid=$process.ProcessId;parent=$process.ParentProcessId;image=$process.ExecutablePath;"
        "name=$process.Name;working_set_bytes=$process.WorkingSetSize;private_bytes=$process.PrivatePageCount} }); "
        "@{processes=$p.Count; role_process_candidates=$roles; process_memory=$memory; "
        "working_set_bytes=($p | Measure-Object WorkingSetSize -Sum).Sum; "
        "private_bytes=($p | Measure-Object PrivatePageCount -Sum).Sum} | ConvertTo-Json -Compress -Depth 4"
    )
    sample = json.loads(result.stdout)
    if sample.get("processes", 0) <= 0 or any(
            type(sample.get(key)) not in (int, float) or sample[key] <= 0
            for key in ("working_set_bytes", "private_bytes")):
        raise InstallerAcceptanceError("installed runtime memory measurement unavailable")
    return sample


def _seed_mixed_registry_fixture() -> dict[str, str]:
    """CI-only: reproduce a preserved commissioned registry, never claim live hardware."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise InstallerAcceptanceError("mixed registry fixture is restricted to disposable CI")
    _stop_services()
    registry = Path(os.environ["ProgramData"]) / "Plasma" / "state" / "manager-registry.json"
    data = json.loads(registry.read_text(encoding="utf-8"))
    records = data["ppus"]
    if (data.get("schema_version") != 1
            or {item["alias"] for item in records} != {f"mock-ppu-{i:02d}" for i in range(1, 9)}
            or len(records) != 8):
        raise InstallerAcceptanceError("expected the eight clean MSI registry records before seeding")
    # Closed local endpoints: never contact a real PPU or external server.
    # Keep the exact installed identities; model the owner's retained public
    # records, including their commissioned lifecycle, without forging credentials.
    fixtures = {
        "installer-incompatible-https": f"https://127.0.0.1:{_free_port()}",
        "installer-offline-ppu": f"http://127.0.0.1:{_free_port()}",
    }
    stamp = records[0]["updated_at"]
    for alias, endpoint in fixtures.items():
        records.append({"alias": alias, "endpoint": endpoint, "lifecycle": "commissioned",
                        "registered_at": stamp, "updated_at": stamp})
    registry.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    _start_services()
    return fixtures


def _direct_installed_manager(release: Path, sample: dict) -> dict:
    """Verify native SCM ownership before attributing Manager Private Bytes."""
    rows = sample["process_memory"]
    if any(item["name"].lower() in {"powershell.exe", "pwsh.exe"} for item in rows):
        raise InstallerAcceptanceError("installed SCM service tree retained a PowerShell launcher")
    root = PureWindowsPath(release)
    def owned(image: PureWindowsPath, parent: int | None = None) -> dict:
        found = [item for item in rows if PureWindowsPath(item["image"] or "") == image
                 and (parent is None or item["parent"] == parent)]
        if len(found) != 1:
            raise InstallerAcceptanceError(f"expected one SCM-owned process for {image.name}")
        return found[0]

    service = owned(root / "bin" / "plasma-manager-service.exe")
    console = owned(root / "bin" / "plasma-console-service.exe")
    owned(root / "host-runtime" / "node" / "node.exe", console["pid"])
    # Windows CPython venvs have a redirector; the real worker is its child.
    shim = owned(root / "manager-venv" / "Scripts" / "python.exe", service["pid"])
    return owned(root / "host-runtime" / "python" / "python.exe", shim["pid"])


def _assert_managed_mock_batch(node: Path, e2e: Path, release: Path) -> int:
    baseline = _assert_mock_not_running(release)
    print("Windows installed Control Station without Mock: " + json.dumps(
        {key: baseline[key] for key in ("processes", "working_set_bytes", "private_bytes")}), flush=True)
    _mock_fleet("start", until="running")
    identities = _managed_mock_identity()
    extras = {}
    if os.environ.get("GITHUB_ACTIONS") == "true":
        extras = _seed_mixed_registry_fixture()
        _assert_mock_not_running(release, registry=extras)
        _mock_fleet("start", until="running")
        if _managed_mock_identity(extra_registry=extras) != identities:
            raise InstallerAcceptanceError("mixed registry fixture changed installed Mock enrollment")
        print("Windows installer mixed commissioned HTTPS/offline registry fixture: READY", flush=True)
    cli = e2e / "node_modules" / "@playwright" / "test" / "cli.js"
    if not cli.is_file():
        raise InstallerAcceptanceError(f"pinned Browser acceptance dependency not prepared: {cli}")
    samples = [_runtime_memory_sample(release)]
    expected_roles = _shared_role_workers(release, samples[0]["role_process_candidates"])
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
    initial_manager = _direct_installed_manager(release, samples[0])
    settled_private_bytes = [initial_manager["private_bytes"]]
    batch_ids = []
    batch_count = 6
    sampler.start()
    try:
        # Keep one SCM generation alive across identical Browser workloads.
        # Include three more batches after the initial warm-up observations.
        for _ in range(batch_count):
            result = subprocess.run(
                [str(node), str(cli), "test", "--config=playwright.mock-cd.config.ts",
                 "installed-mock-batch.spec.ts", "--reporter=line"],
                cwd=e2e, env={**os.environ, "CI": "1", "MOCK_CD_WEB_URL": f"http://127.0.0.1:{CONSOLE_PORT}",
                              "PLASMA_INSTALLED_MOCK_FLEET": "8x8"},
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                errors="replace", check=False, timeout=660,
            )
            # Playwright emits Unicode even when a redirected Windows console uses cp1252.
            output_encoding = sys.stdout.encoding or "utf-8"
            print(result.stdout.rstrip().encode(output_encoding, "backslashreplace").decode(output_encoding), flush=True)
            proofs = re.findall(r"Installed Control Station Mock Batch: (\{[^\r\n]+\})", result.stdout)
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
                    or not all(job["safe_off"] is True and re.fullmatch(r"[0-9a-f]{64}", job["evidence_sha256"]) for job in jobs)):
                raise InstallerAcceptanceError("installed Windows Browser Batch proof did not cover all 64 Mock Sites")
            if proof["batch_id"] in batch_ids:
                raise InstallerAcceptanceError("repeated Browser Batch reused an earlier admission")
            batch_ids.append(proof["batch_id"])
            # Compare the same worker after the same cooldown, without a restart.
            time.sleep(5)
            settled = _runtime_memory_sample(release)
            samples.append(settled)
            worker = _direct_installed_manager(release, settled)
            if worker["pid"] != initial_manager["pid"]:
                raise InstallerAcceptanceError("Manager restarted between repeated Batch measurements")
            settled_private_bytes.append(worker["private_bytes"])
    finally:
        stopped.set()
        sampler.join(timeout=65)
        if len(settled_private_bytes) != batch_count + 1 or sampler.is_alive() or sample_errors:
            observed = samples.copy()
            print("Windows installed Mock 8x8 partial memory (NOT acceptance): " + json.dumps({
                "samples": len(observed), "idle_working_set_bytes": observed[0]["working_set_bytes"],
                "max_working_set_bytes": max(s["working_set_bytes"] for s in observed),
                "manager_pid": initial_manager["pid"], "completed_batch_ids": batch_ids,
                "manager_private_bytes_idle_then_after_each_batch": settled_private_bytes,
                "sampler_errors": sample_errors, "sampler_still_running": sampler.is_alive(),
            }), flush=True)
    if sampler.is_alive() or sample_errors or len(samples) < 2:
        raise InstallerAcceptanceError("installed runtime memory sampling did not complete")
    for sample in samples[1:]:
        _shared_role_workers(release, sample["role_process_candidates"])
    print("Windows installed Mock 8x8 memory (sampled cohort, not an OS peak): " + json.dumps({
        "samples": len(samples), "idle": samples[0],
        "max_working_set_bytes": max(s["working_set_bytes"] for s in samples),
        "max_private_bytes": max(s["private_bytes"] for s in samples),
        "working_set_peak_processes": max(samples, key=lambda s: s["working_set_bytes"])["process_memory"],
        "private_bytes_peak_processes": max(samples, key=lambda s: s["private_bytes"])["process_memory"],
        "max_processes": max(s["processes"] for s in samples),
        "batch_ids": batch_ids,
        "manager_pid": initial_manager["pid"],
        "manager_private_bytes_idle_then_after_each_batch": settled_private_bytes,
        "role_workers": expected_roles,
    }), flush=True)
    # Stop, start and a dead launcher all leave the same Manager running.
    _mock_fleet("stop")
    stopped_sample = _assert_mock_not_running(release, registry=extras)
    _mock_fleet("start", until="running")
    if _managed_mock_identity(extra_registry=extras) != identities:
        raise InstallerAcceptanceError("Mock stop/start changed enrollment identity or generation")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        victims = ",".join(str(int(item["pid"])) for item in _runtime_memory_sample(release)["role_process_candidates"])
        _powershell(f"Stop-Process -Id {victims} -Force -ErrorAction SilentlyContinue; exit 0")
        _mock_fleet(until="failed")
        if _direct_installed_manager(release, _runtime_memory_sample(release))["pid"] != initial_manager["pid"]:
            raise InstallerAcceptanceError("a dead Mock restarted the Manager")
        _mock_fleet("start", until="running")
        if _managed_mock_identity(extra_registry=extras) != identities:
            raise InstallerAcceptanceError("Mock recovery changed enrollment identity or generation")
    if _direct_installed_manager(release, stopped_sample)["pid"] != initial_manager["pid"]:
        raise InstallerAcceptanceError("stopping the Mock restarted the Manager")
    print("Windows Mock stop, start and dead launcher without a Manager restart: PASS", flush=True)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        # Fault only the identified worker in the disposable installed fixture.
        # Keep Console/SCM out of the action so Job Object closure is exercised.
        current = _runtime_memory_sample(release)
        if _direct_installed_manager(release, current)["pid"] != initial_manager["pid"]:
            raise InstallerAcceptanceError("Manager restarted before Job Object recovery check")
        identifiers = ",".join(str(int(item["pid"])) for item in current["role_process_candidates"])
        ended = _end_manager(release)
        _powershell(
            f"$roles=@({identifiers}); $until=(Get-Date).AddSeconds(15); "
            "while ((Get-Process -Id $roles -ErrorAction SilentlyContinue) "
            "-and (Get-Date) -lt $until) { Start-Sleep -Milliseconds 200 }; "
            "if (Get-Process -Id $roles -ErrorAction SilentlyContinue) "
            "{ throw 'Mock role survived Manager Job Object closure' }"
        )
        print("Windows abrupt Manager exit reaped the installed shared Mock roles: PASS", flush=True)
        _assert_manager_came_back(release, ended)
        print("Windows SCM restarted the Manager after an abnormal end: PASS", flush=True)
    _stop_services()
    if os.environ.get("GITHUB_ACTIONS") == "true":
        _reproduce_inherited_credential_acl(Path(os.environ["ProgramData"]) / "Plasma")
    _start_services()
    _assert_mock_not_running(release, registry=extras)
    _mock_fleet("start", until="running")
    if _managed_mock_identity(extra_registry=extras) != identities:
        raise InstallerAcceptanceError("Windows SCM restart changed Mock fleet enrollment identity or generation")
    for batch_id in batch_ids:
        status, batch = _request_json(
            f"http://127.0.0.1:{CONSOLE_PORT}/api/manager/programming/batches/{batch_id}")
        batch = batch.get("batch", batch)
        if (status != 200 or batch.get("batch_id") != batch_id or batch.get("outcome") != "PASS"
                or len(batch.get("units", [])) != 64):
            raise InstallerAcceptanceError("a 64-Site Browser Batch result did not survive SCM restart")
    print("Windows installer 8x8 authenticated Mock registration, Browser Batch and restart recovery: PASS", flush=True)
    return 18080


def _assert_managed_mock_uninstalled(release: Path, gateway_port: int) -> None:
    prefix = (str(release) + chr(92)).replace("'", "''")
    _powershell(
        f"$prefix='{prefix}'; "
        "$left=Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object "
        "{ $_.ExecutablePath -and $_.ExecutablePath.StartsWith($prefix, 'OrdinalIgnoreCase') }; "
        "if ($left) { throw ('Uninstall left installed runtime processes: ' + ($left.ProcessId -join ', ')) }; "
        "$hosts=@('127.0.0.1') + @(1..8 | ForEach-Object { '127.0.80.' + $_ }); "
        f"$listener=Get-NetTCPConnection -State Listen -ErrorAction Stop | Where-Object "
        f"{{ $_.LocalPort -in @({gateway_port},18081,18082) -and $_.LocalAddress -in $hosts }}; "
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


def _assert_restart_policy() -> None:
    policy = _run(["sc.exe", "qfailure", MANAGER_SERVICE]).stdout
    if (policy.count("RESTART") != 2 or policy.count("10000") != 2 or "86400" not in policy
            or "RESTART" in _run(["sc.exe", "qfailure", CONSOLE_SERVICE]).stdout):
        raise InstallerAcceptanceError(f"unexpected service recovery policy: {policy}")


def _end_manager(release: Path) -> int:
    """End the Manager worker as a crash would; returns its PID."""
    worker = _direct_installed_manager(release, _runtime_memory_sample(release))
    executable = str(worker["image"]).replace("'", "''")
    _powershell(f"$p=Get-Process -Id {int(worker['pid'])} -ErrorAction Stop; "
                f"if ($p.Path -ne '{executable}') {{ throw 'Manager worker identity changed' }}; "
                "Stop-Process -InputObject $p -Force -ErrorAction Stop")
    return int(worker["pid"])


def _assert_manager_came_back(release: Path, ended: int, deadline_s: float = 60) -> None:
    deadline = time.monotonic() + deadline_s
    while True:
        try:
            if _direct_installed_manager(release, _runtime_memory_sample(release))["pid"] != ended:
                break
        except InstallerAcceptanceError:
            pass  # between the end and the restart there is no such process
        if time.monotonic() > deadline:
            raise InstallerAcceptanceError("SCM did not restart the Manager after an abnormal end")
        time.sleep(0.5)
    _wait_service(MANAGER_SERVICE, "Running")
    _wait_manager()
    _wait_console()


def _assert_stays_stopped(seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        state = _service_state(MANAGER_SERVICE)
        if state != "Stopped":
            raise InstallerAcceptanceError(f"Manager service must stay stopped: {state}")
        time.sleep(1)


def _assert_bounded_restart(release: Path, aliases: Sequence[str]) -> None:
    """The second and third abnormal end of this installation (#1868).

    The second one hits a running Batch: afterwards nothing is sent again and no
    Site turns into a PASS without its own finished Run. The third one stays down.
    """
    api = f"http://127.0.0.1:{CONSOLE_PORT}/api/manager/programming"

    def call(path: str, payload: dict[str, object] | None = None) -> dict:
        status, answer = _request_json(api + path, timeout=30, **(
            {} if payload is None else {"method": "POST", "payload": payload}))
        if status not in (200, 201, 202):
            raise InstallerAcceptanceError(f"{path} returned {status}: {answer}")
        return answer

    def attempts(batch: dict) -> dict:
        return {(unit["ppu_alias"], unit["site_id"]): [item.get("run_id") for item in unit["attempts"]]
                for unit in batch["units"]}

    # The Console asks which PPU a start is for; the Manager does not.
    start_id = call(f"/starts?ppu_alias={quote(aliases[0])}", {"kind": "batch"})["start"]["start_id"]
    image = bytes(range(256)) * 64
    batch_id = call("/batches", {
        "start_id": start_id, "icpn": "STM32F103C8T6", "operations": ["erase", "program", "verify"],
        "targets": [{"ppu_alias": alias, "site_ids": list(range(1, 9))} for alias in aliases],
        "image_base64": base64.b64encode(image).decode("ascii"), "image_filename": "restart.bin",
    })["batch"]["batch_id"]
    deadline = time.monotonic() + 180
    while True:
        batch = call(f"/batches/{batch_id}")["batch"]
        if batch["outcome"] is not None or time.monotonic() > deadline:
            raise InstallerAcceptanceError(f"no running Batch to interrupt: {batch['outcome']}")
        if any(run_id for runs in attempts(batch).values() for run_id in runs):
            break
        time.sleep(0.05)
    _assert_manager_came_back(release, _end_manager(release))
    after = call(f"/batches/{batch_id}")["batch"]
    outcomes = {unit["outcome"] for unit in after["units"]}
    if "OUTCOME_UNKNOWN" not in outcomes or not outcomes <= {"PASS", "BLOCKED", "OUTCOME_UNKNOWN"}:
        raise InstallerAcceptanceError(f"interrupted Batch has unexpected Site results: {outcomes}")
    if any(len(runs) > 1 for runs in attempts(after).values()):
        raise InstallerAcceptanceError("interrupted Batch started a second attempt")
    _mock_fleet("start", until="running")  # now a Job could be sent again
    time.sleep(20)
    later = call(f"/batches/{batch_id}")["batch"]
    if attempts(later) != attempts(after):
        raise InstallerAcceptanceError("the restarted Manager sent work of the old Batch again")
    print("Windows Manager restarted during a Batch, nothing sent again: PASS " + json.dumps({
        name: [unit["outcome"] for unit in after["units"]].count(name) for name in sorted(outcomes)}), flush=True)
    _end_manager(release)
    _wait_service(MANAGER_SERVICE, "Stopped")
    _assert_stays_stopped(30)
    print("Windows Manager stays stopped after the third abnormal end: PASS", flush=True)
    _start_services()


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

    _run([str(python), "-I", "-B", "-c", "import sys; assert sys.version_info >= (3, 11)"])
    _run([str(node), "-e",
          "const [a,b] = process.versions.node.split('.').map(Number); "
          "if (a < 22 || (a === 22 && b < 13)) process.exit(1)"])
    return python, node


def _host_runtimes() -> dict[str, str]:
    """The Python and Node.js that this computer already had, and its machine PATH."""
    found = {}
    for name in ("python.exe", "node.exe"):
        path = shutil.which(name)
        if path is None:
            raise InstallerAcceptanceError(f"this check needs a {name} of the computer itself")
        with open(path, "rb") as stream:
            found[path] = hashlib.file_digest(stream, "sha256").hexdigest()
        found[path + " version"] = _run([path, "--version"]).stdout.strip()
    for name in ("Path", "PYTHONPATH", "PYTHONHOME", "NODE_OPTIONS", "NODE_PATH"):
        found["machine " + name] = _powershell(f"[Environment]::GetEnvironmentVariable('{name}', 'Machine')").stdout.strip()
    return found


def _assert_customer_environment_is_ignored(release: Path) -> None:
    """Start both services with settings that would break a Node.js or Python that reads them."""
    hostile = r"'NODE_OPTIONS=--require=C:\plasma-missing\customer.cjs','NODE_PATH=C:\plasma-missing','PYTHONHOME=C:\plasma-missing','PYTHONPATH=C:\plasma-missing'"
    names = (MANAGER_SERVICE, CONSOLE_SERVICE)
    service = release / "bin" / "plasma-console-service.xml"
    original = service.read_text(encoding="utf-8")
    key = r"HKLM:\SYSTEM\CurrentControlSet\Services" + "\\"
    _stop_services()
    try:
        for name in names:
            _powershell(f"New-ItemProperty -Path '{key}{name}' -Name Environment -PropertyType MultiString -Value @({hostile}) -ErrorAction Stop")
        _start_services()
        _assert_console_static_assets()
        # Control: without the two lines of the product the same settings stop the Console.
        _stop_services()
        service.write_text(re.sub(r'(?m)^.*name="NODE_(OPTIONS|PATH)".*\n', "", original), encoding="utf-8")
        _powershell(f"Start-Service -Name '{CONSOLE_SERVICE}'", check=False)
        try:
            _wait_console(10)
        except InstallerAcceptanceError:
            pass
        else:
            raise InstallerAcceptanceError("the settings of the computer do not reach the service: this check proves nothing")
    finally:
        _stop_services()
        service.write_text(original, encoding="utf-8")
        for name in names:
            _powershell(f"Remove-ItemProperty -Path '{key}{name}' -Name Environment -ErrorAction SilentlyContinue", check=False)
    _start_services()
    print("Windows installer ignores the Python and Node.js settings of the computer: PASS", flush=True)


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


def _create_inherited_acl_fixture_directory(
        path: Path, service_sid: str, *, users_write: bool = False, foreign_full_control: bool = False) -> None:
    """Create a disposable directory with exactly the requested inherited ACL.

    Use the same native CreateDirectoryW security-attributes mechanism as the
    existing qualified private-directory primitive, not a shell or .NET
    overload. Verify the actual directory DACL, not just the input SDDL.
    """
    import ctypes as c
    from ctypes import wintypes as w
    from plasma_core.windows_state import _allowed_aces

    if path.exists() or path.is_symlink() or not re.fullmatch(r"S-1-[0-9]+(?:-[0-9]+)+", service_sid):
        raise InstallerAcceptanceError("ACL fixture requires a new directory and a valid service SID")
    path.parent.mkdir(parents=True, exist_ok=True)
    users_mask = 0x1301BF if users_write else 0x1200A9
    expected = {(service_sid, 3, 0x1F01FF), ("S-1-5-32-544", 3, 0x1F01FF),
                ("S-1-5-32-545", 3, users_mask)}
    sddl = (f"D:P(A;OICI;FA;;;{service_sid})(A;OICI;FA;;;BA)"
            f"(A;OICI;0x{users_mask:x};;;BU)")
    if foreign_full_control:
        expected.add(("S-1-1-0", 3, 0x1F01FF))
        sddl += "(A;OICI;FA;;;WD)"

    class SecurityAttributes(c.Structure):
        _fields_ = [("nLength", w.DWORD), ("lpSecurityDescriptor", c.c_void_p),
                    ("bInheritHandle", w.BOOL)]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    security = c.WinDLL("advapi32", use_last_error=True)
    convert = security.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [w.LPCWSTR, w.DWORD, c.POINTER(c.c_void_p), c.POINTER(w.DWORD)]
    convert.restype = w.BOOL
    create = kernel.CreateDirectoryW
    create.argtypes = [w.LPCWSTR, c.POINTER(SecurityAttributes)]
    create.restype = w.BOOL
    free = kernel.LocalFree
    free.argtypes, free.restype = [c.c_void_p], c.c_void_p
    descriptor = c.c_void_p()
    if not convert(sddl, 1, c.byref(descriptor), None):
        raise InstallerAcceptanceError(f"fixture SDDL conversion failed: WinError {c.get_last_error()}")
    try:
        attrs = SecurityAttributes(c.sizeof(SecurityAttributes), descriptor, False)
        if not create(str(path), c.byref(attrs)):
            raise InstallerAcceptanceError(f"fixture CreateDirectoryW failed: WinError {c.get_last_error()}")
    finally:
        free(descriptor)

    actual, acl = c.c_void_p(), c.c_void_p()
    query = security.GetNamedSecurityInfoW
    query.argtypes = [w.LPCWSTR, c.c_int, w.DWORD, c.c_void_p, c.c_void_p,
                      c.POINTER(c.c_void_p), c.c_void_p, c.POINTER(c.c_void_p)]
    query.restype = w.DWORD
    # SE_FILE_OBJECT, DACL_SECURITY_INFORMATION.
    error = query(str(path), 1, 4, None, None, c.byref(acl), None, c.byref(actual))
    if error:
        raise InstallerAcceptanceError(f"fixture GetNamedSecurityInfoW failed: WinError {error}")
    try:
        control, revision = w.WORD(), w.DWORD()
        get_control = security.GetSecurityDescriptorControl
        get_control.argtypes = [c.c_void_p, c.POINTER(w.WORD), c.POINTER(w.DWORD)]
        get_control.restype = w.BOOL
        if not get_control(actual, c.byref(control), c.byref(revision)):
            raise InstallerAcceptanceError(f"fixture descriptor control query failed: WinError {c.get_last_error()}")
        entries = _allowed_aces(acl)
        if not control.value & 0x1000 or len(entries) != len(expected) or set(entries) != expected:
            # Report only counts and flags, never the runner's account SID.
            raise InstallerAcceptanceError(
                f"fixture DACL mismatch: protected={bool(control.value & 0x1000)}, "
                f"expected={len(expected)}, actual={len(entries)}, "
                f"flags/masks={[(flags, hex(mask)) for _, flags, mask in entries]}")
    finally:
        free(actual)


def _seed_inherited_credential_fixture(program_data: Path) -> None:
    """Prepare the known previous ProgramData directory ACL, with no credentials."""
    if os.environ.get("GITHUB_ACTIONS") != "true" or program_data.exists():
        raise InstallerAcceptanceError("credential ACL fixture requires a clean disposable CI host")
    _create_inherited_acl_fixture_directory(program_data / "state", "S-1-5-18")


def _reproduce_inherited_credential_acl(program_data: Path) -> None:
    """On the stopped disposable CI install only, reproduce the user's old ACL.

    The credentials belong only to this CI Mock fleet. Do not read or log them.
    The service must retain all eight authenticated enrollments and the Batch.
    """
    if os.environ.get("GITHUB_ACTIONS") != "true" or any(
            _service_state(name) != "Stopped" for name in (MANAGER_SERVICE, CONSOLE_SERVICE)):
        raise InstallerAcceptanceError("credential ACL fixture requires stopped disposable CI services")
    credential = program_data / "state" / "bootstrap-credentials.json"
    if not credential.is_file() or credential.is_symlink():
        raise InstallerAcceptanceError("native Mock credential fixture missing or linked")
    system32 = Path(os.environ["SystemRoot"]) / "System32"
    # Only this synthetic file's owner and DACL, never operator state.
    _run([str(system32 / "takeown.exe"), "/f", str(credential), "/a"])
    _run([str(system32 / "icacls.exe"), str(credential), "/reset"])
    print("Windows stopped CI Mock fleet credential inherited ACL fixture prepared", flush=True)


def run_acceptance(msi: Path, *, mock_browser_tests: Path | None = None) -> None:
    if sys.platform != "win32":
        raise InstallerAcceptanceError("Windows installer acceptance requires Windows")
    msi = msi.resolve()
    if not msi.is_file():
        raise InstallerAcceptanceError(f"MSI does not exist: {msi}")

    program_files = Path(os.environ["ProgramFiles"])
    program_data = Path(os.environ["ProgramData"]) / "Plasma"
    if mock_browser_tests is not None and os.environ.get("GITHUB_ACTIONS") == "true":
        _seed_inherited_credential_fixture(program_data)
    host_runtimes = _host_runtimes()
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
        release / "THIRD_PARTY_LICENSES" / "WinSW.txt",
        release / "THIRD_PARTY_LICENSES" / "Python-components.txt", program_data / "config" / "manager.yaml",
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
    _assert_restart_policy()
    _wait_manager()
    _wait_console()
    _assert_os_offline(release)
    _assert_console_static_assets()
    _assert_clean_install_managed_routing()
    _assert_packaged_mock(venv_python)
    gateway_port = (_assert_managed_mock_batch(bundled_node, mock_browser_tests.resolve(), release)
                    if mock_browser_tests is not None else None)
    if mock_browser_tests is not None and os.environ.get("GITHUB_ACTIONS") == "true":
        # The startup diagnostic is nonsecret and confirms that the fixture
        # reached the native repair boundary, rather than merely disappearing.
        marker = "Windows existing Bootstrap credential DACL restricted"
        if not any(marker in log.read_text(encoding="utf-8", errors="replace")
                   for log in (program_data / "logs").glob("plasma-manager-service.out*")):
            raise InstallerAcceptanceError("installed service did not report inherited credential ACL repair")
        print("Windows installed service inherited credential ACL repair: PASS", flush=True)
        # After the check above: WinSW keeps the output of the last two starts only.
        _assert_bounded_restart(release, [f"mock-ppu-{number:02d}" for number in range(1, 9)])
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
    _assert_stays_stopped(20)  # longer than the restart delay
    _start_services()
    _assert_console_static_assets()
    print("Windows installer SCM stop/start: PASS", flush=True)

    _assert_customer_environment_is_ignored(release)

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
    if _host_runtimes() != host_runtimes:
        raise InstallerAcceptanceError("the computer's own Python, Node.js or machine PATH changed")
    print("Windows installer leaves the computer's own Python and Node.js unchanged: PASS", flush=True)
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
    _assert_restart_policy()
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
                        log = path.read_text(encoding="utf-8", errors="replace")
                        # Preserve early nonsecret worker diagnostics even if
                        # hundreds of authenticated status polls fill the tail.
                        if directory == "mock-logs" and path.name.endswith("-bootstrap.log"):
                            markers = ("plasma-bootstrap deployment worker failed:",
                                       "plasma-bootstrap deployment worker recovery publication failed:",
                                       "plasma-bootstrap journal replace contention:")
                            diagnostics = [line for line in log.splitlines()
                                           if line.startswith(markers)]
                            if diagnostics:
                                print("--- Bootstrap worker/journal diagnostics ---", file=sys.stderr)
                                print("\n".join(diagnostics[-30:]), file=sys.stderr)
                        if directory == "mock-logs" and path.name.endswith(("-gateway.log", "-runtime.log")):
                            # Keep slow boundary timings even if shutdown noise fills the tail.
                            timings = [line for line in log.splitlines()
                                       if "windows_mock_slow_status" in line
                                       or line.startswith("windows_mock_runtime_slow_status ")]
                            if timings:
                                print("\n".join(timings[-40:]), file=sys.stderr)
                        print(log[-12000:], file=sys.stderr)
        return 2
    print("Windows Control Station Installer Pilot: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
