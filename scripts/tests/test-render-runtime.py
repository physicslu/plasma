#!/usr/bin/env python3
"""Exercise the Render public demo through the product Control Station path."""

from __future__ import annotations

import json
import base64
import os
import socket
import subprocess
import sys
import tempfile
import time
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener, install_opener, urlopen


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


def reserve_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def get(origin: str, path: str) -> tuple[int, str, bytes]:
    with urlopen(origin + path, timeout=10) as response:
        return response.status, response.headers.get_content_type(), response.read()


def post(origin: str, path: str, payload: dict[str, object]) -> dict[str, object]:
    request = Request(
        origin + path,
        json.dumps(payload).encode(),
        {"Content-Type": "application/json"},
    )
    with urlopen(request, timeout=10) as response:
        assert response.status == 202
        return json.loads(response.read())


def post_result(origin: str, path: str, payload: dict[str, object]) -> tuple[int, dict[str, object]]:
    request = Request(origin + path, json.dumps(payload).encode(),
                      {"Content-Type": "application/json"}, method="POST")
    try:
        with urlopen(request, timeout=120) as response:
            return response.status, json.loads(response.read())
    except HTTPError as exc:
        return exc.code, json.loads(exc.read())


def child_memory_kib(supervisor_pid: int, *, details: bool = False) -> int | None:
    try:
        total = 0
        pending = [supervisor_pid]
        seen = set()
        while pending:
            parent = pending.pop()
            if parent in seen:
                continue
            seen.add(parent)
            children = Path(f"/proc/{parent}/task/{parent}/children").read_text().split()
            pending.extend(int(pid) for pid in children)
            if parent == supervisor_pid:
                continue
            pid = parent
            status = Path(f"/proc/{pid}/status").read_text()
            line = next(item for item in status.splitlines() if item.startswith("VmRSS:"))
            rss = int(line.split()[1])
            total += rss
            if details:
                try:
                    command = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\x00")
                    # Print process role, not full arguments (which may contain tokens).
                    role = command[command.index(b"-m") + 1] if b"-m" in command else Path(os.fsdecode(command[0])).name.encode()
                    print(f"[render-runtime] pid={pid} role={os.fsdecode(role)} RSS={rss / 1024:.1f} MiB", flush=True)
                except (OSError, ValueError, IndexError):
                    pass
        return total if len(seen) > 1 else None
    except (OSError, StopIteration, ValueError):
        return None


def report_memory(supervisor_pid: int, stage: str) -> int | None:
    rss = child_memory_kib(supervisor_pid, details=True)
    print(f"[render-runtime] {stage} descendant RSS: "
          f"{rss / 1024:.1f} MiB" if rss is not None else
          f"[render-runtime] {stage} descendant RSS unavailable", flush=True)
    return rss


def await_batch(origin: str, programming: str, batch_id: str,
                supervisor_pid: int, timeout_s: float = 180) -> dict[str, object]:
    """Reconcile the same accepted ID; never repeat a mutation on read failure."""
    deadline = time.monotonic() + timeout_s
    unavailable = 0
    previous = None
    while time.monotonic() < deadline:
        try:
            _, _, payload = get(origin, programming + "/batches/" + batch_id)
        except HTTPError as exc:
            body = exc.read(4096).decode("utf-8", errors="replace")
            print(f"[render-runtime] Batch GET {batch_id}: HTTP {exc.code}: {body}", flush=True)
            if exc.code != 503:
                raise
            unavailable += 1
            report_memory(supervisor_pid, "Batch read unavailable")
            if unavailable > 5:
                raise AssertionError(f"too many Batch status 503s: {batch_id}") from exc
            time.sleep(1)
            continue
        batch = json.loads(payload)["batch"]
        counts = batch.get("counts", {})
        if counts != previous:
            print(f"[render-runtime] Batch {batch_id}: {counts}", flush=True)
            previous = counts
        if batch["state"] == "finished":
            print(f"[render-runtime] Batch {batch_id} read outages={unavailable}", flush=True)
            return batch
        time.sleep(0.25)
    raise AssertionError(f"accepted Batch did not finish: {batch_id}")


