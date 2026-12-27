#!/usr/bin/env python3
from __future__ import annotations

import base64
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import yaml

ROOT = Path(__file__).resolve().parents[2]
PYTHON_DIR = ROOT / "software" / "python"
MANAGER_SRC = ROOT / "controller" / "manager" / "src"
STORAGE_SRC = ROOT / "controller" / "storage" / "src"
MOCK_SRC = ROOT / "software" / "mock" / "src"
WEB_DIR = ROOT / "controller" / "web"
ARTIFACT_DIR = Path(os.environ.get("MOCK_CD_ARTIFACT_DIR", ROOT / "artifacts" / "mock-cd"))
LOG_DIR = ARTIFACT_DIR / "logs"

PPU_RUNTIME_TOOL = ROOT / "scripts" / "ppu-runtime.py"

# One loopback address per Mock PPU: the Manager reaches a PPU Bootstrap at
# the fixed ``<gateway host>:18081`` (plasma_manager.bootstrap), exactly as on
# a Z2, so two PPUs cannot share one host.
PPUS = (
    {"name": "ppu-a", "ppu_id": "mock-ppu-a", "sites": 8, "host": "127.0.0.1",
     "server_port": 19901, "gateway_port": 19801},
    {"name": "ppu-b", "ppu_id": "mock-ppu-b", "sites": 4, "host": "127.0.0.2",
     "server_port": 19902, "gateway_port": 19802},
)
MANAGER_PORT = 19880
WEB_PORT = 15173
BOOTSTRAP_PORT = 18081

sys.path[:0] = [str(PYTHON_DIR), str(MANAGER_SRC), str(STORAGE_SRC), str(MOCK_SRC)]
from plasma_server import mock_ppu  # noqa: E402  the product Mock PPU launcher

# The built-in Mock Programming Route (data/opf/programming-routes).
MOCK_ROUTE_ICPN = mock_ppu.ROUTE_ICPN
MOCK_FLASH_BASE = mock_ppu.FLASH_BASE
MOCK_FLASH_SIZE = mock_ppu.FLASH_SIZE
MOCK_ERASE_GRANULARITY = mock_ppu.ERASE_GRANULARITY
PRODUCTION_ROUTES = ROOT / "data" / "opf" / "programming-routes"


class MockCDError(RuntimeError):
    pass


def log(message: str) -> None:
    print(f"[mock-cd] {message}", flush=True)


def http_json(url: str, *, host: str | None = None, timeout: float = 3.0) -> dict[str, Any]:
    headers = {"Accept": "application/json"}
    if host:
        headers["Host"] = host
    request = Request(url, headers=headers)
    with urlopen(request, timeout=timeout) as response:
        payload = json.load(response)
    if not isinstance(payload, dict):
        raise MockCDError(f"{url} did not return a JSON object")
    return payload


def wait_json(
    url: str,
    predicate: Callable[[dict[str, Any]], bool],
    *,
    host: str | None = None,
    timeout_s: float = 30.0,
    label: str,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last_error: Exception | None = None
    last_payload: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        try:
            last_payload = http_json(url, host=host)
            if predicate(last_payload):
                log(f"PASS {label}")
                return last_payload
        except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, MockCDError) as exc:
            last_error = exc
        time.sleep(0.2)
    detail = f"last_error={last_error}" if last_error else f"last_payload={last_payload!r}"
    raise MockCDError(f"timeout waiting for {label}: {detail}")


def gateway_url(item: dict[str, Any]) -> str:
    return f"http://{item['host']}:{item['gateway_port']}"


def write_manager_config(path: Path, work: Path) -> None:
    (work / "manager-state").mkdir(parents=True, exist_ok=True)
    payload = {
        "manager": {
            "host": "127.0.0.1",
            "port": MANAGER_PORT,
            # Eight concurrent Mock Sites can briefly saturate the CI host.
            "request_timeout_s": 5.0,
            "poll_interval_s": 0.2,
            "observation_db_path": str((work / "manager-observations.sqlite3").resolve()),
            # Persisted registry: configured PPUs are commissioned, and the
            # Bootstrap credentials / Batch journals live next to it.
            "registry_state_path": str((work / "manager-state" / "registry.json").resolve()),
        },
        # No seeded PPUs: each Mock PPU launcher registers, commissions and
        # enrolls itself through the Manager's own routes (product path).
        "ppus": [],
    }
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")


def start_process(
    name: str,
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
) -> subprocess.Popen[str]:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handle = (LOG_DIR / f"{name}.log").open("w", encoding="utf-8")
    merged_env = os.environ.copy()
    merged_env["PYTHONUNBUFFERED"] = "1"
    if env:
        merged_env.update(env)
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=merged_env,
        stdout=handle,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    process._mock_cd_log_handle = handle  # type: ignore[attr-defined]
    log(f"started {name}: pid={process.pid}")
    return process


def stop_processes(processes: list[tuple[str, subprocess.Popen[str]]]) -> None:
    for _, process in reversed(processes):
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    deadline = time.monotonic() + 5.0
    for _, process in reversed(processes):
        while process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        handle = getattr(process, "_mock_cd_log_handle", None)
        if handle is not None and not handle.closed:
            handle.close()


def assert_processes_alive(processes: list[tuple[str, subprocess.Popen[str]]]) -> None:
    failed = [(name, process.returncode) for name, process in processes if process.poll() is not None]
    if failed:
        raise MockCDError(f"process exited before acceptance completed: {failed}")


def manager_is_current(payload: dict[str, Any]) -> bool:
    summary = payload.get("summary")
    ppus = payload.get("ppus")
    if not isinstance(summary, dict) or not isinstance(ppus, list):
        return False
    states = [
        item.get("observation", {}).get("state")
        for item in ppus
        if isinstance(item, dict) and isinstance(item.get("observation"), dict)
    ]
    return (
        summary.get("configured_ppus") == 2
        and summary.get("reachable_ppus") == 2
        and summary.get("ready_ppus") == 2
        and summary.get("known_ppus") == 2
        and summary.get("stale_ppus") == 0
        and summary.get("unknown_ppus") == 0
        and summary.get("reported_sites") == 12
        and summary.get("enabled_sites") == 12
        and states == ["current", "current"]
    )


