"""Host-only: a real Manager and a PPU that runs the native Programmer (#2052, P4).

    PLASMA_PRODUCT_CATALOG_DIR=<dir> python native-project-stack.py <manager port>

Real: the Manager service (ASGI, registry, Routes, Configs, Projects, Batches), the
PPU's B3 installation and FPGA decision, its Runtime, Gateway and Site Worker, and
the native C program. Not real: the SWD IP and the chip (the C simulation of
software/native/stm32f1/tests), loading an FPGA Image, and the paired Bootstrap
connection. The program is built here, so its own digest is the released one of
this Manager. Nothing here is a device result.

One JSON line when ready; then each line on stdin is a command, answered by one line:
``facts``; ``programmer other`` or ``released``: what the PPU reports; ``image other``
or ``loaded``: which FPGA Image its load record names; ``fault <name>``: of the chip.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from contextlib import nullcontext
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[4]
sys.path[:0] = [str(ROOT / part) for part in (
    "ps/runtime", "ps/providers", "ps/bootstrap", "scripts", "software/python", "controller/manager/src", "controller/storage/src",
    "controller/web/src", "software/mock/src", "utilities/plasmactl/src")]

from plasma_manager import asgi, bootstrap_server, programmer_identity  # noqa: E402
from plasma_manager.config import load_manager_config  # noqa: E402
from plasma_manager.customer_routes import CustomerRoutes  # noqa: E402
from plasma_manager.programmer_packages import ProgrammerPackages  # noqa: E402
from plasma_manager.verified_bootstrap import VerifiedManagerBootstrapCoordinator  # noqa: E402
from plasma_opf import bundle_v3  # noqa: E402
from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository  # noqa: E402
import ppu_asset_set as assets  # noqa: E402
from tests import test_native_stm32f1_programmer as native  # noqa: E402
from tests.test_ppu_b3_z2_install_gate1 import b3_request, make_coordinator  # noqa: E402

ALIAS = "sim"
ROUTE_ID = "customer.native-c8t6"
OFFICIAL = ROOT / "data/opf/programming-routes/z2-site2-stm32f103c8t6-operations.json"


class SimulatedPpu:
    """What the Manager reaches over the paired Bootstrap connection, and the Gateway."""

    def __init__(self, root: Path, program: Path, chip) -> None:
        self.root, self.program, self.chip = root, program, chip
        self.digest = hashlib.sha256(program.read_bytes()).hexdigest()
        self.reported = self.digest
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.b3 = make_coordinator(root / "b3")
        self.b3._site_engine = lambda: SimpleNamespace(selected_identity=lambda **_: {
            "selection": "READY", "driver_abi": 5, "adapter_driver": "plasma_swd"})
        self.active = self.loaded = self.deployment = self.running = None
        self.plans, self.uploads, self.argvs = {}, {}, []
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), None)
        self.install(bundle_v3.build_user_image_bundle(
            bundle_v3.load_route(OFFICIAL), native.FW_A).archive)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    # -- the PPU itself
    def install(self, archive: bytes) -> None:
        """B3 of exactly these bytes, then a Runtime that runs what was installed."""
        digest = hashlib.sha256(archive).hexdigest()
        path = self.root / f"{digest}.zip"
        path.write_bytes(archive)
        self.b3.execute_bundle_v3_install(b3_request(path, digest))
        self.b3.activate_staged_asset_set(digest, quiescence_lease=nullcontext)
        asyncio.run_coroutine_threadsafe(self._run(archive, digest), self.loop).result(60)
        self.active = digest
        # A PPU keeps its Runtime here; this one starts another. Let the Manager's
        # poll (0.2 s) see it, or it rightly blocks on an interrupted observation.
        time.sleep(1)

    async def _stop(self) -> None:
        old, context = self.running
        self.argvs += old.native_argvs
        await old.__aexit__(None, None, None)
        context.__exit__(None, None, None)

    def close(self) -> None:
        self.http.shutdown()
        asyncio.run_coroutine_threadsafe(self._stop(), self.loop).result(30)

    async def _run(self, archive: bytes, digest: str) -> None:
        if self.running is not None:
            await self._stop()
        context = native.native_stack(self.program, in_process=False, bundle=SimpleNamespace(
            archive=archive, archive_sha256=digest))
        stack, _resource, openocd = context.__enter__()
        await stack.__aenter__()
        await native.entered(stack, openocd)
        self.running = stack, context
        self.http.RequestHandlerClass = stack.gateway
        self._journal()

    def _journal(self, **other) -> None:
        """The record of a load. The Runtime compares it with the Image of the Bundle."""
        if self.loaded is not None:
            path = self.running[0].adapter.journal
            path.write_text(json.dumps({
                **json.loads(path.read_text()), "image_id": self.loaded["image_id"],
                "firmware_sha256": self.loaded["bin_sha256"],
                "manifest_sha256": self.loaded["manifest_sha256"], **other}))

    # -- its Bootstrap, as the Manager sees it
    def status(self, alias):
        return {"ok": True, "ppu_alias": alias,
                "pairing": {"paired": True, "device_match": True, "device_authenticated": True,
                            "authentication": "PROVEN"},
                "bootstrap": {"runtime": {"state": "runtime_active"}, "deployment": self.deployment,
                              "inventory": {"schema": "plasma.ppu.platform-inventory.v1", "components": [
                                  {"id": "native-programmer", "installed": True, "detail": None,
                                   "programmer": {"executable_sha256": self.reported,
                                                  "driver_abi": "plasma_swd:5",
                                                  "not_proved": ["package_sha256"]}}]},
                              "operation": {"operation_state": "IDLE"}}}

    def deployment_record(self, _alias):
        return self.deployment

    def assets(self, _alias):
        return {"schema": "plasma.ppu.active-assets.v1", "state": "ACTIVE",
                "asset_set_sha256": self.active, "ready": False}

    def create_upload(self, _alias, body):
        self.uploads = {"sha256": body["sha256"], "data": bytearray()}
        return 201, {"upload": {"upload_id": "a" * 32, "state": "open"}}

    def append_chunk(self, _alias, upload_id, body):
        assert body["offset"] == len(self.uploads["data"])
        self.uploads["data"] += base64.b64decode(body["data_base64"])
        return 200, {"upload": {"upload_id": upload_id,
                                "received_bytes": len(self.uploads["data"])}}

    def commit_upload(self, _alias, upload_id):
        digest = hashlib.sha256(self.uploads["data"]).hexdigest()
        assert digest == self.uploads["sha256"]
        return 200, {"upload": {"upload_id": upload_id, "state": "committed", "sha256": digest}}

    def _done(self, transaction_id, result, **extra):
        self.deployment = {"transaction_id": transaction_id, "state": "succeeded",
                           "result": {"result": "PASS", **result}, **extra}
        return 202, {"ok": True, "deployment": {"transaction_id": transaction_id, "state": "queued"}}

    def start_deployment(self, _alias, body):
        if body.get("kind") == "fpga-resolve" and "requirement" in body:
            target = bundle_v3.load_route(OFFICIAL).target
            plan = self.b3.plan_job_fpga(body["requirement"], target=target,
                                         root_state=self.root / "fpga-state.json")
            if self.loaded and (plan["decision"], plan["image_id"]) == (
                    "switch", self.loaded["image_id"]):
                plan = {**plan, "decision": "reuse", "code": "FPGA_LOADED_COMPATIBLE"}
            self.plans["d" * 32] = plan
            return 200, {"ok": True, "deployment": {
                "transaction_id": "d" * 32, "kind": "fpga-resolve",
                "state": {"reuse": "fpga_reused", "switch": "fpga_planned",
                          "refuse": "fpga_refused"}[plan["decision"]],
                "result": {"stage": "fpga_resolution_plan",
                           "plan": {**plan, "requirement": body["requirement"]}}}}
        if body.get("kind") == "fpga-resolve":
            plan = self.plans[body["plan_transaction_id"]]
            assert body["asset_set_sha256"] == plan["asset_set_sha256"]
            self.loaded = assets.resolve_staged_fpga_handoff(
                self.b3.paths.product_root, plan["asset_set_sha256"])["fpga_image"]
            self._journal()
            return self._done("f" * 32, {}, kind="fpga-resolve")
        if "mode" not in body:
            return 202, {"deployment": {"transaction_id": "b" * 32, "state": "admitted"}}
        assert body["archive_sha256"] == self.uploads["sha256"]
        self.install(bytes(self.uploads["data"]))
        return self._done("c" * 32, {})


def main() -> None:
    port, patch, out = int(sys.argv[1]), pytest.MonkeyPatch(), sys.stdout
    root = Path(tempfile.mkdtemp(prefix="plasma-native-project-", dir="/tmp"))
    program = native.build(root / "plasma-stm32f1")
    chip = native.Chip(root, patch)
    ppu = SimulatedPpu(root, program, chip)
    patch.setitem(programmer_identity.TRUSTED, "native-programmer", (
        {"executable_sha256": ppu.digest, "driver_abi": "plasma_swd:5"},))

    package = b"stand-in for the package of this simulated program"
    patch.setitem(programmer_identity.PACKAGES, "native-programmer", {
        "sha256": hashlib.sha256(package).hexdigest(), "size": len(package)})

    state = root / "manager"
    state.mkdir()
    ProgrammerPackages(state / "registry.json").keep(package)
    route = json.loads(native.ROUTE.read_text())
    (root / "route.json").write_text(json.dumps({**route, "route_id": ROUTE_ID}))
    CustomerRoutes(state / "bundle-programming-runs.json").add(root / "route.json")

    class Coordinator(VerifiedManagerBootstrapCoordinator):
        """The product's coordinator; only the paired connection is not a network."""
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.credentials.ppu_class = lambda alias: "physical" if alias == ALIAS else "unknown"

        def gateway_signer(self, _alias):
            return None

    for name in ("status", "deployment_record", "assets", "create_upload", "append_chunk",
                 "commit_upload", "start_deployment"):
        setattr(Coordinator, name, lambda _self, *args, _call=getattr(ppu, name): _call(*args))
    patch.setattr(bootstrap_server, "VerifiedManagerBootstrapCoordinator", Coordinator)

    (root / "manager.json").write_text(json.dumps({"manager": {
        "host": "127.0.0.1", "port": port, "request_timeout_s": 5.0, "poll_interval_s": 0.2,
        "observation_db_path": str(state / "observations.sqlite3"),
        "registry_state_path": str(state / "registry.json")}, "ppus": [
            {"alias": ALIAS, "endpoint": f"http://127.0.0.1:{ppu.http.server_address[1]}"}]}))
    catalog = Path(os.environ["PLASMA_PRODUCT_CATALOG_DIR"])
    CatalogSqliteShadowRepository(root / "catalog.sqlite3").seed_product_snapshot(
        catalog / "product.sqlite3", actor="native-project-stack", expected_revision=json.loads(
            (catalog / "product-revision.json").read_text())["revision_sha256"])
    patch.setenv("PLASMA_CATALOG_SQLITE_DB", str(root / "catalog.sqlite3"))

    def commands() -> None:
        print(json.dumps({"ready": True, "root": str(root)}), file=out, flush=True)
        for line in sys.stdin:
            word, _, value = line.strip().partition(" ")
            if word == "programmer":
                ppu.reported = "0" * 64 if value == "other" else ppu.digest
            elif word == "image":
                ppu._journal(**({"firmware_sha256": "0" * 64} if value == "other" else {}))
            elif word == "forget-package":
                ProgrammerPackages(state / "registry.json").remove("native-programmer")
            elif word == "fault":
                chip.fault(value)
            print(json.dumps({
                "programmer_sha256": ppu.digest, "fpga_image": ppu.loaded and ppu.loaded["image_id"], "active": ppu.active,
                "argvs": ppu.argvs + ppu.running[0].native_argvs,
                "flash_sha256": hashlib.sha256(chip.memory).hexdigest(),
                "gaps_us": sorted(set(native.gaps(chip)))[:3] if chip.log.exists() else [],
                "files": sorted(str(path.relative_to(state)) for path in state.rglob("*"))}),
                file=out, flush=True)
        try:
            ppu.close()
        finally:
            shutil.rmtree(root, ignore_errors=True)
            os._exit(0)

    threading.Thread(target=commands, daemon=True).start()
    with contextlib.redirect_stdout(sys.stderr):
        asgi.serve(load_manager_config(root / "manager.json"))


if __name__ == "__main__":
    main()