def main() -> None:
    install_opener(build_opener(HTTPCookieProcessor(CookieJar())))
    console_root = REPOSITORY_ROOT / "controller/web/dist/standalone"
    if not (console_root / "server.js").is_file():
        raise SystemExit("Control Station runtime is missing; run npm run build:product in controller/web")

    public_port = reserve_port()
    gateway_port = reserve_port()
    server_port = reserve_port()
    manager_port = reserve_port()
    origin = f"http://127.0.0.1:{public_port}"
    managed = "/api/manager/ppu"
    environment = {
        **os.environ,
        "PORT": str(public_port),
        "PLASMA_RENDER_GATEWAY_PORT": str(gateway_port),
        "PLASMA_RENDER_SERVER_PORT": str(server_port),
        "PLASMA_RENDER_MOCK_HOST": "127.0.80.98",
        "PLASMA_RENDER_MANAGER_PORT": str(manager_port),
        "PLASMA_RENDER_PPU_ALIAS": "render-demo-ppu",
        "PYTHONUNBUFFERED": "1",
        "PLASMA_RENDER_ENGINEERING_MOCK": "1",
        "PLASMA_RENDER_FLASH_BYTES": str(1024 * 1024),
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        "NO_PROXY": "127.0.0.1,127.0.80.98,localhost",
        "no_proxy": "127.0.0.1,127.0.80.98,localhost",
    }

    with tempfile.TemporaryDirectory(prefix="render-product-") as temporary, tempfile.TemporaryFile(mode="w+t") as logs:
        root = Path(temporary)
        catalog_fixture = os.environ.get("PLASMA_PRODUCT_CATALOG_DIR")
        if catalog_fixture:
            artifact_root = Path(catalog_fixture).resolve(strict=True)
        else:
            artifact_root = root / "artifact"
            artifact_root.mkdir()
            # A standalone invocation has no CI snapshot producer.
            published = subprocess.run(
                [sys.executable, str(REPOSITORY_ROOT / "controller/packaging/tools/control-station-runtime.py"),
                 "publish-catalog", "--output", str(artifact_root / "product.sqlite3")],
                cwd=REPOSITORY_ROOT, capture_output=True, text=True, timeout=900,
            )
            if published.returncode:
                raise RuntimeError(f"Catalog Publisher failed: {published.stderr.strip()}")
            (artifact_root / "product-revision.json").write_text(published.stdout, encoding="utf-8")
        environment.update(PLASMA_RENDER_PRODUCT_CATALOG_DIR=str(artifact_root),
                           PLASMA_RENDER_STATE_ROOT=str(root / "state"),
                           PLASMA_PUBLIC_DEMO_IDLE_MS="5000",
                           PLASMA_DEVICE_CATALOG_MANIFEST=str(root / "missing-manifest.json"),
                           PLASMA_IC_SUPPORT_ROOT=str(root / "missing-support"),
                           PLASMA_RUNTIME_EVIDENCE_ROOT=str(root / "missing-evidence"))
        # Exercise the stable external entrypoint, not just the canonical implementation.
        process = subprocess.Popen(
            ["bash", "scripts/render-start.sh"],
            cwd=REPOSITORY_ROOT,
            env=environment,
            stdout=logs,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            deadline = time.monotonic() + 150
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError("Render startup process exited before readiness")
                try:
                    _, _, payload = get(origin, f"{managed}/api/health/ready")
                    if json.loads(payload).get("execution") == "ready":
                        break
                except (HTTPError, URLError, TimeoutError):
                    time.sleep(0.1)
            else:
                raise RuntimeError("Managed Mock PPU path did not become ready")

            other_visitor = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
            try:
                other_visitor.open(origin + "/api/manager/registry", timeout=10)
            except HTTPError as exc:
                assert exc.code == 423, exc.code
            else:
                raise AssertionError("second public visitor read the active Demo session")
            try:
                other_visitor.open(Request(origin + f"{managed}/api/mock/runtime",
                                           b"{}", {"Content-Type": "application/json"}, method="POST"), timeout=10)
            except HTTPError as exc:
                assert exc.code == 423, exc.code
            else:
                raise AssertionError("second public visitor mutated active Mock settings")
            print("[render-runtime] second visitor refused before Batch/history access and settings mutation")

            for route in ("/", "/demo", "/fleet", "/fleet/mock", "/engineering", "/ppu"):
                status, content_type, payload = get(origin, route)
                assert status == 200 and content_type == "text/html"
                assert b"<html" in payload.lower()
                assert b"SITE MATRIX" not in payload
                assert b"PPU CONTROL" not in payload
                print(f"[render-runtime] {route}: HTTP {status} {content_type}")

            _, _, payload = get(origin, "/deployment.json")
            deployment = json.loads(payload)
            assert deployment["service"] == "plasma-public-demo"
            assert deployment["platform"] == "local"
            print("[render-runtime] deployment identity: product BFF / local")

            _, _, payload = get(origin, "/api/manager/registry")
            registry = json.loads(payload)
            aliases = {item.get("alias") for item in registry.get("ppus", []) if isinstance(item, dict)}
            expected_aliases = {"render-demo-ppu", *(f"render-demo-ppu-{i:02d}" for i in range(2, 9))}
            assert aliases == expected_aliases, registry
            print("[render-runtime] Manager registry: eight independently enrolled Mock PPUs")

            _, _, payload = get(origin, f"{managed}/api/status")
            status = json.loads(payload)
            assert status["ppu"]["ppu_id"] == "render-demo-ppu"
            assert len(status["sites"]) == 8
            _, _, payload = get(origin, "/api/fleet")
            fleet = json.loads(payload)
            assert {p["alias"] for p in fleet["ppus"]} == expected_aliases, fleet
            assert len(fleet["ppus"]) == 8 and all(
                p["ppu_class"] == "mock" and p["topology"]["site_count"] == 8
                for p in fleet["ppus"]), fleet
            print("[render-runtime] managed Mock fleet: 8 PPUs / 64 Sites")
            report_memory(process.pid, "ready fleet")

            admission = Request(origin + "/api/manager/events", data=b"", method="POST",
                                headers={"Origin": origin})
            with urlopen(admission, timeout=10) as response:
                assert response.status == 204
            stream_request = Request(origin + "/api/manager/events",
                                     headers={"Accept": "text/event-stream"})
            with urlopen(stream_request, timeout=10) as response:
                assert response.status == 200 and response.headers.get_content_type() == "text/event-stream"
                lines = []
                for _ in range(4):
                    line = response.readline().decode("utf-8")
                    lines.append(line)
                    if '"resync"' in line:
                        break
                assert any('"resync"' in line for line in lines), lines
            print("[render-runtime] public Mock SSE: read-only admission and RESYNC")

            _, _, payload = get(origin, f"{managed}/api/engineering/targets")
            catalog = json.loads(payload)
            assert catalog["provider"] == "mock"
            assert (catalog["facility_count"], catalog["ppu_count"], catalog["site_count"]) == (8, 8, 64), catalog
            assert all(len(facility["ppus"]) == 1 and facility["ppus"][0]["site_count"] == 8
                       for facility in catalog["facilities"]), catalog
            assert catalog["timing_profile"]["flash_size_bytes"] == 1024 * 1024
            print(
                "[render-runtime] Engineering mock: "
                f"{catalog['facility_count']} Facilities / {catalog['ppu_count']} PPUs / "
                f"{catalog['site_count']} Sites / 1 MiB each"
            )

            # U7: a Programming Job runs only under a Manager Batch Resource
            # Reservation; the direct managed Job route is refused, never relayed.
            try:
                post(origin, f"{managed}/api/jobs", {"site_id": 1, "operation": "erase"})
            except HTTPError as exc:
                assert exc.code == 403, exc.code
            else:
                raise AssertionError("direct managed Job was accepted outside a Manager Batch")
            print("[render-runtime] direct managed Job refused (U7)")

            denied, _ = post_result(origin, "/api/manager/registry", {
                "alias": "physical-ppu", "endpoint": "http://127.0.0.1:18080"})
            assert denied == 403, denied
            denied, _ = post_result(origin, "/api/manager/ppu/api/settings/sites/1", {"interface": "openocd"})
            assert denied == 403, denied
            print("[render-runtime] public registry and Site writes refused")

            programming = "/api/manager/programming"
            issued_status, issued = post_result(origin, programming + "/starts?ppu_alias=render-demo-ppu",
                                                {"kind": "batch"})
            assert issued_status == 200, issued
            start_id = issued["start"]["start_id"]
            image = bytes(range(256)) * 256
            batch_started_at = time.monotonic()
            batch_status, accepted = post_result(origin, programming + "/batches", {
                "icpn": "STM32F103C8T6",
                "targets": [{"ppu_alias": alias, "site_ids": list(range(1, 9))}
                            for alias in sorted(expected_aliases)],
                "operations": ["erase", "program", "verify"],
                "image_base64": base64.b64encode(image).decode("ascii"),
                "image_filename": "public-demo-acceptance.bin", "repeat": 1,
                "retry_limit": 0, "stop_policy": {"kind": "never"},
                "start_id": start_id,
            })
            assert batch_status == 202, accepted
            batch_id = accepted["batch"]["batch_id"]
            batch = await_batch(origin, programming, batch_id, process.pid)
            report_memory(process.pid, "64-Site Batch terminal")
            assert batch["outcome"] == "PASS" and len(batch["units"]) == 64, batch
            assert all(unit["outcome"] == "PASS" for unit in batch["units"]), batch
            _, _, payload = get(origin, programming + "/batches/" + batch_id + "/cycles?offset=0&limit=100")
            cycles = json.loads(payload)["records"]
            assert len(cycles) == 64 and all(isinstance(cycle.get("receipt"), dict) for cycle in cycles), cycles
            print(f"[render-runtime] 64-Site E/P/V: PASS, receipts=64, batch={batch_id}, elapsed={time.monotonic() - batch_started_at:.3f}s")

            _, _, payload = get(origin, f"{managed}/api/mock/runtime")
            settings = json.loads(payload)["mock_runtime"]
            settings["enabled"] = True
            settings["operations"]["program"]["error_rate_per_mille"] = 1000
            settings["operations"]["program"]["base_time_ms"] = 7000
            editable = {key: settings[key] for key in (
                "enabled", "default_image_size_bytes", "operations", "seed")}
            changed_status, changed = post_result(origin, f"{managed}/api/mock/runtime", editable)
            assert changed_status == 200 and changed["mock_runtime"]["revision"] > settings["revision"]
            _, issued = post_result(origin, programming + "/starts?ppu_alias=render-demo-ppu",
                                    {"kind": "batch"})
            fail_status, failed = post_result(origin, programming + "/batches", {
                "icpn": "STM32F103C8T6",
                "targets": [{"ppu_alias": "render-demo-ppu-08", "site_ids": [1]}],
                "operations": ["erase", "program", "verify"],
                "image_base64": base64.b64encode(image).decode("ascii"),
                "image_filename": "public-demo-failure.bin", "repeat": 1,
                "retry_limit": 1, "stop_policy": {"kind": "never"},
                "start_id": issued["start"]["start_id"],
            })
            assert fail_status == 202, failed
            failed_id = failed["batch"]["batch_id"]
            active_run = next((root / "state").glob("run.*"))
            time.sleep(6)
            assert process.poll() is None and active_run.exists(), "active Batch was reset on visitor idle"
            print("[render-runtime] idle session held while Mock Job is active")
            injected = await_batch(origin, programming, failed_id, process.pid)
            assert injected["outcome"] == "FAIL", injected
            attempts = injected["units"][0]["attempts"]
            assert len(attempts) == 2 and all(attempt["outcome"] == "FAIL" for attempt in attempts), injected
            print("[render-runtime] Mock 100% Program failure: initial attempt + one retry, both FAIL")
            assert injected["mock_runtime"]["profile"]["revision"] == changed["mock_runtime"]["revision"]
            print(f"[render-runtime] Mock settings error injection: FAIL, revision={settings['revision'] + 1}")

            memory_kib = report_memory(process.pid, "final")
            assert memory_kib is not None, "RAM acceptance measurement unavailable"
            assert memory_kib < 512 * 1024, f"Render descendant RSS {memory_kib / 1024:.1f} MiB exceeds 512 MiB"

            old_run = next((root / "state").glob("run.*"))
            deadline = time.monotonic() + 150
            while time.monotonic() < deadline:
                runs = list((root / "state").glob("run.*"))
                if process.poll() is None and not old_run.exists() and len(runs) == 1:
                    # Use the previously refused browser, not the old session cookie.
                    install_opener(other_visitor)
                    try:
                        _, _, payload = get(origin, f"{managed}/api/health/ready")
                        if json.loads(payload).get("execution") == "ready":
                            break
                    except (HTTPError, URLError, TimeoutError):
                        pass
                time.sleep(0.25)
            else:
                raise AssertionError("idle visitor session did not reset the Mock stack")
            try:
                get(origin, programming + "/batches/" + batch_id)
            except HTTPError as exc:
                assert exc.code == 404, exc.code
            else:
                raise AssertionError("prior visitor Batch survived the Mock stack reset")
            _, _, payload = get(origin, f"{managed}/api/mock/runtime")
            fresh = json.loads(payload)["mock_runtime"]
            assert fresh["enabled"] is True and fresh["default_image_size_bytes"] == 65536
            assert all(p["error_rate_per_mille"] == 0 for p in fresh["operations"].values())
            print("[render-runtime] idle session cleanup: new Manager and Mock Flash, old Batch absent")
        except BaseException:
            report_memory(process.pid, "failure")
            logs.seek(0)
            print(logs.read(), file=sys.stderr)
            for child_log in sorted((root / "state").glob("run.*/logs/*.log")):
                print(f"[{child_log.name}]\n{child_log.read_text(errors='replace')}", file=sys.stderr)
            raise
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


if __name__ == "__main__":
    main()