def validate_manager_fleet(payload: dict[str, Any]) -> None:
    if payload.get("ok") is not True or not manager_is_current(payload):
        raise MockCDError("Manager fleet does not satisfy current two-PPU/12-Site contract")
    store = payload.get("observation_store")
    if not isinstance(store, dict) or store.get("mode") != "sqlite" or store.get("healthy") is not True:
        raise MockCDError("Manager SQLite observation store is not healthy")


def walk_forbidden(value: Any, forbidden: set[str]) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if key in forbidden:
                raise MockCDError(f"browser Fleet payload exposes forbidden key: {key}")
            walk_forbidden(child, forbidden)
    elif isinstance(value, list):
        for child in value:
            walk_forbidden(child, forbidden)


def validate_web_fleet(payload: dict[str, Any]) -> None:
    if payload.get("ok") is not True or payload.get("contract_version") != "1":
        raise MockCDError("Web Fleet BFF did not return contract v1 success")
    summary = payload.get("summary")
    ppus = payload.get("ppus")
    if not isinstance(summary, dict) or not isinstance(ppus, list):
        raise MockCDError("Web Fleet BFF payload shape is incomplete")
    expected = {
        "configured_ppus": 2,
        "reachable_ppus": 2,
        "ready_ppus": 2,
        "current_ppus": 2,
        "stale_ppus": 0,
        "unknown_ppus": 0,
        "reported_sites": 12,
        "enabled_sites": 12,
    }
    for key, value in expected.items():
        if summary.get(key) != value:
            raise MockCDError(f"Web Fleet {key}={summary.get(key)!r}; expected {value}")
    walk_forbidden(payload, {"endpoint", "errors", "last_refresh_error", "observation_db_path"})
    for ppu in ppus:
        if not isinstance(ppu, dict):
            raise MockCDError("invalid PPU entry in Web Fleet payload")
        observation = ppu.get("observation")
        capacity = ppu.get("current_capacity")
        if not isinstance(observation, dict) or not isinstance(capacity, dict):
            raise MockCDError("Web Fleet PPU observation/capacity missing")
        if observation.get("state") != "current":
            raise MockCDError("baseline Mock CD expects current PPU observations")
        if capacity.get("site_count") not in {8, 4}:
            raise MockCDError("unexpected current Site capacity")


def assert_local_routes() -> None:
    for path, marker in (
        ("/", "Choose a Demo"),
        ("/demo", "Choose a Demo"),
        ("/engineering", "EMode"),
        ("/fleet", "PMODE · FACTORY CONSOLE"),
    ):
        request = Request(f"http://127.0.0.1:{WEB_PORT}{path}")
        with urlopen(request, timeout=3) as response_obj:
            if int(response_obj.status) != 200:
                raise MockCDError(f"{path} returned HTTP {response_obj.status}")
            html = response_obj.read().decode("utf-8", errors="replace")
        if marker not in html:
            raise MockCDError(f"{path} missing expected marker: {marker}")
        if "SITE MATRIX" in html or "PPU CONTROL" in html:
            raise MockCDError(f"{path} still exposes the retired Single PPU Programming UI")
        log(f"PASS same-origin route {path}")

    request = Request(f"http://127.0.0.1:{WEB_PORT}/ppu")
    with urlopen(request, timeout=3) as response_obj:
        if int(response_obj.status) != 200:
            raise MockCDError(f"/ppu compatibility route returned HTTP {response_obj.status}")
        final_url = response_obj.geturl()
        html = response_obj.read().decode("utf-8", errors="replace")
    if not final_url.endswith("/engineering"):
        raise MockCDError(f"/ppu did not redirect to /engineering: final_url={final_url}")
    if "SITE MATRIX" in html or "PPU CONTROL" in html:
        raise MockCDError("/ppu compatibility route still exposes the retired Single PPU Programming UI")
    log("PASS same-origin route /ppu -> /engineering")


def dump_failure_logs() -> None:
    for log_path in sorted(LOG_DIR.glob("*.log")):
        print(f"\n===== {log_path.name} =====", file=sys.stderr)
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            print("\n".join(lines[-120:]), file=sys.stderr)
        except OSError as exc:
            print(f"cannot read log: {exc}", file=sys.stderr)


# --------------------------------------------------------------------------
# Managed Mock PPUs (U10): the production Manager Programming Engine runs on
# the Mock PPUs. Each Mock PPU is the existing Mock Runtime + the REAL PPU
# Bootstrap service (B1/B2/B3, enrollment, G13 admission) + the REAL Phase 3
# Gateway. Nothing here is a Mock engine: this is fixture provisioning only.


def control_plane(work: Path) -> Path:
    """Stage the flat installed control-plane layout from ps/ once per run (RAO M2-01)."""
    plane = work / "ppu-control-plane"
    if not (plane / "control-plane-manifest.json").is_file():
        subprocess.run([sys.executable, str(PPU_RUNTIME_TOOL), "control-plane",
                        "--repo-root", str(ROOT), "--output-dir", str(plane)],
                       check=True, stdout=subprocess.DEVNULL)
    return plane


def ppu_spec(work: Path, item: dict[str, Any], gateway_args: list[str] | None = None) -> Any:
    return mock_ppu.MockPPUSpec(
        root=work / str(item["name"]), control_plane=control_plane(work), alias=str(item["name"]),
        ppu_id=str(item["ppu_id"]), sites=int(item["sites"]), host=str(item["host"]),
        gateway_port=int(item["gateway_port"]), server_port=int(item["server_port"]),
        gateway_args=tuple(gateway_args or ()))


def serve_command(spec: Any) -> list[str]:
    """The product launcher, exactly as plasma-mock-ppu.service runs it."""
    command = [
        sys.executable, "-m", "plasma_server.mock_ppu", "serve",
        "--root", str(spec.root), "--control-plane", str(spec.control_plane),
        "--alias", spec.alias, "--ppu-id", spec.device_id, "--sites", str(spec.sites),
        "--host", spec.host, "--gateway-port", str(spec.gateway_port),
        "--server-port", str(spec.server_port),
        "--manager-url", f"http://127.0.0.1:{MANAGER_PORT}",
        "--log-dir", str(LOG_DIR),
    ]
    for arg in spec.gateway_args:
        command.append(f"--gateway-arg={arg}")
    return command


def http_post_json(url: str, body: dict[str, Any], *, timeout: float = 30.0) -> tuple[int, dict[str, Any]]:
    raw = json.dumps(body).encode("utf-8")
    request = Request(url, data=raw, method="POST",
                      headers={"Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urlopen(request, timeout=timeout) as response:
            return int(response.status), json.load(response)
    except HTTPError as exc:
        try:
            payload = json.loads(exc.read() or b"{}")
        except ValueError:
            payload = {}
        return int(exc.code), payload if isinstance(payload, dict) else {}


def http_bytes(url: str, *, timeout: float = 30.0) -> tuple[bytes, dict[str, str]]:
    with urlopen(Request(url), timeout=timeout) as response:
        return response.read(), dict(response.headers)


def start_managed_ppus(work: Path, processes: list[tuple[str, subprocess.Popen[str]]], *,
                       gateway_extra: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """One product Mock PPU launcher per Mock PPU (Runtime -> Bootstrap ->
    Gateway, then Manager registration + ticket enrollment)."""
    specs = {str(item["name"]): ppu_spec(work, item, (gateway_extra or {}).get(str(item["name"])))
             for item in PPUS}
    for name, spec in specs.items():
        processes.append((f"{name}-ppu", start_process(f"{name}-ppu", serve_command(spec),
                                                       cwd=PYTHON_DIR)))
        # One at a time, so the Registry (and every Console list) keeps the
        # PPUS order instead of whichever launcher registered first.
        wait_json(f"http://127.0.0.1:{MANAGER_PORT}/api/registry",
                  lambda value, alias=name: any(p.get("alias") == alias for p in value.get("ppus") or []),
                  label=f"{name} registered", timeout_s=60.0)
    for item in PPUS:
        wait_json(
            f"{gateway_url(item)}/api/health/ready",
            lambda value: value.get("ok") is True and value.get("execution") == "ready",
            label=f"{item['name']} gateway ready", timeout_s=60.0,
        )
    return specs


def manager_command(manager_config: Path) -> list[str]:
    # bootstrap_server composes the current Manager handler (Fleet, relay,
    # registry) with the Bootstrap and Programming Batch routes.
    return [sys.executable, "-m", "plasma_manager.asgi", "--config", str(manager_config)]


def manager_env() -> dict[str, str]:
    # The committed production Routes root: the Physical Route and the
    # built-in Mock Route side by side, resolved per Batch PPU class.
    roots = [str(PYTHON_DIR), str(MANAGER_SRC), str(STORAGE_SRC), str(MOCK_SRC)]
    if os.environ.get("PYTHONPATH"):
        roots.append(os.environ["PYTHONPATH"])
    return {"PLASMA_PROGRAMMING_ROUTES_ROOT": str(PRODUCTION_ROUTES),
            "PYTHONPATH": os.pathsep.join(roots)}


def wait_enrolled(specs: dict[str, Any], processes: list[tuple[str, subprocess.Popen[str]]],
                  timeout_s: float = 60.0) -> dict[str, Any]:
    """Each launcher registered and enrolled its Mock PPU (credential proven)."""
    manager = f"http://127.0.0.1:{MANAGER_PORT}"
    statuses: dict[str, Any] = {}
    for name, spec in specs.items():
        deadline = time.monotonic() + timeout_s
        while True:
            assert_processes_alive(processes)
            pairing = mock_ppu.enrollment_state(spec, manager)
            if (pairing.get("paired") and pairing.get("device_authenticated")
                    and pairing.get("ppu_class") == "mock"
                    and not spec.paths()["ticket"].exists()):
                break
            if time.monotonic() > deadline:
                raise MockCDError(f"{name} was not enrolled as a Mock PPU by its launcher: {pairing}")
            time.sleep(0.25)
        statuses[name] = http_json(f"{manager}/api/registry/{name}/bootstrap", timeout=10.0)
        log(f"PASS {name} registered + enrolled by the product launcher (class mock)")
    return statuses


def assert_mock_route_listed() -> dict[str, Any]:
    payload = http_json(
        f"http://127.0.0.1:{MANAGER_PORT}/api/registry/{PPUS[0]['name']}/bootstrap/programming/routes")
    routes = payload.get("routes")
    if not isinstance(routes, list) or len(routes) != 1:
        raise MockCDError(f"Manager Programming Routes are not the one Mock Route: {payload}")
    route = routes[0]
    if route.get("icpn") != MOCK_ROUTE_ICPN or route.get("site_interface") != "mock":
        raise MockCDError(f"unexpected Mock Route summary: {route}")
    log("PASS Manager lists the Mock Programming Route")
    return route


# -- the managed programming scenario (no browser) --------------------------

BATCH_TIMEOUT_S = 180.0


def mock_image(size: int, seed: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < size:
        out.extend(hashlib.sha256(f"{seed}:{counter}".encode()).digest())
        counter += 1
    return bytes(out[:size])


def run_manager_batch(body: dict[str, Any], *, label: str) -> dict[str, Any]:
    manager = f"http://127.0.0.1:{MANAGER_PORT}"
    status, issued = http_post_json(f"{manager}/api/programming/starts", {"kind": "batch"})
    start = issued.get("start") if isinstance(issued.get("start"), dict) else {}
    if status != 200 or type(start.get("start_id")) is not str:
        raise MockCDError(f"{label}: start_id not issued: HTTP {status} {issued}")
    status, accepted = http_post_json(f"{manager}/api/programming/batches",
                                      {**body, "start_id": start["start_id"]}, timeout=120.0)
    batch = accepted.get("batch") if isinstance(accepted.get("batch"), dict) else {}
    if status != 202 or type(batch.get("batch_id")) is not str:
        raise MockCDError(f"{label}: Batch not accepted: HTTP {status} {accepted}")
    deadline = time.monotonic() + BATCH_TIMEOUT_S
    while time.monotonic() < deadline:
        current = http_json(f"{manager}/api/programming/batches/{batch['batch_id']}",
                            timeout=10.0).get("batch")
        if isinstance(current, dict) and current.get("state") == "finished":
            if current.get("outcome") != "PASS":
                raise MockCDError(f"{label}: Batch outcome {current.get('outcome')} "
                                  f"reason={current.get('reason')}: {json.dumps(current)[:4000]}")
            for unit in current.get("units") or []:
                if unit.get("outcome") != "PASS":
                    raise MockCDError(f"{label}: unit {unit.get('ppu_alias')}/"
                                      f"{unit.get('site_id')} {unit.get('outcome')}")
            log(f"PASS {label} (batch {current['batch_id']})")
            return current
        time.sleep(0.25)
    raise MockCDError(f"{label}: Batch did not finish within {BATCH_TIMEOUT_S}s")


def activation_kind(batch: dict[str, Any], alias: str) -> str:
    """B1/B2/B3 activation, or a reuse of the PPU's VERIFIED Active Set."""
    record = (batch.get("resource_activation") or {}).get(alias)
    if not isinstance(record, dict):
        return "REUSED"
    if record.get("result") != "PASS":
        raise MockCDError(f"{alias} Resource activation {record}")
    steps = {step.get("step") for step in record.get("steps") or []}
    return "ACTIVATED" if steps else "REUSED"


def reservation_state(item: dict[str, Any]) -> Any:
    status = http_json(f"{gateway_url(item)}/api/status", timeout=10.0)
    ppu = status.get("ppu") if isinstance(status.get("ppu"), dict) else {}
    reservation = ppu.get("resource_reservation")
    return reservation.get("state") if isinstance(reservation, dict) else reservation


def unit_run_id(batch: dict[str, Any], alias: str, site_id: int) -> str:
    for unit in batch.get("units") or []:
        if unit.get("ppu_alias") == alias and unit.get("site_id") == site_id:
            for attempt in reversed(unit.get("attempts") or []):
                if type(attempt.get("run_id")) is str:
                    return attempt["run_id"]
            if type(unit.get("run_id")) is str:
                return unit["run_id"]
    raise MockCDError(f"no run_id for {alias}/{site_id}: {json.dumps(batch)[:2000]}")


def assert_site_interface_boundary(route: dict[str, Any]) -> dict[str, str]:
    """D1: a Mock Route never qualifies on a physical Site and vice versa."""
    sys.path.insert(0, str(PYTHON_DIR))
    from plasma_manager.programming import BundleProgrammingWorkflow, _StepFailure
    from plasma_opf import bundle_v3

    item = PPUS[0]
    live = lambda _client, path: http_json(f"{gateway_url(item)}{path}", timeout=10.0)  # noqa: E731

    def readiness(site_interface: str, get: Callable[[Any, str], Any]) -> str:
        workflow = SimpleNamespace(_gateway_get=get,
                                   _site_ready=partial(BundleProgrammingWorkflow._site_ready, None),
                                   _batch_session=lambda alias, owner: None,
                                   monotonic=time.monotonic)
        try:
            BundleProgrammingWorkflow._readiness_checked(workflow, None, 1, site_interface,
                                                         None, None)
        except _StepFailure as exc:
            return str(exc.args[0])
        return "READY"

    def as_physical(client: Any, path: str) -> Any:
        payload = live(client, path)
        for site in payload.get("sites") or []:
            site["interface"] = "openocd"
        return payload

    physical = next(r for r in bundle_v3.load_routes(PRODUCTION_ROUTES)
                    if r.target.get("platform") != "mock")
    result = {
        "mock_route_on_live_mock_site": readiness(route["site_interface"], live),
        "mock_route_on_physical_site": readiness(route["site_interface"], as_physical),
        "physical_route_on_live_mock_site": readiness(physical.site_interface, live),
    }
    expected = {"mock_route_on_live_mock_site": "READY",
                "mock_route_on_physical_site": "SITE_INTERFACE_NOT_READY",
                "physical_route_on_live_mock_site": "SITE_INTERFACE_NOT_READY"}
    if result != expected:
        raise MockCDError(f"Site interface boundary {result} != {expected}")
    log("PASS Mock Route never qualifies on a physical Site (D1)")
    return result


def run_managed_programming(route: dict[str, Any]) -> dict[str, Any]:
    """Manager Batch E/P/V across both Mock PPUs, Read, and a 1 MiB Image."""
    manager = f"http://127.0.0.1:{MANAGER_PORT}"
    a, b = (str(item["name"]) for item in PPUS)
    # Non-contiguous Sites on both PPUs.
    targets = [{"ppu_alias": a, "site_ids": [2, 5]}, {"ppu_alias": b, "site_ids": [1, 3]}]
    evidence: dict[str, Any] = {}

    def epv(image: bytes, name: str, batch_targets: list[dict[str, Any]], label: str):
        return run_manager_batch({
            "icpn": MOCK_ROUTE_ICPN, "targets": batch_targets,
            "operations": ["erase", "program", "verify"],
            "image_base64": base64.b64encode(image).decode("ascii"), "image_filename": name,
        }, label=label)

    first_image = mock_image(4096, 1)
    first = epv(first_image, "mock-cd-first.bin", targets, "Batch E/P/V ppu-a[2,5]+ppu-b[1,3]")
    first_kinds = {alias: activation_kind(first, alias) for alias in (a, b)}
    if first_kinds != {a: "ACTIVATED", b: "ACTIVATED"}:
        raise MockCDError(f"first Batch did not run B1/B2/B3 activation: {first_kinds}")
    second_image = mock_image(4096, 2)
    second = epv(second_image, "mock-cd-second.bin", targets, "Batch E/P/V Resource reuse")
    second_kinds = {alias: activation_kind(second, alias) for alias in (a, b)}
    if second_kinds != {a: "REUSED", b: "REUSED"}:
        raise MockCDError(f"second Batch did not reuse the Active Set: {second_kinds}")
    evidence["epv"] = {"first": {"batch_id": first["batch_id"], "activation": first_kinds},
                       "second": {"batch_id": second["batch_id"], "activation": second_kinds}}

    read = run_manager_batch({
        "icpn": MOCK_ROUTE_ICPN, "targets": [{"ppu_alias": a, "site_ids": [5]}],
        "operation": "read", "address": MOCK_FLASH_BASE, "length": len(second_image),
    }, label="Batch Read ppu-a[5]")
    run_id = unit_run_id(read, a, 5)
    data, _headers = http_bytes(f"{manager}/api/registry/{a}/bootstrap/programming/runs/{run_id}/output")
    if data != second_image:
        raise MockCDError("Read output bytes differ from the programmed Image")
    log("PASS Read output bytes equal the programmed Image")
    state = reservation_state(PPUS[0])
    if state == "RECOVERY_REQUIRED":
        raise MockCDError("ppu-a Resource Reservation is RECOVERY_REQUIRED after the Read")
    log(f"PASS ppu-a Resource Reservation released after Read (state={state})")
    evidence["read"] = {"batch_id": read["batch_id"], "run_id": run_id, "bytes": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "reservation_state_after": state}

    large = mock_image(1024 * 1024, 3)
    big = epv(large, "mock-cd-1mib.bin",
              [{"ppu_alias": a, "site_ids": [8]}, {"ppu_alias": b, "site_ids": [2]}],
              "Batch E/P/V 1 MiB Image ppu-a[8]+ppu-b[2]")
    evidence["one_mib"] = {"batch_id": big["batch_id"], "bytes": len(large)}
    evidence["site_interface_boundary"] = assert_site_interface_boundary(route)
    for item in PPUS:
        if reservation_state(item) == "RECOVERY_REQUIRED":
            raise MockCDError(f"{item['name']} Resource Reservation is RECOVERY_REQUIRED")
    return evidence


# -- Programming Profile v2 Phase 3 (no browser) -----------------------------

def http_call(method: str, url: str, body: dict[str, Any] | None = None, *,
              timeout: float = 30.0) -> tuple[int, dict[str, Any]]:
    raw = None if body is None else json.dumps(body).encode("utf-8")
    request = Request(url, data=raw, method=method,
                      headers={"Accept": "application/json",
                               **({"Content-Type": "application/json"} if raw else {})})
    try:
        with urlopen(request, timeout=timeout) as response:
            return int(response.status), json.load(response)
    except HTTPError as exc:
        try:
            payload = json.loads(exc.read() or b"{}")
        except ValueError:
            payload = {}
        return int(exc.code), payload if isinstance(payload, dict) else {}


def profile_fixture_routes(work: Path) -> Path:
    """Test fixture: the committed Routes, with the built-in Mock Route
    explicitly permitting RESET_HALT / RESET_RUN. A Mock permission is never
    a Physical Route permission (the Physical Route is copied unchanged)."""
    root = work / "programming-routes"
    root.mkdir(parents=True, exist_ok=True)
    for path in sorted(PRODUCTION_ROUTES.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["target"]["platform"] == "mock":
            data["profile"]["completion"] = {"permitted": ["NO_RESET", "RESET_HALT", "RESET_RUN"]}
        (root / path.name).write_text(json.dumps(data, indent=2), encoding="utf-8")
    return root


def profile_catalog(work: Path) -> Path:
    """Isolated Manager Product Catalog seeded from the verified Catalog artifact.

    PLASMA_PRODUCT_CATALOG_DIR names an existing Product Catalog component payload
    (product.sqlite3 + product-revision.json), restored from the trusted
    Component Artifact Cache or produced by an explicit Publisher step. The
    Mock CD never runs IC Research and never touches a live database.
    """
    from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository

    configured = os.environ.get("PLASMA_PRODUCT_CATALOG_DIR", "").strip()
    if not configured:
        raise RuntimeError("PLASMA_PRODUCT_CATALOG_DIR must name a verified Product Catalog artifact")
    artifact_root = Path(configured)
    revision = json.loads((artifact_root / "product-revision.json").read_text(encoding="utf-8"))["revision_sha256"]
    database = work / "catalog.sqlite3"
    CatalogSqliteShadowRepository(database).seed_product_snapshot(
        artifact_root / "product.sqlite3", expected_revision=revision, actor="mock-cd")
    return database


def profile_batch(alias: str, site: int, reference: dict[str, Any], finalization: str,
                  image: bytes, label: str) -> dict[str, Any]:
    return run_manager_batch({
        "icpn": MOCK_ROUTE_ICPN, "targets": [{"ppu_alias": alias, "site_ids": [site]}],
        "operations": ["erase", "program", "verify"],
        "image_base64": base64.b64encode(image).decode("ascii"), "image_filename": "profile.bin",
        "profile": reference, "target_finalization": finalization,
    }, label=label)


def profile_receipt(batch: dict[str, Any], alias: str, site: int) -> dict[str, Any]:
    run_id = unit_run_id(batch, alias, site)
    run = http_json(f"http://127.0.0.1:{MANAGER_PORT}/api/registry/{alias}/bootstrap/"
                    f"programming/runs/{run_id}", timeout=10.0).get("run") or {}
    return run.get("receipt") or {}


def run_profile_editor_flow(work: Path, processes: list[tuple[str, subprocess.Popen[str]]],
                            extra_env: dict[str, str]) -> dict[str, Any]:
    """EMode Save -> reread -> PMode-style select -> Mock Batch -> Receipt,
    then an edit, a stale revision, a READ reset denial and a Manager restart."""
    manager = f"http://127.0.0.1:{MANAGER_PORT}/api/programming/profiles"
    alias = str(PPUS[0]["name"])
    listed = http_json(f"{manager}?icpn={MOCK_ROUTE_ICPN}&ppu_alias={alias}", timeout=10.0)
    builtin = [item for item in listed.get("builtin") or [] if item.get("kind") == "builtin"]
    if len(builtin) != 1 or builtin[0]["constraints"]["base_route"]["site_interface"] != "mock":
        raise MockCDError(f"Mock PPU Profile list is not the one Mock built-in Profile: {listed}")
    template = builtin[0]
    document = json.loads(json.dumps(template["profile"]))
    region = document["memory"]["regions"][0]
    region["address"], region["size"] = MOCK_FLASH_BASE, 64 * 1024
    document["provider"]["settings"] = {"swd_clock_hz": 2_000_000}
    document["completion"]["permitted"] = ["NO_RESET", "RESET_HALT"]
    electrical = template["electrical"]["manufacturer"]
    if electrical.get("state") == "RESOLVED":
        document["electrical_evidence"] = {"manufacturer_baseline_id": electrical["manufacturer_baseline_id"],
                                           "sha256": electrical["sha256"]}
    status, created = http_call("POST", manager, {
        "display_name": "Mock CD fast SWD", "base_route_id": template["base_route_id"],
        "profile": document})
    if status != 201 or created["profile"]["status"] != "VALID":
        raise MockCDError(f"Profile save refused: HTTP {status} {created}")
    profile = created["profile"]
    pid, sha = profile["profile_id"], profile["snapshot_sha256"]
    reread = http_json(f"{manager}/{pid}", timeout=10.0)["profile"]
    if reread["snapshot_sha256"] != sha or reread["revision"] != 1:
        raise MockCDError(f"reread Profile differs: {reread}")
    log(f"PASS Profile saved + reread (revision 1, snapshot {sha[:12]})")
    reference = {"profile_id": pid, "revision": 1, "snapshot_sha256": sha}
    image = mock_image(4096, 11)
    first = profile_batch(alias, 6, reference, "RESET_HALT", image,
                          "Batch with Profile r1 + RESET_HALT ppu-a[6]")
    receipt = profile_receipt(first, alias, 6)
    expected = {"profile_id": pid, "revision": 1, "display_name": "Mock CD fast SWD",
                "base_route_id": template["base_route_id"], "snapshot_sha256": sha}
    if (receipt.get("programming_profile") != expected
            or receipt.get("observed_profile_snapshot_sha256") != sha
            or receipt.get("observed_execution_plan_sha256")
            != receipt.get("expected_execution_plan_sha256")
            or (receipt.get("provider_settings") or {}).get("reported") != {"swd_clock_hz": 2_000_000}
            or (receipt.get("finalization") or {}).get("requested") != "RESET_HALT"
            or (receipt.get("finalization") or {}).get("execution") != "SUCCEEDED"
            or first.get("profile", {}).get("snapshot_sha256") != sha):
        raise MockCDError(f"Receipt does not trace Profile r1: {json.dumps(receipt)[:3000]}")
    log("PASS Receipt traces Profile revision, Snapshot, Plan, Provider setting and RESET_HALT")
    document["provider"]["settings"] = {"swd_clock_hz": 4_000_000}
    status, updated = http_call("PUT", f"{manager}/{pid}", {
        "revision": 1, "display_name": "Mock CD fast SWD", "base_route_id": template["base_route_id"],
        "profile": document})
    if status != 200 or updated["profile"]["revision"] != 2:
        raise MockCDError(f"Profile edit refused: HTTP {status} {updated}")
    status, issued = http_post_json(f"http://127.0.0.1:{MANAGER_PORT}/api/programming/starts",
                                    {"kind": "batch"})
    status, stale = http_post_json(f"http://127.0.0.1:{MANAGER_PORT}/api/programming/batches", {
        "icpn": MOCK_ROUTE_ICPN, "targets": [{"ppu_alias": alias, "site_ids": [6]}],
        "operations": ["erase"], "address": MOCK_FLASH_BASE, "length": 1024,
        "profile": reference, "start_id": issued["start"]["start_id"]})
    if status != 409 or stale.get("error", {}).get("code") != "profile_revision_conflict":
        raise MockCDError(f"a stale Profile revision was not refused: HTTP {status} {stale}")
    status, read = http_post_json(f"http://127.0.0.1:{MANAGER_PORT}/api/programming/batches", {
        "icpn": MOCK_ROUTE_ICPN, "targets": [{"ppu_alias": alias, "site_ids": [6]}],
        "operation": "read", "address": MOCK_FLASH_BASE, "length": 1024,
        "target_finalization": "RESET_HALT", "start_id": issued["start"]["start_id"]})
    if status != 422 or read.get("error", {}).get("code") != "read_finalization_denied":
        raise MockCDError(f"READ with RESET_HALT was not refused: HTTP {status} {read}")
    log("PASS stale Profile revision 409 and READ RESET_HALT 422 (nothing started)")
    # Manager restart: the Profile persists in the SQLite Catalog database.
    index = next(i for i, (name, _proc) in enumerate(processes) if name == "manager")
    stop_processes([processes.pop(index)])
    start_manager(work, processes, extra_env=extra_env)
    wait_manager_fleet()
    after = http_json(f"{manager}?icpn={MOCK_ROUTE_ICPN}&ppu_alias={alias}", timeout=10.0)
    kept = [item for item in after.get("profiles") or [] if item.get("profile_id") == pid]
    if len(kept) != 1 or kept[0]["revision"] != 2 or kept[0]["status"] != "VALID":
        raise MockCDError(f"Profile not selectable after Manager restart: {after}")
    second = profile_batch(alias, 7, {"profile_id": pid, "revision": 2,
                                      "snapshot_sha256": kept[0]["snapshot_sha256"]},
                           "NO_RESET", mock_image(2048, 12),
                           "Batch with Profile r2 after Manager restart ppu-a[7]")
    receipt2 = profile_receipt(second, alias, 7)
    if ((receipt2.get("provider_settings") or {}).get("reported") != {"swd_clock_hz": 4_000_000}
            or receipt2.get("programming_profile", {}).get("revision") != 2):
        raise MockCDError(f"restart Batch does not trace Profile r2: {json.dumps(receipt2)[:3000]}")
    log("PASS Profile persists across a Manager restart and runs revision 2")
    return {"profile_id": pid, "revision_1_sha256": sha,
            "revision_2_sha256": kept[0]["snapshot_sha256"],
            "batch_r1": first["batch_id"], "batch_r2": second["batch_id"],
            "activation_r1": activation_kind(first, alias)}


def run_profile_fleet_batch(work: Path) -> dict[str, Any]:
    """Profile v2 Phase 4: one frozen Profile revision across every Site of
    both Mock PPUs (8 + 4) and two Cycles, while the Profile is edited and
    then deleted under the running Batch. RESET_RUN is a Mock-Route permission
    only (profile_fixture_routes)."""
    manager = f"http://127.0.0.1:{MANAGER_PORT}"
    profiles = f"{manager}/api/programming/profiles"
    a, b = (str(item["name"]) for item in PPUS)
    listed = http_json(f"{profiles}?icpn={MOCK_ROUTE_ICPN}&ppu_alias={a}", timeout=10.0)
    template = next(item for item in listed.get("builtin") or [] if item.get("kind") == "builtin")
    document = json.loads(json.dumps(template["profile"]))
    region = document["memory"]["regions"][0]
    region["address"], region["size"] = MOCK_FLASH_BASE, 128 * 1024
    document["provider"]["settings"] = {"swd_clock_hz": 1_000_000}
    document["completion"]["permitted"] = ["NO_RESET", "RESET_HALT", "RESET_RUN"]
    status, created = http_call("POST", profiles, {
        "display_name": "Mock CD fleet", "base_route_id": template["base_route_id"],
        "profile": document})
    if status != 201 or created["profile"]["status"] != "VALID":
        raise MockCDError(f"fleet Profile save refused: HTTP {status} {created}")
    pid, sha = created["profile"]["profile_id"], created["profile"]["snapshot_sha256"]
    targets = [{"ppu_alias": a, "site_ids": list(range(1, int(PPUS[0]["sites"]) + 1))},
               {"ppu_alias": b, "site_ids": list(range(1, int(PPUS[1]["sites"]) + 1))}]
    sites = sum(len(t["site_ids"]) for t in targets)
    image = mock_image(4096, 21)
    status, issued = http_post_json(f"{manager}/api/programming/starts", {"kind": "batch"})
    status, accepted = http_post_json(f"{manager}/api/programming/batches", {
        "icpn": MOCK_ROUTE_ICPN, "targets": targets, "operations": ["erase", "program", "verify"],
        "image_base64": base64.b64encode(image).decode("ascii"), "image_filename": "fleet.bin",
        "profile": {"profile_id": pid, "revision": 1, "snapshot_sha256": sha},
        "target_finalization": "RESET_RUN", "repeat": 2, "replace_ic_before_next_cycle": False,
        "start_id": issued["start"]["start_id"]}, timeout=120.0)
    batch = accepted.get("batch") or {}
    if status != 202 or (batch.get("profile") or {}).get("snapshot_sha256") != sha:
        raise MockCDError(f"fleet Batch not accepted with Profile r1: HTTP {status} {accepted}")
    # Edit, then delete, the Profile while the Batch runs.
    document["provider"]["settings"] = {"swd_clock_hz": 3_000_000}
    status, updated = http_call("PUT", f"{profiles}/{pid}", {
        "revision": 1, "display_name": "Mock CD fleet", "base_route_id": template["base_route_id"],
        "profile": document})
    if status != 200 or updated["profile"]["revision"] != 2:
        raise MockCDError(f"Profile edit under a running Batch refused: HTTP {status} {updated}")
    status, deleted = http_call("DELETE", f"{profiles}/{pid}?revision=2")
    if status != 200:
        raise MockCDError(f"Profile delete under a running Batch refused: HTTP {status} {deleted}")
    running = http_json(f"{manager}/api/programming/batches/{batch['batch_id']}",
                        timeout=10.0)["batch"]
    if running.get("state") == "finished":
        raise MockCDError("fleet Batch finished before the Profile edit/delete: not a mid-Batch check")
    deadline = time.monotonic() + BATCH_TIMEOUT_S
    while True:
        current = http_json(f"{manager}/api/programming/batches/{batch['batch_id']}",
                            timeout=10.0)["batch"]
        if current.get("state") == "finished":
            break
        if time.monotonic() > deadline:
            raise MockCDError("fleet Batch did not finish")
        time.sleep(0.25)
    if (current.get("outcome") != "PASS"
            or [u.get("outcome") for u in current["units"]] != ["PASS"] * sites
            or (current.get("profile") or {}).get("snapshot_sha256") != sha
            or (current.get("profile") or {}).get("revision") != 1):
        raise MockCDError(f"fleet Batch {json.dumps(current)[:4000]}")
    records = http_json(f"{manager}/api/programming/batches/{batch['batch_id']}/cycles"
                        f"?offset=0&limit=1000", timeout=10.0)["records"]
    settled = [r for r in records if isinstance(r.get("receipt"), dict)]
    if (len(settled) != 2 * sites
            or {r["receipt"]["profile_snapshot_sha256"] for r in settled} != {sha}
            or not all(r["receipt"]["job_binding_confirmed"] and r["receipt"]["safe_off"] is True
                       and r["outcome"] == "PASS" for r in settled)):
        raise MockCDError(f"Cycle History is not one Profile revision: {json.dumps(records)[:4000]}")
    resource = {}
    for target in targets:
        alias = target["ppu_alias"]
        for site in target["site_ids"]:
            receipt = profile_receipt(current, alias, site)
            resource.setdefault(alias, set()).add(receipt.get("observed_resource_set_sha256"))
            if ((receipt.get("programming_profile") or {}).get("revision") != 1
                    or receipt.get("observed_profile_snapshot_sha256") != sha
                    or receipt.get("observed_execution_plan_sha256")
                    != receipt.get("expected_execution_plan_sha256")
                    or receipt.get("expected_execution_plan_sha256") is None
                    or (receipt.get("provider_settings") or {}).get("reported")
                    != {"swd_clock_hz": 1_000_000}
                    or (receipt.get("finalization") or {}).get("requested") != "RESET_RUN"
                    or (receipt.get("finalization") or {}).get("execution") != "SUCCEEDED"):
                raise MockCDError(f"{alias}[{site}] Receipt is not Profile r1 / RESET_RUN: "
                                  f"{json.dumps(receipt)[:3000]}")
    if any(len(values) != 1 or None in values for values in resource.values()):
        raise MockCDError(f"one PPU ran more than one Resource Set: {resource}")
    status, gone = http_call("GET", f"{profiles}/{pid}")
    if status != 404:
        raise MockCDError(f"deleted Profile still selectable: HTTP {status} {gone}")
    log(f"PASS one Profile revision across {sites} Sites x 2 Cycles on 2 PPUs, "
        "edited and deleted mid-Batch, RESET_RUN")
    return {"profile_id": pid, "snapshot_sha256": sha, "batch_id": current["batch_id"],
            "sites": sites, "cycles": len(settled),
            "resource_set_sha256": {alias: sorted(values)[0] for alias, values in resource.items()}}


def write_acceptance(result: str, scenarios: dict[str, str], *, error: str | None = None,
                     evidence: dict[str, Any] | None = None) -> None:
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "schema_version": 1,
        "commit": os.environ.get("MOCK_CD_COMMIT", os.environ.get("GITHUB_SHA", "local")),
        "result": result,
        "stack": {"ppus": 2, "sites": 12, "manager": "bootstrap_server", "web_bff": True,
                  "mock_route_icpn": MOCK_ROUTE_ICPN},
        "scenarios": scenarios,
    }
    if error:
        payload["error"] = error
    if evidence:
        payload["evidence"] = evidence
    (ARTIFACT_DIR / "acceptance.json").write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def web_env() -> dict[str, str]:
    return {
        "PLASMA_FLEET_UI_ENABLED": "1",
        "PLASMA_MANAGER_API_URL": f"http://127.0.0.1:{MANAGER_PORT}",
        # The Console is Manager-managed only (U10).
        "PLASMA_CONTROL_STATION_MODE": "managed",
        "PLASMA_MANAGER_PPU_ALIAS": str(PPUS[0]["name"]),
        "HOST": "127.0.0.1",
        "PORT": str(WEB_PORT),
    }


def start_web(processes: list[tuple[str, subprocess.Popen[str]]]) -> None:
    """Build and start the product Console, the one an installation runs."""
    subprocess.run(["npm", "run", "build:product"], cwd=WEB_DIR, check=True, timeout=300)
    processes.append(("web", start_process(
        "web", ["node", "dist/standalone/server.js"], cwd=WEB_DIR, env=web_env())))


def start_manager(work: Path, processes: list[tuple[str, subprocess.Popen[str]]], *,
                  extra_env: dict[str, str] | None = None) -> None:
    manager_config = work / "manager.yaml"
    write_manager_config(manager_config, work)
    processes.append(("manager", start_process(
        "manager", manager_command(manager_config), cwd=PYTHON_DIR,
        env={**manager_env(), **(extra_env or {})})))
    wait_json(
        f"http://127.0.0.1:{MANAGER_PORT}/api/health/live",
        lambda value: value.get("ok") is True,
        label="Manager liveness",
    )


def wait_manager_fleet() -> dict[str, Any]:
    manager_fleet = wait_json(
        f"http://127.0.0.1:{MANAGER_PORT}/api/fleet",
        manager_is_current,
        timeout_s=30.0,
        label="Manager two-PPU fleet",
    )
    validate_manager_fleet(manager_fleet)
    return manager_fleet


def run() -> None:
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    processes: list[tuple[str, subprocess.Popen[str]]] = []
    scenarios = {
        "ppu_runtime_ready": "PENDING",
        "two_ppu_heterogeneous_topology": "PENDING",
        "managed_ppu_enrollment": "PENDING",
        "managed_batch_epv_activation_then_reuse": "PENDING",
        "managed_read_download": "PENDING",
        "managed_reservation_released_after_read": "PENDING",
        "managed_batch_one_mib_image": "PENDING",
        "mock_route_site_interface_boundary": "PENDING",
        "programming_profile_save_select_execute_restart": "PENDING",
        "programming_profile_8site_multi_ppu_frozen_revision": "PENDING",
        "web_settings": "PENDING",
        "browser_contract_sanitization": "PENDING",
        "local_product_routing": "PENDING",
    }
    evidence: dict[str, Any] = {}
    work = Path(tempfile.mkdtemp(prefix="plasma-mock-cd-"))
    try:
        manager_extra = {"PLASMA_PROGRAMMING_ROUTES_ROOT": str(profile_fixture_routes(work)),
                         "PLASMA_CATALOG_SQLITE_DB": str(profile_catalog(work))}
        start_manager(work, processes, extra_env=manager_extra)
        specs = start_managed_ppus(work, processes)
        scenarios["ppu_runtime_ready"] = "PASS"
        wait_enrolled(specs, processes)
        wait_manager_fleet()
        scenarios["two_ppu_heterogeneous_topology"] = "PASS"
        route = assert_mock_route_listed()
        scenarios["managed_ppu_enrollment"] = "PASS"
        programming = run_managed_programming(route)
        evidence["managed_programming"] = programming
        scenarios["managed_batch_epv_activation_then_reuse"] = "PASS"
        scenarios["managed_read_download"] = "PASS"
        scenarios["managed_reservation_released_after_read"] = "PASS"
        scenarios["managed_batch_one_mib_image"] = "PASS"
        scenarios["mock_route_site_interface_boundary"] = "PASS"
        evidence["programming_profile"] = run_profile_editor_flow(work, processes, manager_extra)
        scenarios["programming_profile_save_select_execute_restart"] = "PASS"
        evidence["programming_profile_fleet"] = run_profile_fleet_batch(work)
        scenarios["programming_profile_8site_multi_ppu_frozen_revision"] = "PASS"

        start_web(processes)
        web_fleet = wait_json(
            f"http://127.0.0.1:{WEB_PORT}/api/fleet",
            lambda value: value.get("ok") is True,
            timeout_s=45.0,
            label="Web Fleet BFF",
        )
        scenarios["web_settings"] = "PASS"
        validate_web_fleet(web_fleet)
        scenarios["browser_contract_sanitization"] = "PASS"
        log("PASS Web Fleet browser contract sanitization")

        assert_local_routes()
        scenarios["local_product_routing"] = "PASS"
        assert_processes_alive(processes)

        write_acceptance("PASS", scenarios, evidence=evidence)
        log("RESULT: PASS")
    except Exception as exc:
        for key, value in tuple(scenarios.items()):
            if value == "PENDING":
                scenarios[key] = "NOT_REACHED"
        write_acceptance("FAIL", scenarios, error=str(exc), evidence=evidence)
        stop_processes(processes)
        processes.clear()
        dump_failure_logs()
        raise
    finally:
        stop_processes(processes)


if __name__ == "__main__":
    try:
        run()
    except Exception as exc:
        print(f"[mock-cd] RESULT: FAIL: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1)
