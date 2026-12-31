"""Host-only: Console-driven Bundle programming via Manager (fake PPU / fake Provider).

No real PPU, Bootstrap, FPGA or DUT. Fakes model the existing Manager Bootstrap
coordinator and the PPU Gateway REST contract closely enough to exercise every
decision the Manager workflow makes.
"""
from __future__ import annotations

import base64
import hashlib
import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts"))
import ppu_unified_deployment  # noqa: E402

from plasma_manager import production_log  # noqa: E402
from plasma_manager import programmer_identity  # noqa: E402
from plasma_manager.programming import (  # noqa: E402
    ACK_TOKEN,
    CONFIRM_TOKEN,
    FROM_EVIDENCE,
    BundleProgrammingWorkflow,
    ProgrammingError,
    _receipt_from_job,
    _receipt_verdict,
    _site_worker_failure,
)
from plasma_manager.programming_batch import retry_eligibility, terminal_evidence  # noqa: E402
from plasma_manager.server import PPUOperationGate  # noqa: E402
from plasma_opf import bundle_v3, profile_v2  # noqa: E402
try:  # imported as tests.<module> by pytest, and by name from sibling tests
    from .event_log_fixture import crash_after, event, lines, stored_journal
except ImportError:
    from event_log_fixture import crash_after, event, lines, stored_journal  # noqa: E402

ROUTES = ROOT / "data/opf/programming-routes"
V01 = ROOT / "docs/evidence/bluepill-z2-flash-2026-10-27/firmware/plasma-blue-pill-cdc.bin"
ALIAS = "z2"
ICPN = "STM32F103C8T6"


def released_inventory():
    """The Platform Inventory of a PPU that runs the released Programmers."""
    return {"schema": "plasma.ppu.platform-inventory.v1", "components": [
        {"id": name, "installed": True, "detail": None,
         "programmer": {"version": "one", "admission_sha256": "a" * 64, "package_sha256": None,
                        "not_proved": ["package_sha256"], **pins[0]}}
        for name, pins in programmer_identity.TRUSTED.items()]}


class FakeCoordinator:
    inventory = property(lambda self: released_inventory())

    def __init__(self, *, active_sha=None, paired=True, authentication=None, b3_final="succeeded",
                 b3_raises=False, status_raises_after_b3=False):
        self.active_sha = active_sha
        self.paired = paired
        self.authentication = authentication
        self.b3_final = b3_final
        self.b3_raises = b3_raises
        self.status_raises_after_b3 = status_raises_after_b3
        self.calls: list[str] = []
        self.uploaded = bytearray()
        self.upload_sha = None
        self.deployment = None
        self.b3_body = None

    def status(self, alias):
        self.calls.append("status")
        if self.status_raises_after_b3 and self.b3_body is not None:
            raise TimeoutError("bootstrap status timed out")
        verdict = self.authentication or ("PROVEN" if self.paired else "NOT_PAIRED")
        return {"ok": True, "ppu_alias": alias,
                "pairing": {"paired": self.paired,
                                        "device_match": verdict == "PROVEN",
                                        "device_authenticated": verdict == "PROVEN",
                                        "authentication": verdict},
                "bootstrap": {"runtime": {"state": "runtime_active"},
                              "deployment": self.deployment,
                              "inventory": self.inventory,
                              "operation": {"operation_state": "IDLE"}}}

    def deployment_record(self, alias):
        return self.status(alias)["bootstrap"]["deployment"]

    def assets(self, alias):
        self.calls.append("assets")
        if self.active_sha is None:
            return {"schema": "plasma.ppu.active-assets.v1", "state": "EMPTY",
                    "asset_set_sha256": None, "ready": False}
        return {"schema": "plasma.ppu.active-assets.v1", "state": "ACTIVE",
                "asset_set_sha256": self.active_sha, "ready": False}

    def create_upload(self, alias, body):
        self.calls.append("B1_create")
        self.upload_sha = body["sha256"]
        self.upload_body = dict(body)
        if self.kept_upload is not None:
            return 200, {"upload": {"upload_id": "a" * 32, "state": "committed",
                                    "size": body["size"], "sha256": self.kept_upload or body["sha256"]}}
        return 201, {"upload": {"upload_id": "a" * 32, "state": "open"}}

    #: None: nothing kept; "": this archive is kept; other: another digest.
    kept_upload = None

    def append_chunk(self, alias, upload_id, body):
        self.calls.append("B1_chunk")
        part = base64.b64decode(body["data_base64"])
        assert body["offset"] == len(self.uploaded)
        assert hashlib.sha256(part).hexdigest() == body["sha256"]
        self.uploaded.extend(part)
        return 200, {"upload": {"upload_id": upload_id, "received_bytes": len(self.uploaded)}}

    def commit_upload(self, alias, upload_id):
        self.calls.append("B1_commit")
        digest = hashlib.sha256(bytes(self.uploaded)).hexdigest()
        return 200, {"upload": {"upload_id": upload_id, "state": "committed", "sha256": digest}}

    #: ADR-0004 plan answer (default: the loaded Image already fits the Job).
    fpga_plan = {"decision": "reuse", "code": "FPGA_LOADED_COMPATIBLE",
                 "asset_set_sha256": None, "image_id": "z2-swd-opp-v1"}
    fpga_switch_final = "succeeded"
    fpga_switch_raises = False

    def start_deployment(self, alias, body):
        if body.get("kind") == "fpga-resolve":
            calls = self.__dict__.setdefault("fpga_calls", [])
            calls.append(body)
            if "requirement" in body:
                assert set(body) == {"kind", "requirement"}
                plan = {**self.fpga_plan, "requirement": body["requirement"]}
                state = {"reuse": "fpga_reused", "switch": "fpga_planned",
                         "refuse": "fpga_refused"}[plan["decision"]]
                return 200, {"ok": True, "deployment": {
                    "transaction_id": "d" * 32, "kind": "fpga-resolve", "state": state,
                    "result": {"stage": "fpga_resolution_plan", "plan": plan}}}
            assert set(body) == {"kind", "plan_transaction_id", "asset_set_sha256"}
            assert body["plan_transaction_id"] == "d" * 32
            assert body["asset_set_sha256"] == self.fpga_plan["asset_set_sha256"]
            if self.fpga_switch_raises:
                raise self.fpga_switch_raises if isinstance(
                    self.fpga_switch_raises, Exception) else TimeoutError(
                    "FPGA switch response lost")
            tx = "f" * 32
            self.deployment = {"transaction_id": tx, "kind": "fpga-resolve",
                               "state": self.fpga_switch_final,
                               "result": ({"result": "PASS"}
                                          if self.fpga_switch_final == "succeeded" else None)}
            return 202, {"ok": True, "deployment": {"transaction_id": tx, "state": "queued"}}
        if "mode" not in body:
            self.calls.append("B2")
            assert set(body) == {"kind", "upload_id", "archive_sha256"}
            return 202, {"deployment": {"transaction_id": "b" * 32, "state": "admitted"}}
        self.calls.append("B3")
        assert body["mode"] == "activate" and body["fpga_load"] is False
        assert body["admission_transaction_id"] == "b" * 32
        self.b3_body = body
        if self.b3_raises:
            raise self.b3_raises if isinstance(self.b3_raises, Exception) else TimeoutError(
                "B3 response lost")
        tx = "c" * 32
        self.deployment = {"transaction_id": tx, "state": self.b3_final,
                           "result": {"result": "PASS"} if self.b3_final == "succeeded" else None}
        if self.b3_final == "succeeded":
            self.active_sha = body["archive_sha256"]
        return 202, {"deployment": {"transaction_id": tx, "state": "queued"}}


ROUTE_RESOURCE_SHA = bundle_v3.resource_set_sha256(bundle_v3.resource_set_descriptor(
    bundle_v3.load_route(ROUTES / "z2-site2-stm32f103c8t6-operations.json")))
#: Extra Resource Sets a test's fake PPU may hold (e.g. a Route that permits
#: an explicit Completion Policy), keyed by Resource Set SHA256.
EXTRA_RESOURCES: dict[str, dict] = {}


def resource_by_sha(sha):
    """The Resource Set a fake PPU re-derives from its Active Set, as the
    real SiteManager does: shipped Routes plus any a test registered."""
    if sha in EXTRA_RESOURCES:
        return EXTRA_RESOURCES[sha]
    for route in bundle_v3.load_routes(ROUTES):
        resource = bundle_v3.resource_set_descriptor(route)
        if bundle_v3.resource_set_sha256(resource) == sha:
            return resource
    return None


def register_resource(route) -> str:
    resource = bundle_v3.resource_set_descriptor(route)
    sha = bundle_v3.resource_set_sha256(resource)
    EXTRA_RESOURCES[sha] = resource
    return sha


def installed_capabilities(resource) -> profile_v2.Snapshot:
    provider = next(p["id"] for p in resource["packages"] if p["kind"] == "platform-provider")
    return profile_v2.installed_capabilities(provider, profile_v2.SINGLE_SESSION_PROCEDURES)


class LookupClock:
    """The Manager clock; a Job that is never found uses up its own lane's deadline."""

    def __init__(self):
        self.lane = threading.local()

    def __call__(self):
        return time.monotonic() + getattr(self.lane, "skipped", 0.0)

    def expire(self):
        self.lane.skipped = getattr(self.lane, "skipped", 0.0) + 1000.0


CLOCK = LookupClock()


class FakeGateway:
    """PPU Gateway fake. ``coordinator`` is the PPU's Active Set; the fake PPU
    reports the Resource identity it would derive (``resource_for``) and echoes
    the Binding it accepted, as the OFE-1B SiteManager does."""
    evidence_extra: dict = {}  # more keys in the evidence of a programming Job


    def __init__(self, *, image: bytes, safe_off=True, readback_ok=True,
                 post_status=202, post_raises=False, post_rejection_pre_dispatch=False,
                 busy=False, job_final="success",
                 status_target=ICPN, status_interface="openocd", coordinator=None, resource_for=None,
                 resources_state=None, status_raises=False, echo=True, ppu_id="z2-hil",
                 worker_refusal=None):
        self.image = image
        self.coordinator = coordinator
        self.resource_for = resource_for or (lambda _active: ROUTE_RESOURCE_SHA)
        self.resources_state = resources_state
        self.status_raises = status_raises
        self.echo = echo  # True, False (no echo) or a dict of tampered echo fields
        self.ppu_id = ppu_id
        self.safe_off = safe_off
        self.readback_ok = readback_ok
        self.post_status = post_status
        self.post_raises = post_raises
        #: The last POST got no answer and the PPU never shows its Job.
        self.never_found = False
        self.post_rejection_pre_dispatch = post_rejection_pre_dispatch
        self.busy = busy
        self.job_final = job_final
        self.status_target = status_target
        self.status_interface = status_interface
        # None: report the executed range truthfully; dict: override fields.
        self.flash_range: dict | None = None
        # programming / read Jobs: per-step evidence overrides and IC content.
        self.step_override: dict = {}
        self.drop_steps: tuple = ()
        self.read_data: bytes | None = None
        self.read_file_tamper = False
        self.downloads = 0
        self.posts: list[dict] = []
        # The real C-3 PPU shape of a definite Site Worker FAIL: Job ``error``,
        # empty ``details``, Worker result in ``error.context``. A dict tampers
        # ``site_worker_result`` (key "context" tampers the context instead).
        self.worker_failure: bool | dict = False
        # The real C-3 PPU shape of a refused ``run`` (site_worker_c3._refusal):
        # "denied" (TransportDenied), "failed_safe" (TransportFailed) or a dict
        # {"mode": ..., "safety": {tamper} | None, "context": {tamper}}.
        self.worker_refusal = worker_refusal
        self.polls = 0
        self.resource_reservation = None
        # Programming Profile v2: what the installed interface can run (None:
        # an interface without declared procedures) and receipt tampering.
        self.capabilities_override: dict | None | bool = False
        self.finalization_override: dict = {}

    def _finalization(self, post):
        intent = post.get("execution_intent") or {}
        requested = intent.get("target_finalization", "NO_RESET")
        return {"requested": requested,
                "execution": "NOT_REQUESTED" if requested == "NO_RESET" else "SUCCEEDED",
                "observed_target_state": "NOT_OBSERVED", **self.finalization_override}

    def _resp(self, status, payload):
        return status, {"Content-Type": "application/json"}, json.dumps(payload).encode()

    def relay(self, method, path, *, headers, body, timeout_s, max_response_bytes):
        if method == "GET" and path.endswith("/receipt") and self.never_found:
            CLOCK.expire()
            return self._resp(404, {"ok": False})
        if method == "GET" and path.endswith("/receipt"):
            status, response_headers, raw = self.relay("GET", "/api/status?job=" + self._job_id(),
                headers=headers, body=None, timeout_s=timeout_s, max_response_bytes=max_response_bytes)
            payload = json.loads(raw)
            payload["job"].update(stage_events=[], attempt_history=[],
                                  original_job_binding=self.posts[-1]["job_binding"])
            return self._resp(status, payload)
        if method == "POST" and path.endswith("/evidence-ack"):
            return self._resp(200, {"ok": True})
        if method == "POST" and path == "/api/resource-reservations":
            request = json.loads(body)
            if request["action"] == "acquire":
                if self.resource_reservation is not None:
                    return self._resp(409, {"ok": False})
                self.resource_reservation = {"state": "ACTIVE", **request["expected"],
                                             "owner_id": request["owner_id"],
                                             "token": "fake-reservation-token", "epoch": "fake-epoch"}
            elif (self.resource_reservation is None or
                  request["owner_id"] != self.resource_reservation["owner_id"] or
                  request.get("token") != self.resource_reservation["token"]):
                return self._resp(409, {"ok": False})
            if request["action"] == "release":
                self.resource_reservation = None
                return self._resp(200, {"reservation": {"state": "RELEASED"}})
            return self._resp(200, {"reservation": dict(self.resource_reservation)})
        if method == "GET" and path == "/api/health/ready":
            return self._resp(200, {"ok": True, "execution": "ready"})
        if method == "GET" and path == "/api/status":
            if self.status_raises:
                raise TimeoutError("status read lost")
            resources = self._resources()
            capabilities = resources.pop("execution_capabilities", None)
            response = {
                "ok": True,
                "ppu": {"ppu_id": self.ppu_id,
                        "execution": {"busy": self.busy, "active_job_count": 0},
                        "runtime_activation": {"active": False},
                        "active_resources": resources},
                "sites": [{"site_id": site, "enabled": True,
                           "state": "idle", "current_job_id": None, "queued_jobs": 0,
                           "interface": self.status_interface, "target": self.status_target,
                           "execution_capabilities": capabilities}
                          for site in range(1, 9)]}
            if self.resource_reservation is not None:
                response["ppu"]["resource_reservation"] = {
                    key: value for key, value in self.resource_reservation.items() if key != "token"}
            response["terminal_evidence"] = []
            if self.posts and type(self) is FakeGateway and not self.never_found:
                _, _, raw = self.relay("GET", "/api/status?job=" + self._job_id(),
                                       headers={}, body=None, timeout_s=1,
                                       max_response_bytes=1 << 20)
                job = json.loads(raw)["job"]
                if job["state"] in ("queued", "running"):
                    row = next(item for item in response["sites"]
                               if item["site_id"] == job["site_id"])
                    row["latest_job"] = job
                else:
                    response["terminal_evidence"].append(job)
            return self._resp(200, response)
        if method == "POST" and path == "/api/jobs":
            command = json.loads(body)
            assert len(command["jobs"]) == 1
            self.posts.append({**command["jobs"][0],
                               **{key: command[key] for key in ("image_asset", "asset_base64")
                                  if key in command}})
            if "job_id" in self.posts[-1]:
                self._job_id = lambda: self.posts[-1]["job_id"]
            self.never_found = self.post_raises
            if self.post_raises:
                raise TimeoutError("job POST response lost")
            if self.post_rejection_pre_dispatch:
                return self._resp(self.post_status, {"ok": False,
                    "submission_state": "not_dispatched",
                    "error": {"message": "validation rejected before Runtime dispatch"}})
            return self._resp(self.post_status, {"ok": True, "admissions": [{
                "site_id": self.posts[-1]["site_id"], "job_id": self._job_id(),
                "accepted": True, "job": {"job_id": self._job_id(),
                                           "site_id": self.posts[-1]["site_id"],
                                           "state": "queued"}}]})
        if method == "GET" and path.startswith("/api/status?job="):
            self.polls += 1
            post = self.posts[-1]
            sent = base64.b64decode(post["asset_base64"]) if "asset_base64" in post else self.image
            sha = hashlib.sha256(sent).hexdigest()
            # ``job_final`` may script one final state per submitted Job.
            final = (self.job_final if isinstance(self.job_final, str)
                     else self.job_final[min(len(self.posts), len(self.job_final)) - 1])
            state = "running" if self.polls == 1 else final
            binding = post["job_binding"]
            echo = None
            if self.echo:
                echo = {"job_binding_sha256": bundle_v3.sha256_hex(bundle_v3.canonical_json(binding)),
                        **{k: binding[k] for k in ("resource_set_sha256", "image_asset_sha256",
                                                   "operation", "range", "ppu_id", "site_id")},
                        **({"operations": binding["operations"]}
                           if "operations" in binding else {}),
                        "asset_set_sha256": self.coordinator.active_sha, "generation": 1}
                resource = resource_by_sha(binding["resource_set_sha256"])
                if resource is not None and "execution_intent" in post:
                    # The PPU's own Plan for this Job (SiteManager admission).
                    echo.update(profile_v2.managed_execution_identity(
                        resource, installed_capabilities(resource), job_id=self._job_id(),
                        job_binding=binding, asset_set_sha256=self.coordinator.active_sha,
                        target_finalization=post["execution_intent"]["target_finalization"]))
                if isinstance(self.echo, dict):
                    echo.update(self.echo)
            # A programming Job is addressed by its operations list.
            kind = post.get("operation", "programming")
            result = "PASS" if state == "success" else "FAIL"
            has_image = "asset_base64" in post
            address, length = binding["range"]["address"], binding["range"]["length"]
            output_files = []
            if kind == "programming":
                operations = post["operations"]
                steps = {}
                if "erase" in operations:
                    steps["erase"] = {"erase_address": address,
                                      "erase_length": -(-length // 1024) * 1024}
                    if operations == ["erase"]:
                        steps["erase"].update(blank_verified=True, bytes_verified=length)
                if "program" in operations:
                    steps["program"] = {"write_address": address, "bytes_written": length,
                                        "image_sha256": sha}
                if "verify" in operations:
                    steps["verify"] = {"verify_address": address, "bytes_verified": length,
                                       "readback_sha256": sha if self.readback_ok else "0" * 64}
                for name, change in self.step_override.items():
                    steps[name] = {**steps.get(name, {}), **change}
                for name in self.drop_steps:
                    steps.pop(name, None)
                evidence = {"result": result, "operations": operations, "steps": steps,
                            "finalization": self._finalization(post),
                            "safe_off": self.safe_off, **self.evidence_extra}
            else:
                data = self._read_bytes(length)
                evidence = {"result": result, "read_address": address, "read_length": length,
                            "bytes_read": length, "sha256": hashlib.sha256(data).hexdigest(),
                            "finalization": self._finalization(post),
                            "safe_off": self.safe_off}
                if state == "success":
                    output_files = ["/var/lib/plasma/output/job/read_SITE2_flash.bin"]
            error, details = None, {kind: evidence}
            if self.worker_failure and state in ("failed", "error"):
                error, details = self._worker_error(post, kind, binding), {}
            if self.worker_refusal and state in ("failed", "error", "cancelled", "timeout"):
                error, details = self._refusal_error(post, kind, binding), {}
            return self._resp(200, {"job": {
                "job_id": self._job_id(), "state": state,
                # The Site the Job was submitted for, not a fixed one: a Batch
                # walks several Sites of one PPU.
                "site_id": (self.posts[-1].get("site_id", 2) if self.posts else 2),
                "operation": kind, "stage": "verify", "progress_percent": 50,
                "job_binding": echo,
                "result": {"state": state, "image_sha256": sha if has_image else None,
                           "image_size": len(sent) if has_image else 0,
                           "attempts": 1, "elapsed_ms": 10000, "error": error,
                           "output_files": output_files,
                           "details": details}}})
        if method == "GET" and path.endswith("/files/read_SITE2_flash.bin"):
            self.downloads += 1
            length = self.posts[-1]["job_binding"]["range"]["length"]
            data = self._read_bytes(length)
            if self.read_file_tamper:
                data = b"X" + data[1:]
            return 200, {"Content-Type": "application/octet-stream"}, data
        raise AssertionError(f"unexpected Gateway call {method} {path}")

    def _worker_error(self, post, kind, binding):
        site = post.get("site_id", 2)
        tamper = dict(self.worker_failure) if isinstance(self.worker_failure, dict) else {}
        context_tamper = tamper.pop("context", {})
        worker = {"site": site, "operation": kind, "adapter": "z2-abi5-swd-openocd5088",
                  "result": "FAIL", "code": "VERIFY_MISMATCH", "failed_step": "verify",
                  "openocd_rc": 0, "readback_sha256": "0" * 64,
                  "finalization": {**self._finalization(post), "execution": (
                      "NOT_REQUESTED" if self._finalization(post)["requested"] == "NO_RESET"
                      else "NOT_EXECUTED")},
                  "safe_off": self.safe_off,
                  "safe_off_evidence": {"admission_revoked": True, "marker_present": True,
                                        "termination_reason": None}, **tamper}
        context = {"job_id": self._job_id(), "site_id": site, "icpn": ICPN,
                   **({"operation": kind, "operations": post["operations"],
                       "address": binding["range"]["address"],
                       "length": binding["range"]["length"]} if kind == "programming" else {}),
                   "site_worker_result": worker, **context_tamper}
        return {"error_code": "E5002", "error_type": "INTERFACE_FAILURE",
                "message": "C-3 programming failed: VERIFY_MISMATCH", "recoverable": True,
                "failure_source": "infrastructure", "site_id": site,
                "job_id": self._job_id(), "operation": kind, "retry_count": 0,
                "context": context}

    def _refusal_error(self, post, kind, binding):
        site = post.get("site_id", 2)
        spec = (dict(self.worker_refusal) if isinstance(self.worker_refusal, dict)
                else {"mode": self.worker_refusal})
        denied = spec["mode"] == "denied"
        code = ("ADMISSION_DENIED:PROC_SCAN_INCOMPLETE:PROC_VISIBILITY_DENIED:5704:MAPS:"
                "ProcessLookupError" if denied else "OPERATION_TIMEOUT")
        full = ("TRANSPORT_DENIED:" if denied else "OPERATION_FAILED_SAFE:") + code
        safety = {"schema": "plasma.ppu.site-safety.v1",
                  "class": "PRE_HARDWARE_DENIED" if denied else "FAILED_SAFE_OFF_VERIFIED",
                  "job_id": self._job_id(), "session_id": "5" * 32, "site": site,
                  "operation": kind, "stage": "run", "code": code,
                  "hardware_touched": not denied, "safe_off": None if denied else True}
        if spec.get("safety", {}) is None:
            safety = None
        else:
            safety.update(spec.get("safety") or {})
        context = {"site_worker_stage": "run", "site_worker_code": full,
                   "outcome_unknown": False, "job_id": self._job_id(), "site_id": site,
                   "icpn": ICPN, "operation": kind,
                   **({"operations": post["operations"], "address": binding["range"]["address"],
                       "length": binding["range"]["length"]} if kind == "programming" else {}),
                   **({"site_worker_safety": safety} if safety is not None else {}),
                   **spec.get("context", {})}
        return {"error_code": "E5002", "error_type": "INTERFACE_FAILURE",
                "message": "C-3 Site Worker run refused: " + full,
                "recoverable": not denied, "failure_source": "infrastructure",
                "site_id": site, "job_id": self._job_id(), "operation": kind,
                "retry_count": 0, "context": context}

    def _job_id(self):
        # Every submitted Job has its own identity.
        return "job-20261109-120000-%08x" % (0x0123abcd + len(self.posts) - 1)

    def _read_bytes(self, length):
        return (self.read_data if self.read_data is not None else bytes(range(256)) * 300)[:length]

    def _executed_range(self, binding):
        address, length = binding["range"]["address"], binding["range"]["length"]
        executed = {"load_address": address, "erase_address": address,
                    "erase_length": -(-length // 1024) * 1024, "write_address": address,
                    "verify_address": address, "readback_address": address}
        return executed if self.flash_range is None else {**executed, **self.flash_range}

    def _resources(self):
        if self.resources_state is not None:
            return self.resources_state
        active = self.coordinator.active_sha if self.coordinator else None
        if active is None:
            return {"state": "UNAVAILABLE", "reason": "ASSET_SET_RESOURCE_NOT_ACTIVE"}
        sha = self.resource_for(active)
        report = {"state": "VERIFIED", "asset_set_sha256": active, "generation": 1,
                  "resource_set_sha256": sha}
        resource = resource_by_sha(sha)
        if self.capabilities_override is not False:
            report["execution_capabilities"] = self.capabilities_override
        elif resource is not None:
            report["execution_capabilities"] = installed_capabilities(resource).data
        return report


class FakeRegistry:
    def __init__(self, lifecycle="commissioned"):
        self.lifecycle = lifecycle

    def record_by_alias(self, alias):
        if alias != ALIAS:
            return None
        return SimpleNamespace(alias=ALIAS, endpoint="http://192.0.2.10:18080",
                               lifecycle=self.lifecycle)


def image() -> bytes:
    return V01.read_bytes()


#: The PPU's Active Set already carries the Route's Resources: since U2 a
#: plan never activates (a Batch activates before its Reservation, U1).
ACTIVE_SET_SHA = "e" * 64


def make(tmp_path, *, coordinator=None, gateway=None, registry=None, journal=True):
    coordinator = coordinator or FakeCoordinator(active_sha=ACTIVE_SET_SHA)
    gateway = gateway or FakeGateway(image=image())
    if gateway.coordinator is None:
        gateway.coordinator = coordinator
    workflow = BundleProgrammingWorkflow(
        coordinator=coordinator, registry=registry or FakeRegistry(),
        gateway_client_factory=lambda endpoint, timeout: gateway,
        gate=PPUOperationGate(), request_timeout_s=5.0, routes_root=ROUTES,
        journal_path=(tmp_path / "runs.json") if journal else None,
        sleep=lambda _s: None, spawn=lambda target: target(), poll_interval_s=0.0,
        monotonic=CLOCK)
    workflow.start = _batch_owned_start(workflow)
    return workflow, coordinator, gateway


TEST_BATCH = "test-batch"


def _batch_owned_start(workflow):
    """U7: the Manager submits a Job only under its Batch Resource Reservation.
    A test that drives one run directly starts it the way a one-run Batch
    does: reserve the plan's Resources on the PPU, then start under that owner.
    If the PPU refuses the Reservation, the run is BLOCKED, as in production."""
    start = workflow.start

    def started(alias, body, *, execution_owner_id=None, **kwargs):
        if execution_owner_id is None:
            execution_owner_id = TEST_BATCH
            plan = workflow._plans.get(body.get("plan_id")) if isinstance(body, dict) else None
            if plan is not None and workflow._batch_session(alias, TEST_BATCH) is None:
                try:
                    workflow.begin_batch_resource(
                        alias, TEST_BATCH, plan.payload["resource"]["resource_set_sha256"], plan.site)
                except Exception:  # noqa: BLE001 - refused: the run is then BLOCKED
                    pass
        return start(alias, body, execution_owner_id=execution_owner_id, **kwargs)
    return started


def plan_body(raw: bytes | None = None, site: int = 2, icpn: str = ICPN,
              operation: str = "programming"):
    raw = image() if raw is None else raw
    return {"icpn": icpn, "site_id": site,
            **({"operations": ["erase", "program", "verify"]} if operation == "programming"
               else {"operation": operation}),
            "image_base64": base64.b64encode(raw).decode(), "image_filename": "app.bin"}


def run_once(workflow):
    planned = workflow.plan(ALIAS, plan_body())["plan"]
    started = workflow.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
    return planned, workflow.run_status(ALIAS, started["run"]["run_id"])["run"]


def test_shared_writer_reproducibly_emits_site_independent_bundle_v3():
    route = bundle_v3.load_route(ROUTES / "z2-site2-stm32f103c8t6-operations.json")
    def make_bundle():
        return bundle_v3.build_image_bundle(
            route, image(), image_filename="plasma-blue-pill-cdc.bin",
            asset_package_id="bluepill-cdc-fw-v01", bundle_name="bluepill-site2-fw-v01")

    built, again = make_bundle(), make_bundle()
    assert built.archive == again.archive
    assert built.archive_sha256 == again.archive_sha256 == hashlib.sha256(built.archive).hexdigest()
    # Historical Bundle A used Provider Capability v1 with a physical Site allowlist.
    # Under Replace-by-Default, v2 bytes and identity MUST change rather than be reused.
    assert built.archive_sha256 != "71e9a044c7f45d0f6e608c2727961f6ada220b483225bd20b928bf06f289946a"


def test_user_bundle_is_canonical_and_verifiable(tmp_path):
    route = bundle_v3.load_route(ROUTES / "z2-site2-stm32f103c8t6-operations.json")
    built = bundle_v3.build_user_image_bundle(route, image(), filename="../evil name.bin")
    again = bundle_v3.build_user_image_bundle(route, image(), filename="../evil name.bin")
    assert built.archive == again.archive
    assert built.image_filename == "image.bin"
    path = tmp_path / "user.zip"
    path.write_bytes(built.archive)
    verified = ppu_unified_deployment.verify_host_only_bundle(
        path, expected_sha256=built.archive_sha256, target_profile=route.target)
    assert [p.kind for p in verified.packages] == [
        "platform-provider", "programming-profile", "firmware-asset"]




def test_already_active_skips_b1_b2_b3(tmp_path):
    route = bundle_v3.load_route(ROUTES / "z2-site2-stm32f103c8t6-operations.json")
    sha = bundle_v3.build_user_image_bundle(route, image(), filename="app.bin").archive_sha256
    workflow, coord, gateway = make(tmp_path, coordinator=FakeCoordinator(active_sha=sha))
    planned, run = run_once(workflow)
    assert planned["activation_required"] is False
    assert run["outcome"] == "PASS"
    assert not {"B1_create", "B2", "B3"} & set(coord.calls)
    assert len(gateway.posts) == 1
    assert [s["step"] for s in run["steps"]] == [
        "PREFLIGHT", "RESOURCE_REUSE", "PROGRAMMING_SUBMIT", "VERIFY_RECEIPT"]




def test_running_job_is_polled_at_the_job_interval(tmp_path):
    """The Job end is observed within the short Job interval; the general
    (B3 deployment) interval is unchanged."""
    route = bundle_v3.load_route(ROUTES / "z2-site2-stm32f103c8t6-operations.json")
    sha = bundle_v3.build_user_image_bundle(route, image(), filename="app.bin").archive_sha256
    workflow, _coord, gateway = make(tmp_path, coordinator=FakeCoordinator(active_sha=sha))
    slept = []
    workflow.sleep = slept.append
    _planned, run = run_once(workflow)
    assert run["outcome"] == "PASS"
    assert gateway.polls >= 2 and slept and set(slept) == {1.0}


def test_binding_echo_with_a_different_range_is_not_confirmed(tmp_path):
    route = bundle_v3.load_route(ROUTES / "z2-site2-stm32f103c8t6-operations.json")
    sha = bundle_v3.build_user_image_bundle(route, image(), filename="app.bin").archive_sha256
    gateway = FakeGateway(image=image(),
                          echo={"range": {"address": 0x08000400, "length": len(image())}})
    workflow, _coord, gateway = make(tmp_path, coordinator=FakeCoordinator(active_sha=sha),
                                     gateway=gateway)
    _planned, run = run_once(workflow)
    assert run["outcome"] == "FAIL" and "JOB_BINDING_NOT_CONFIRMED" in json.dumps(run)


@pytest.mark.parametrize("body, code", [
    (plan_body(icpn="STM32F407VGT6"), "programming_route_not_found"),
    (plan_body(site=65), "invalid_request"),
    (plan_body(raw=b"\x00" * (65536 + 1)), "bundle_incompatible"),
])
def test_incompatible_selection_never_touches_ppu(tmp_path, body, code):
    workflow, coord, gateway = make(tmp_path)
    with pytest.raises(ProgrammingError) as caught:
        workflow.plan(ALIAS, body)
    assert caught.value.code == code
    assert coord.calls == [] and gateway.posts == []


def test_site1_and_site2_share_one_ic_resource_without_a_site_route(tmp_path):
    workflow, _coordinator, _gateway = make(tmp_path)
    site1 = workflow.plan(ALIAS, plan_body(site=1))["plan"]
    site2 = workflow.plan(ALIAS, plan_body(site=2))["plan"]
    assert site1["site_id"] == 1 and site2["site_id"] == 2
    assert site1["resource"]["resource_set_sha256"] == site2["resource"]["resource_set_sha256"]
    assert site1["job_binding"]["site_id"] == 1
    assert site2["job_binding"]["site_id"] == 2
    assert site1["job_binding_sha256"] != site2["job_binding_sha256"]



def test_previously_selected_ic_is_not_a_site_allowlist(tmp_path):
    """Host-only: ready Sites 1/2 reuse one Profile despite stale Site target."""
    route = bundle_v3.load_route(ROUTES / "z2-site2-stm32f103c8t6-operations.json")
    active_sha = bundle_v3.build_user_image_bundle(
        route, image(), filename="app.bin").archive_sha256
    gateway = FakeGateway(image=image(), status_target="LEGACY_SITE_TARGET")
    workflow, coordinator, gateway = make(
        tmp_path, coordinator=FakeCoordinator(active_sha=active_sha), gateway=gateway)

    bindings = []
    for site_id in (1, 2):
        planned = workflow.plan(ALIAS, plan_body(site=site_id))["plan"]
        assert planned["activation_required"] is False
        assert planned["site_id"] == site_id
        started = workflow.start(
            ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
        run = workflow.run_status(ALIAS, started["run"]["run_id"])["run"]
        assert run["outcome"] == "PASS", run
        bindings.append(planned["job_binding_sha256"])

    assert bindings[0] != bindings[1]
    assert [post["site_id"] for post in gateway.posts] == [1, 2]
    assert all(post["target"] == ICPN for post in gateway.posts)
    assert not {"B1_create", "B2", "B3"} & set(coordinator.calls)


def test_route_interface_mismatch_blocks_before_b1_b2_b3(tmp_path):
    """Host-only: an FPGAInterface alone cannot satisfy an OpenOCD Profile."""
    gateway = FakeGateway(image=image(), status_interface="fpga")
    workflow, coordinator, gateway = make(tmp_path, gateway=gateway)
    planned = workflow.plan(ALIAS, plan_body(site=1))["plan"]
    assert planned["activation_required"] is False
    started = workflow.start(
        ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
    run = workflow.run_status(ALIAS, started["run"]["run_id"])["run"]
    assert run["outcome"] == "FAIL"
    assert run["reason"] == "SITE_INTERFACE_NOT_READY"
    assert gateway.posts == []
    assert not {"B1_create", "B2", "B3"} & set(coordinator.calls)


def test_missing_or_consumed_plan_is_bundle_missing(tmp_path):
    workflow, _coord, gateway = make(tmp_path)
    with pytest.raises(ProgrammingError) as caught:
        workflow.start(ALIAS, {"plan_id": "f" * 32, "confirm": CONFIRM_TOKEN})
    assert caught.value.code == "programming_plan_not_found"
    planned = workflow.plan(ALIAS, plan_body())["plan"]
    workflow.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
    with pytest.raises(ProgrammingError) as again:  # duplicate submit of the same plan
        workflow.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
    assert again.value.code == "programming_plan_not_found"
    assert len(gateway.posts) == 1


def test_sixty_four_pending_plans_are_not_evicted_and_capacity_fails_closed(tmp_path):
    from plasma_manager.programming import MAX_SITES_PER_BATCH

    workflow, _coord, gateway = make(tmp_path)
    # Exercise the actual Plan journal/cache, holding all admissions before
    # Start as the concurrent Batch lanes can do under contention.
    assert MAX_SITES_PER_BATCH == 64
    plans = [workflow.plan(ALIAS, plan_body())["plan"]
             for _ in range(MAX_SITES_PER_BATCH)]
    ids = {plan["plan_id"] for plan in plans}
    assert len(ids) == 64 and set(workflow._plans) == ids
    with pytest.raises(ProgrammingError) as capacity:
        workflow.plan(ALIAS, plan_body())
    assert capacity.value.code == "programming_plan_capacity"
    assert set(workflow._plans) == ids
    assert gateway.posts == []

    first = plans[0]["plan_id"]
    workflow.start(ALIAS, {"plan_id": first, "confirm": CONFIRM_TOKEN})
    assert set(workflow._plans) == ids - {first}
    assert len(gateway.posts) == 1
    with pytest.raises(ProgrammingError) as consumed:
        workflow.start(ALIAS, {"plan_id": first, "confirm": CONFIRM_TOKEN})
    assert consumed.value.code == "programming_plan_not_found"
    assert len(gateway.posts) == 1
    replacement = workflow.plan(ALIAS, plan_body())["plan"]
    assert set(workflow._plans) == (ids - {first}) | {replacement["plan_id"]}


def test_duplicate_run_while_in_progress_is_rejected(tmp_path):
    pending: list = []
    workflow, _coord, gateway = make(tmp_path)
    workflow.spawn = pending.append  # hold the first run before it executes
    first = workflow.plan(ALIAS, plan_body())["plan"]
    second = workflow.plan(ALIAS, plan_body())["plan"]
    workflow.start(ALIAS, {"plan_id": first["plan_id"], "confirm": CONFIRM_TOKEN})
    with pytest.raises(ProgrammingError) as caught:
        workflow.start(ALIAS, {"plan_id": second["plan_id"], "confirm": CONFIRM_TOKEN})
    assert caught.value.code == "programming_run_in_progress"
    pending[0]()
    assert len(gateway.posts) == 1


def test_confirmation_is_mandatory(tmp_path):
    workflow, _coord, gateway = make(tmp_path)
    planned = workflow.plan(ALIAS, plan_body())["plan"]
    with pytest.raises(ProgrammingError) as caught:
        workflow.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": "yes"})
    assert caught.value.code == "confirmation_required" and gateway.posts == []


def test_job_post_timeout_is_outcome_unknown_and_latches_without_retry(tmp_path):
    gateway = FakeGateway(image=image(), post_raises=True)
    workflow, _coord, _ = make(tmp_path, gateway=gateway)
    _planned, run = run_once(workflow)
    assert run["outcome"] == "OUTCOME_UNKNOWN"
    assert run["reason"] == "JOB_SUBMISSION_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT"
    assert len(gateway.posts) == 1
    planned = workflow.plan(ALIAS, plan_body())["plan"]
    with pytest.raises(ProgrammingError) as caught:
        workflow.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
    assert caught.value.code == "programming_outcome_unknown_unresolved"
    assert len(gateway.posts) == 1
    workflow.acknowledge(ALIAS, run["run_id"], {"acknowledge": ACK_TOKEN})
    gateway.post_raises = False
    workflow.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
    assert len(gateway.posts) == 2  # only after explicit operator acknowledgement








def test_safe_off_failure_is_reported_as_distinct_fail(tmp_path):
    gateway = FakeGateway(image=image(), safe_off=False, job_final="failed")
    workflow, _c, _ = make(tmp_path, gateway=gateway)
    _planned, run = run_once(workflow)
    assert run["outcome"] == "FAIL" and run["reason"] == "SAFE_OFF_NOT_VERIFIED"
    assert run["receipt"]["safe_off"] is False and len(gateway.posts) == 1


@pytest.mark.parametrize("operations", [None, ["verify"], ["erase", "program", "verify"]])
def test_definite_site_worker_fail_keeps_its_safe_off_observation(tmp_path, operations):
    """WP-07 step 6b: the PPU reports a Site Worker FAIL as a Job ``error``
    with the SAFE_OFF observation in ``error.context.site_worker_result``."""
    if operations is None:
        gateway = FakeGateway(image=image(), job_final="error")
        workflow, _c, _ = make(tmp_path, gateway=gateway)
        planned = workflow.plan(ALIAS, plan_body())["plan"]
    else:
        workflow, _c, gateway = ops_workflow(tmp_path, job_final="error")
        planned = workflow.plan(ALIAS, ops_body(operations))["plan"]
    gateway.worker_failure = True
    started = workflow.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
    run = workflow.run_status(ALIAS, started["run"]["run_id"])["run"]
    receipt = run["receipt"]
    assert run["outcome"] == "FAIL" and run["reason"] == "JOB_NOT_SUCCESS", run
    assert receipt["safe_off"] is True and receipt["flash_result"] == "FAIL"
    assert receipt["safe_off_source"] == "site_worker_failure"
    assert receipt["error"]["context"]["site_worker_result"]["code"] == "VERIFY_MISMATCH"
    failed = [s for s in run["steps"] if s["step"] == "VERIFY_RECEIPT"][0]["failed_checks"]
    assert "SAFE_OFF_NOT_VERIFIED" not in failed
    assert len(gateway.posts) == 1


@pytest.mark.parametrize("tamper", [
    {"safe_off": False},
    {"safe_off": None},
    {"safe_off": "true"},
    {"result": "PASS"},
    {"site": 1},
    {"site": True},
    {"operation": "flash_cycle"},
    {"context": {"outcome_unknown": True}},
    {"context": {"site_id": 1}},
    {"context": {"job_id": "job-other"}},
    {"context": {"operation": "read"}},
    {"context": {"site_worker_result": "FAIL"}},
])
def test_site_worker_fail_without_matching_proof_is_not_safe_off(tmp_path, tamper):
    workflow, _c, gateway = ops_workflow(tmp_path, job_final="error")
    gateway.worker_failure = tamper
    planned = workflow.plan(ALIAS, ops_body(["verify"]))["plan"]
    started = workflow.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
    run = workflow.run_status(ALIAS, started["run"]["run_id"])["run"]
    assert run["outcome"] == "FAIL" and run["reason"] == "SAFE_OFF_NOT_VERIFIED", run
    assert run["receipt"]["safe_off"] in (None, False)


def test_worker_failure_proof_never_rescues_a_job_reported_success(tmp_path):
    # Only a terminal failure may use the error context; details stay the
    # only evidence for a success claim.
    workflow, _c, gateway = ops_workflow(tmp_path, safe_off=False)
    gateway.worker_failure = True
    planned = workflow.plan(ALIAS, ops_body(["verify"]))["plan"]
    started = workflow.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
    run = workflow.run_status(ALIAS, started["run"]["run_id"])["run"]
    assert run["reason"] == "SAFE_OFF_NOT_VERIFIED"
    assert run["receipt"]["safe_off_source"] == "job_details"


def _ppu_failed_job(**change):
    worker = {"site": 1, "operation": "programming", "result": "FAIL",
              "code": "VERIFY_MISMATCH", "safe_off": True}
    context = {"job_id": "job-1", "site_id": 1, "operation": "programming",
               "site_worker_result": worker}
    error = {"job_id": "job-1", "site_id": 1, "context": context}
    result = {"state": "error", "attempts": 1, "details": {}, "error": error}
    job = {"job_id": "job-1", "state": "error", "site_id": 1, "operation": "programming",
           "result": result}
    for path, value in change.items():
        *parents, key = path.split(".")
        target = {"job": job, "result": result, "error": error, "context": context,
                  "worker": worker}[parents[0]] if parents else job
        target[key] = value
    return job, result


@pytest.mark.parametrize("change", [
    {"job.state": "success"}, {"job.state": "cancelled"}, {"result.state": "success"},
    {"result.attempts": 2}, {"result.attempts": True},
    {"job.job_id": None}, {"error.job_id": "job-2"}, {"context.job_id": "job-2"},
    {"job.site_id": 2}, {"error.site_id": 2}, {"context.site_id": 2}, {"worker.site": 2},
    {"job.operation": "read"}, {"context.operation": "read"}, {"worker.operation": "read"},
    {"context.outcome_unknown": True}, {"worker.result": "PASS"}, {"worker.safe_off": 1},
    {"context.site_worker_result": None}, {"error.context": None}, {"result.error": None},
])
def test_site_worker_failure_requires_every_identity(change):
    run, plan = SimpleNamespace(site=1), SimpleNamespace(operation="programming")
    job, result = _ppu_failed_job()
    assert _site_worker_failure(run, plan, job, result)["safe_off"] is True
    job, result = _ppu_failed_job(**change)
    assert _site_worker_failure(run, plan, job, result) == {}


def test_readback_mismatch_fails(tmp_path):
    gateway = FakeGateway(image=image(), readback_ok=False)
    workflow, _c, _ = make(tmp_path, gateway=gateway)
    _planned, run = run_once(workflow)
    assert run["outcome"] == "FAIL" and run["reason"] == "VERIFY_EVIDENCE_MISMATCH"


def test_job_rejected_by_ppu_is_definitive_fail(tmp_path):
    gateway = FakeGateway(image=image(), post_status=409, post_rejection_pre_dispatch=True)
    workflow, _c, _ = make(tmp_path, gateway=gateway)
    _planned, run = run_once(workflow)
    assert run["outcome"] == "FAIL" and run["reason"] == "JOB_SUBMISSION_REJECTED_HTTP_409"


def test_busy_site_blocks_before_any_write(tmp_path):
    gateway = FakeGateway(image=image(), busy=True)
    workflow, coord, _ = make(tmp_path, gateway=gateway)
    _planned, run = run_once(workflow)
    # A lease held with no owner evidence of this run: another owner.
    assert run["outcome"] == "FAIL" and run["reason"] == "PPU_BUSY"
    assert "B1_create" not in coord.calls and gateway.posts == []


@pytest.mark.parametrize("case, code", [
    ("unpaired", "bootstrap_pairing_required"),
    ("not_commissioned", "ppu_not_enabled"),
    ("unknown_alias", "ppu_not_found"),
])
def test_permission_denied(tmp_path, case, code):
    coord = FakeCoordinator(paired=case != "unpaired")
    registry = FakeRegistry(lifecycle="pending" if case == "not_commissioned" else "commissioned")
    workflow, _c, gateway = make(tmp_path, coordinator=coord, registry=registry)
    alias = "other" if case == "unknown_alias" else ALIAS
    with pytest.raises(ProgrammingError) as caught:
        workflow.plan(alias, plan_body())
    assert caught.value.code == code and gateway.posts == []


@pytest.mark.parametrize("verdict, code", [
    ("REJECTED", "bootstrap_authentication_rejected"),
    ("UNAVAILABLE", "bootstrap_authentication_unavailable"),
    ("UNKNOWN", "bootstrap_authentication_invalid"),
])
def test_authentication_verdict_blocks_before_job(tmp_path, verdict, code):
    coord = FakeCoordinator(authentication=verdict)
    workflow, _c, gateway = make(tmp_path, coordinator=coord)
    with pytest.raises(ProgrammingError) as caught:
        workflow.plan(ALIAS, plan_body())
    assert caught.value.code == code and gateway.posts == []


@pytest.mark.parametrize("change", ["none", "reservation_changed", "generation",
                                    "reservation_expired", "other_ppu"])
def test_plan_reuses_only_same_reservation_and_controller_proof(tmp_path, change):
    from types import SimpleNamespace

    workflow, coord, gateway = make(tmp_path)
    device_id = "ppu-device-0123456789abcdef"
    current_generation = {"value": 1}
    coord.credentials = SimpleNamespace(public_state=lambda _alias: {
        "device_id": device_id, "controller_generation": current_generation["value"],
        "controller_id": "controller"})
    original_status = coord.status

    def status(alias):
        result = original_status(alias)
        result["pairing"].update(device_id=device_id, controller_generation=1,
                                 controller_id="controller")
        return result

    coord.status = status
    workflow.begin_batch_resource(ALIAS, TEST_BATCH, ROUTE_RESOURCE_SHA, 2)
    reservation = workflow._batch_session(ALIAS, TEST_BATCH)["reservation"]
    evidence = {"owner_id": TEST_BATCH, "alias": ALIAS, "site": 2,
                "platform": status(ALIAS),
                "platform_reservation": (reservation["token"], reservation["epoch"])}
    coord.calls.clear()
    if change == "reservation_changed":
        reservation["epoch"] = "changed"
    elif change == "generation":
        current_generation["value"] = 2
    elif change == "reservation_expired":
        workflow._batch_resources.pop((TEST_BATCH, ALIAS))
    elif change == "other_ppu":
        evidence["alias"] = "another-ppu"
    workflow.plan(ALIAS, plan_body(), evidence=evidence)
    assert coord.calls.count("status") == (0 if change == "none" else 1)
    assert gateway.posts == []


def test_manager_restart_before_intent_is_provably_unsent_and_not_latched(tmp_path):
    """R3: no RUN.INTENT, no Job POST; the restart concludes BLOCKED."""
    pending: list = []
    workflow, coord, gateway = make(tmp_path)
    workflow.spawn = pending.append
    planned = workflow.plan(ALIAS, plan_body())["plan"]
    started = workflow.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
    restarted, _c, _g = make(tmp_path, coordinator=coord, gateway=gateway)
    run = restarted.run_status(ALIAS, started["run"]["run_id"])["run"]
    assert (run["outcome"], run["reason"]) == ("BLOCKED", "MANAGER_RESTARTED_BEFORE_SUBMISSION")
    assert gateway.posts == []


def test_manager_restart_mid_run_is_outcome_unknown_and_latched(tmp_path):
    workflow, coord, gateway = make(tmp_path)
    _planned, started = run_once(workflow)
    crash_after(tmp_path, event("RUN.INTENT"))                   # died right after INTENT
    started = {"run": started}
    restarted, _c, _g = make(tmp_path, coordinator=coord, gateway=gateway)
    run = restarted.run_status(ALIAS, started["run"]["run_id"])["run"]
    assert run["outcome"] == "OUTCOME_UNKNOWN" and run["reason"] == "MANAGER_RESTARTED_DURING_RUN"
    planned = restarted.plan(ALIAS, plan_body())["plan"]
    with pytest.raises(ProgrammingError) as caught:
        restarted.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
    assert caught.value.code == "programming_outcome_unknown_unresolved"


@pytest.mark.parametrize("boundary, expected_posts", [("before_send", 0),
                                                      ("after_send_before_ack", 1)])
def test_durable_intent_crash_boundaries_never_resubmit(tmp_path, boundary, expected_posts):
    workflow, coord, gateway = make(tmp_path)
    if boundary == "before_send":
        relay = gateway.relay

        def lost_before_send(method, path, **kwargs):
            if method == "POST" and path == "/api/jobs":
                journal = stored_journal((tmp_path / "runs.json"))
                job_id = json.loads(kwargs["body"])["jobs"][0]["job_id"]
                assert any(run["job"]["job_id"] == job_id for run in journal["runs"])
                raise TimeoutError("Manager stopped before transport send")
            return relay(method, path, **kwargs)

        gateway.relay = lost_before_send
    else:
        persist = workflow._emit_locked
        failed = False

        def lost_ack(*args, **kwargs):
            nonlocal failed
            if (not failed and any((item.job or {}).get("state") == "queued"
                                   for item in workflow._runs.values())):
                failed = True
                assert len(gateway.posts) == 1
                raise OSError("Manager stopped before ACK persistence")
            return persist(*args, **kwargs)

        workflow._emit_locked = lost_ack
    _planned, run = run_once(workflow)
    assert run["outcome"] == "OUTCOME_UNKNOWN"
    assert len(gateway.posts) == expected_posts
    restarted, _, _ = make(tmp_path, coordinator=coord, gateway=gateway)
    restored = restarted.run_status(ALIAS, run["run_id"])["run"]
    assert restored["outcome"] == "OUTCOME_UNKNOWN"
    assert restored["job"]["job_id"] == run["job"]["job_id"]
    assert len(gateway.posts) == expected_posts


def test_route_root_missing_is_explicit_unavailable(tmp_path):
    workflow, _c, _g = make(tmp_path)
    workflow.routes_root = tmp_path / "absent"
    with pytest.raises(ProgrammingError) as caught:
        workflow.plan(ALIAS, plan_body())
    assert caught.value.code == "programming_routes_unavailable"


# ----------------------------------------------------------------- OFE-1B Gate 1
def other_image() -> bytes:
    return image()[:-16] + b"OFE1B-FIRMWARE-B"


def plan_run(workflow, body):
    planned = workflow.plan(ALIAS, body)["plan"]
    started = workflow.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
    return planned, workflow.run_status(ALIAS, started["run"]["run_id"])["run"]


def test_same_resources_firmware_a_then_b_without_b1_b2_b3(tmp_path):
    workflow, coord, gateway = make(tmp_path)
    plan_a, run_a = plan_run(workflow, plan_body(image()))
    assert run_a["outcome"] == "PASS" and plan_a["activation_required"] is False
    gateway.polls = 0
    plan_b, run_b = plan_run(workflow, plan_body(other_image()))
    assert run_b["outcome"] == "PASS", run_b
    # Firmware B: same Resource SHA, different Image SHA, no B1/B2/B3, no FPGA load.
    assert plan_b["activation_required"] is False and plan_b["resource"]["reuse"] is True
    assert not {"B1_create", "B2", "B3"} & set(coord.calls)
    assert plan_a["resource"]["resource_set_sha256"] == plan_b["resource"]["resource_set_sha256"]
    assert plan_a["image_asset"]["sha256"] != plan_b["image_asset"]["sha256"]
    assert plan_a["bundle"]["archive_sha256"] != plan_b["bundle"]["archive_sha256"]
    assert coord.active_sha == ACTIVE_SET_SHA  # the Active Set is untouched
    assert plan_b["fpga_load"] is False and len(gateway.posts) == 2
    assert base64.b64decode(gateway.posts[1]["asset_base64"]) == other_image()
    receipt = run_b["receipt"]
    assert receipt["resource_reuse"] is True
    assert receipt["expected_image_sha256"] == hashlib.sha256(other_image()).hexdigest()
    assert receipt["observed_job_binding_sha256"] == plan_b["job_binding_sha256"]
    assert receipt["observed_resource_set_sha256"] == plan_a["resource"]["resource_set_sha256"]






@pytest.mark.parametrize("gateway_kw, status, code", [
    ({"resources_state": {"state": "UNSUPPORTED"}}, 409, "ppu_runtime_resource_identity_unsupported"),
    ({"resources_state": {"state": "SOMETHING"}}, 409, "ppu_runtime_resource_identity_unsupported"),
    ({"status_raises": True}, 503, "ppu_resource_identity_unknown"),
    ({"resources_state": {"state": "VERIFIED", "asset_set_sha256": "f" * 64,
                          "generation": 1, "resource_set_sha256": ROUTE_RESOURCE_SHA}},
     409, "active_set_report_inconsistent"),
])
def test_unprovable_resource_identity_fails_closed_before_any_write(tmp_path, gateway_kw, status, code):
    coord = FakeCoordinator(active_sha="e" * 64)
    gateway = FakeGateway(image=image(), coordinator=coord, **gateway_kw)
    workflow, _c, _g = make(tmp_path, coordinator=coord, gateway=gateway)
    with pytest.raises(ProgrammingError) as caught:
        workflow.plan(ALIAS, plan_body())
    assert (caught.value.status, caught.value.code) == (status, code)
    assert "B1_create" not in coord.calls and gateway.posts == []


def test_active_set_change_between_plan_and_run_fails_closed(tmp_path):
    route = bundle_v3.load_route(ROUTES / "z2-site2-stm32f103c8t6-operations.json")
    sha = bundle_v3.build_user_image_bundle(route, image(), filename="app.bin").archive_sha256
    coord = FakeCoordinator(active_sha=sha)
    workflow, _c, gateway = make(tmp_path, coordinator=coord)
    planned = workflow.plan(ALIAS, plan_body(other_image()))["plan"]
    assert planned["activation_required"] is False
    coord.active_sha = "9" * 64  # generation advanced by another activation
    started = workflow.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
    run = workflow.run_status(ALIAS, started["run"]["run_id"])["run"]
    assert run["outcome"] == "FAIL" and run["reason"] == "ACTIVE_SET_CHANGED_SINCE_PLAN"
    assert gateway.posts == []


@pytest.mark.parametrize("change, status, code", [
    ({"operation": "blank_check"}, 400, "invalid_request"),
    ({"operation": "probe"}, 400, "invalid_request"),
    ({"operation": "status"}, 400, "invalid_request"),
    ({"operation": "erase"}, 400, "invalid_request"),  # erase never takes an Image
    ({"operation": "flash_cycle", "address": 0x08000000}, 400, "invalid_request"),
])
def test_operation_contract_is_validated_before_ppu(tmp_path, change, status, code):
    workflow, coord, gateway = make(tmp_path)
    body = {**plan_body(), **change}
    with pytest.raises(ProgrammingError) as caught:
        workflow.plan(ALIAS, body)
    assert (caught.value.status, caught.value.code) == (status, code)
    assert coord.calls == [] and gateway.posts == []


def legacy_only_routes(tmp_path) -> Path:
    """A limited Profile declaring only erase."""
    root = tmp_path / "legacy-routes"
    root.mkdir()
    name = "z2-site2-stm32f103c8t6-operations.json"
    data = json.loads((ROUTES / name).read_text())
    data["profile"]["capabilities"]["operations"] = ["erase"]
    (root / name).write_text(json.dumps(data))
    return root


OPS_ROUTE = bundle_v3.load_route(ROUTES / "z2-site2-stm32f103c8t6-operations.json")
OPS_RESOURCE_SHA = bundle_v3.resource_set_sha256(bundle_v3.resource_set_descriptor(OPS_ROUTE))
LEGAL_LISTS = [["erase"], ["program"], ["verify"], ["erase", "program"],
               ["program", "verify"], ["erase", "program", "verify"]]


def ops_body(operations, raw: bytes | None = None, **extra):
    if not bundle_v3.operations_take_image(operations):
        return {"icpn": ICPN, "site_id": 2, "operations": operations,
                "address": 0x08000000, "length": 2048, **extra}
    raw = image() if raw is None else raw
    return {"icpn": ICPN, "site_id": 2, "operations": operations,
            "image_base64": base64.b64encode(raw).decode(), "image_filename": "app.bin", **extra}


def ops_workflow(tmp_path, *, active=True, **gateway_kw):
    """The PPU already holds the operations Route's Resources (Resource Reuse)."""
    coord = FakeCoordinator(active_sha="e" * 64) if active else FakeCoordinator()
    gateway = FakeGateway(image=image(), coordinator=coord,
                          resource_for=lambda _a: OPS_RESOURCE_SHA, **gateway_kw)
    workflow, _c, _g = make(tmp_path, coordinator=coord, gateway=gateway)
    return workflow, coord, gateway




def test_operation_not_declared_by_profile_is_refused(tmp_path):
    workflow, coord, gateway = make(tmp_path)
    workflow.routes_root = legacy_only_routes(tmp_path)
    for operations in (["program"], ["erase", "program", "verify"]):
        with pytest.raises(ProgrammingError) as caught:
            workflow.plan(ALIAS, ops_body(operations))
        assert caught.value.code == "operation_not_in_profile"
    with pytest.raises(ProgrammingError) as caught:
        workflow.plan(ALIAS, {"icpn": ICPN, "site_id": 2, "operation": "read",
                              "address": 0x08000000, "length": 256})
    assert caught.value.code == "operation_not_in_profile"
    assert coord.calls == [] and gateway.posts == []


@pytest.mark.parametrize("body, status", [
    ({"operations": []}, 400),
    ({"operations": ["program", "erase"]}, 400),
    ({"operations": ["erase", "erase"]}, 400),
    ({"operations": ["read"]}, 400),
    ({"operations": ["flash_cycle"]}, 400),
    ({"operations": "erase"}, 400),
    ({"operations": ["erase", "verify"]}, 422),          # no defined expected data
    ({"operations": ["program"], "operation": "flash_cycle"}, 400),
    ({"operation": "program"}, 400),                      # a step, never its own Job
    ({"operation": "verify"}, 400),
])
def test_operations_list_contract_is_validated_before_ppu(tmp_path, body, status):
    workflow, coord, gateway = ops_workflow(tmp_path)
    request = {**ops_body(["program"]), **body}
    if "operation" in body and "operations" not in body:
        del request["operations"]
    with pytest.raises(ProgrammingError) as caught:
        workflow.plan(ALIAS, request)
    assert caught.value.status == status
    assert caught.value.code == ("operations_invalid" if "operation" not in body
                                 else "invalid_request")
    assert coord.calls == [] and gateway.posts == []


@pytest.mark.parametrize("operations", LEGAL_LISTS, ids=lambda ops: "+".join(ops))
def test_every_legal_list_is_one_job_with_one_binding_and_one_receipt(tmp_path, operations):
    workflow, coord, gateway = ops_workflow(tmp_path)
    planned, run = plan_run(workflow, ops_body(operations))
    assert planned["operation"] == "programming" and planned["operations"] == operations
    assert planned["route"]["route_id"] == "z2-site2-stm32f103c8t6-operations"
    assert planned["steps"] == ["RESOURCE_REUSE", "PROGRAMMING_JOB", "VERIFY_RECEIPT"]
    # Exactly ONE Job: its list travels as ``operations``; never ``flash_cycle``.
    [post] = gateway.posts
    assert post["operations"] == operations and "operation" not in post
    assert post["job_binding"]["operation"] == "programming"
    assert post["job_binding"]["operations"] == operations
    assert ("asset_base64" in post) == bundle_v3.operations_take_image(operations)
    assert run["outcome"] == "PASS", run
    assert run["job_submission_count"] == 1 and run["auto_retry"] == "DISABLED"
    receipt = run["receipt"]
    assert receipt["schema"] == "plasma.manager.programming-receipt.v3"
    assert receipt["operation"] == "programming"
    assert receipt["operations"] == receipt["observed_operations"] == operations
    assert set(receipt["expected_steps"]) == set(operations)
    assert receipt["observed_steps"] == receipt["expected_steps"]
    assert receipt["expected_flash_range"] is None and receipt["read_output"] is None
    assert receipt["safe_off"] is True
    assert receipt["observed_job_binding_sha256"] == planned["job_binding_sha256"]
    if operations == ["erase"]:
        assert receipt["expected_image_sha256"] is None
        assert receipt["expected_steps"]["erase"] == {
            "erase_address": 0x08000000, "erase_length": 2048,
            "blank_verified": True, "bytes_verified": 2048}
    if "verify" in operations:
        assert receipt["readback_sha256"] == receipt["expected_image_sha256"]
    assert "B1_create" not in coord.calls


@pytest.mark.parametrize("fault, reason", [
    ({"step_override": {"program": {"write_address": 0x08000400}}}, "PROGRAM_EVIDENCE_MISMATCH"),
    ({"step_override": {"erase": {"erase_length": 65536}}}, "ERASE_EVIDENCE_MISMATCH"),
    ({"readback_ok": False}, "VERIFY_EVIDENCE_MISMATCH"),
    ({"drop_steps": ("verify",)}, "OPERATIONS_MISMATCH"),          # a listed step did not run
    ({"step_override": {"read": {"bytes_read": 1}}}, "OPERATIONS_MISMATCH"),  # an extra step
    ({"safe_off": False}, "SAFE_OFF_NOT_VERIFIED"),
    ({"job_final": "failed"}, "JOB_NOT_SUCCESS"),
    ({"echo": {"operations": ["program", "verify"]}}, "JOB_BINDING_NOT_CONFIRMED"),
])
def test_programming_success_claim_without_proof_of_every_step_is_not_a_pass(
        tmp_path, fault, reason):
    kwargs = {k: v for k, v in fault.items() if k not in ("step_override", "drop_steps")}
    workflow, _c, gateway = ops_workflow(tmp_path, **kwargs)
    gateway.step_override = fault.get("step_override", {})
    gateway.drop_steps = fault.get("drop_steps", ())
    _planned, run = plan_run(workflow, ops_body(["erase", "program", "verify"]))
    assert run["outcome"] == "FAIL" and run["reason"] == reason
    assert len(gateway.posts) == 1  # never resubmitted




@pytest.mark.parametrize("op, address, length, code", [
    ("erase", 0x08000000, 1024, None),
    ("read", 0x08000010, 7, None),
    ("erase", 0x08000010, 1024, "job_binding_invalid"),   # erase granularity
    ("erase", 0x08000000, 1000, "job_binding_invalid"),
    ("read", 0x08000000, 0x20000, "job_binding_invalid"),  # beyond flash
    ("read", 0, 16, "job_binding_invalid"),
    ("read", 0x40021000, 4, "job_binding_invalid"),        # MMIO is never readable
])
def test_erase_read_ranges_follow_flash_geometry(tmp_path, op, address, length, code):
    workflow, _c, gateway = ops_workflow(tmp_path)
    selector = {"operations": ["erase"]} if op == "erase" else {"operation": "read"}
    body = {"icpn": ICPN, "site_id": 2, **selector, "address": address, "length": length}
    if code is not None:
        with pytest.raises(ProgrammingError) as caught:
            workflow.plan(ALIAS, body)
        assert caught.value.code == code and gateway.posts == []
        return
    planned = workflow.plan(ALIAS, body)["plan"]
    assert planned["bundle"] is None and planned["image_asset"] is None
    assert planned["source"] == "range"
    assert planned["job_binding"]["range"] == {"address": address, "length": length}
    assert planned["job_binding"]["image_asset_sha256"] is None


@pytest.mark.parametrize("active_sha, resource_for", [
    (None, None),                                  # EMPTY Active Set
    ("e" * 64, lambda _active: "d" * 64),          # another Resource Set is Active
])
def test_a_plan_never_activates(tmp_path, active_sha, resource_for):
    """U2: a plan reuses PPU-verified Resources or refuses. Activation is the
    Batch's job before its Reservation (U1), never a plan's or a run's."""
    coord = FakeCoordinator(active_sha=active_sha)
    gateway = FakeGateway(image=image(), coordinator=coord, resource_for=resource_for)
    workflow, coord, gateway = make(tmp_path, coordinator=coord, gateway=gateway)
    for body in (plan_body(), ops_body(["erase"]),
                 {"icpn": ICPN, "site_id": 2, "operation": "read",
                  "address": 0x08000000, "length": 64}):
        with pytest.raises(ProgrammingError) as caught:
            workflow.plan(ALIAS, body)
        assert caught.value.code == "batch_resource_not_active"
    assert not {"B1_create", "B2", "B3"} & set(coord.calls) and gateway.posts == []


# --------------------------------------------------------------- Read Memory

READ_BODY = {"icpn": ICPN, "site_id": 2, "operation": "read",
             "address": 0x08000010, "length": 777}


def test_read_is_an_independent_job_whose_output_the_manager_fetches_and_proves(tmp_path):
    workflow, coord, gateway = ops_workflow(tmp_path)
    planned, run = plan_run(workflow, READ_BODY)
    assert planned["operation"] == "read" and planned["operations"] is None
    assert planned["steps"] == ["RESOURCE_REUSE", "READ_JOB", "VERIFY_RECEIPT",
                                "FETCH_READ_OUTPUT"]
    [post] = gateway.posts
    assert post["operation"] == "read" and "operations" not in post
    assert "asset_base64" not in post and "image_asset" not in post
    assert run["outcome"] == "PASS", run
    expected = (bytes(range(256)) * 300)[:777]
    output = run["receipt"]["read_output"]
    assert output == {"address": 0x08000010, "bytes": 777,
                      "sha256": hashlib.sha256(expected).hexdigest(),
                      "filename": f"read-{ICPN}-0x08000010-777.bin", "available": True}
    assert run["receipt"]["expected_image_sha256"] is None
    data, meta = workflow.read_output(ALIAS, run["run_id"])
    assert data == expected and meta["sha256"] == output["sha256"]
    # Nothing was erased, programmed, activated or reloaded for a Read.
    assert "B1_create" not in coord.calls and gateway.downloads == 1
    # A restarted Manager still serves the journalled, re-hashed bytes.
    again, _c2, _g2 = ops_workflow(tmp_path)
    assert again.read_output(ALIAS, run["run_id"])[0] == expected
    with pytest.raises(ProgrammingError) as caught:
        workflow.read_output("other", run["run_id"])
    assert caught.value.status == 404


@pytest.mark.parametrize("fault, reason", [
    ({"read_file_tamper": True}, "READ_OUTPUT_INTEGRITY_MISMATCH"),
    ({"safe_off": False}, "SAFE_OFF_NOT_VERIFIED"),
    ({"job_final": "failed"}, "JOB_NOT_SUCCESS"),
])
def test_read_failure_or_unprovable_bytes_never_offers_a_download(tmp_path, fault, reason):
    tamper = fault.pop("read_file_tamper", False) if isinstance(fault, dict) else False
    workflow, _c, gateway = ops_workflow(tmp_path, **fault)
    gateway.read_file_tamper = tamper
    _planned, run = plan_run(workflow, READ_BODY)
    assert run["outcome"] == "FAIL" and run["reason"] == reason
    assert run["receipt"]["read_output"]["available"] is False
    with pytest.raises(ProgrammingError) as caught:
        workflow.read_output(ALIAS, run["run_id"])
    assert caught.value.code == "read_output_unavailable"
    assert len(gateway.posts) == 1


def test_read_unknown_outcome_latches_and_is_never_resubmitted(tmp_path):
    workflow, _c, gateway = ops_workflow(tmp_path, post_raises=True)
    _planned, run = plan_run(workflow, READ_BODY)
    assert run["outcome"] == "OUTCOME_UNKNOWN" and len(gateway.posts) == 1
    with pytest.raises(ProgrammingError) as caught:
        workflow.start(ALIAS, {"plan_id": workflow.plan(ALIAS, READ_BODY)["plan"]["plan_id"],
                               "confirm": CONFIRM_TOKEN})
    assert caught.value.code == "programming_outcome_unknown_unresolved"


def test_read_is_refused_while_a_programming_run_owns_the_ppu(tmp_path):
    workflow, _c, gateway = ops_workflow(tmp_path)
    pending = []
    workflow.spawn = pending.append  # the first run stays in progress
    first = workflow.plan(ALIAS, ops_body(["erase", "program", "verify"]))["plan"]
    workflow.start(ALIAS, {"plan_id": first["plan_id"], "confirm": CONFIRM_TOKEN})
    read = workflow.plan(ALIAS, READ_BODY)["plan"]
    with pytest.raises(ProgrammingError) as caught:
        workflow.start(ALIAS, {"plan_id": read["plan_id"], "confirm": CONFIRM_TOKEN})
    assert caught.value.code == "programming_run_in_progress" and gateway.posts == []


@pytest.mark.parametrize("echo, reason", [
    (False, "JOB_BINDING_NOT_CONFIRMED"),
    ({"job_binding_sha256": "0" * 64}, "JOB_BINDING_NOT_CONFIRMED"),
    ({"resource_set_sha256": "d" * 64}, "JOB_BINDING_NOT_CONFIRMED"),
    ({"image_asset_sha256": "c" * 64}, "JOB_BINDING_NOT_CONFIRMED"),
    ({"ppu_id": "other-ppu"}, "JOB_BINDING_NOT_CONFIRMED"),
])
def test_http_success_without_matching_ppu_binding_echo_is_not_pass(tmp_path, echo, reason):
    gateway = FakeGateway(image=image(), echo=echo)
    workflow, _c, _g = make(tmp_path, gateway=gateway)
    _planned, run = run_once(workflow)
    assert run["outcome"] == "FAIL" and run["reason"] == reason


def test_receipt_keeps_expected_observed_and_readback_distinct(tmp_path):
    gateway = FakeGateway(image=image())
    workflow, _c, _g = make(tmp_path, gateway=gateway)
    planned, run = run_once(workflow)
    receipt = run["receipt"]
    assert receipt["schema"] == "plasma.manager.programming-receipt.v3"
    assert "image_sha256" not in receipt and "image_size" not in receipt
    assert receipt["expected_image_size"] == receipt["observed_image_size"] == len(image())
    assert receipt["expected_resource_set_sha256"] == planned["resource"]["resource_set_sha256"]
    assert receipt["expected_job_binding_sha256"] == planned["job_binding_sha256"]
    assert receipt["operation"] == "programming" and receipt["target"] == ICPN
    assert receipt["site_id"] == 2 and receipt["ppu_id"] == "z2-hil"


def test_observed_image_differs_from_expected_fails(tmp_path):
    gateway = FakeGateway(image=image())
    workflow, _c, _g = make(tmp_path, gateway=gateway)
    original = gateway.relay

    def tamper(method, path, **kw):
        status, headers, body = original(method, path, **kw)
        if path.startswith("/api/status?job="):
            data = json.loads(body)
            if "result" in data["job"]:
                data["job"]["result"]["image_sha256"] = "1" * 64
            body = json.dumps(data).encode()
        return status, headers, body
    gateway.relay = tamper
    _planned, run = run_once(workflow)
    assert run["outcome"] == "FAIL" and run["reason"] == "IMAGE_IDENTITY_MISMATCH"
    assert run["receipt"]["observed_image_sha256"] == "1" * 64
    assert run["receipt"]["expected_image_sha256"] == hashlib.sha256(image()).hexdigest()


# ---------------------------------------------------------------- Bundle source
# Unified Programming Integration (2026-11-11): the user supplies their own
# canonical Bundle v3. Host-only; fake PPU / fake Provider.

def _route():
    return bundle_v3.load_route(ROUTES / "z2-site2-stm32f103c8t6-operations.json")


def user_bundle(raw: bytes | None = None, *, route=None, version: str = "2.3.0"):
    return bundle_v3.build_image_bundle(
        route or _route(), image() if raw is None else raw,
        image_filename="customer-app.bin", asset_package_id="customer-fw",
        bundle_name="customer-release", version=version)


def bundle_body(archive: bytes, *, site: int = 2, icpn: str = ICPN,
                operation: str = "programming", **extra):
    return {"icpn": icpn, "site_id": site,
            **({"operations": ["erase", "program", "verify"]} if operation == "programming"
               else {"operation": operation}),
            "bundle_base64": base64.b64encode(archive).decode(), **extra}


def _variant_route(**flash):
    data = json.loads((ROUTES / "z2-site2-stm32f103c8t6-operations.json").read_text())
    target = flash.pop("target", None)
    if target:
        data["target"].update(target)
    data["profile"]["flash_profile"].update(flash)
    return bundle_v3.parse_route(data)


def _rezip(archive: bytes, mutate) -> bytes:
    import io
    import zipfile
    with zipfile.ZipFile(io.BytesIO(archive)) as source:
        contents = {name: source.read(name) for name in source.namelist()}
    mutate(contents)
    return bundle_v3.canonical_zip(contents)




def test_bundle_source_reuses_ppu_verified_resources_without_b1_b2_b3(tmp_path):
    workflow, coord, gateway = make(tmp_path)
    _plan_a, run_a = plan_run(workflow, plan_body(image()))  # Firmware source activates
    assert run_a["outcome"] == "PASS"
    active, calls = coord.active_sha, list(coord.calls)
    gateway.polls = 0
    built = user_bundle(other_image())
    planned, run = plan_run(workflow, bundle_body(built.archive))
    assert planned["source"] == "bundle"
    assert planned["resource"]["reuse"] is True and planned["activation_required"] is False
    assert planned["steps"][0] == "RESOURCE_REUSE"
    assert run["outcome"] == "PASS", run
    assert coord.active_sha == active  # the Active Set is untouched
    assert not {"B1_create", "B2", "B3"} & set(coord.calls[len(calls):])
    assert base64.b64decode(gateway.posts[-1]["asset_base64"]) == other_image()
    assert run["receipt"]["resource_reuse"] is True
    assert run["receipt"]["observed_job_binding_sha256"] == planned["job_binding_sha256"]


def test_firmware_and_bundle_sources_share_one_resource_and_binding_identity(tmp_path):
    workflow, _coord, _gateway = make(tmp_path)
    firmware = workflow.plan(ALIAS, plan_body(image()))["plan"]
    bundle = workflow.plan(ALIAS, bundle_body(user_bundle().archive))["plan"]
    assert firmware["source"] == "image" and bundle["source"] == "bundle"
    for key in ("resource", "image_asset", "job_binding", "job_binding_sha256", "route"):
        assert firmware[key] == bundle[key], key
    assert firmware["bundle"]["archive_sha256"] != bundle["bundle"]["archive_sha256"]


def _two_images(contents):
    manifest = json.loads(contents["manifest.json"])
    extra = json.loads(json.dumps(manifest["packages"][-1]))
    extra["id"] = "second-fw"
    path = "payload/packages/second-fw/data/second.bin"
    extra["files"][0]["path"] = path
    contents[path] = contents[manifest["packages"][-1]["files"][0]["path"]]
    manifest["packages"].append(extra)
    contents["manifest.json"] = bundle_v3.canonical_json(manifest)


def _fpga_package(contents):
    manifest = json.loads(contents["manifest.json"])
    path = "payload/packages/pl-image/data/design.bit"
    contents[path] = b"\x00" * 16
    manifest["packages"].append({
        "id": "pl-image", "kind": "fpga-image", "version": "1.0.0", "requires": [],
        "files": [{"path": path, "size": 16, "executable": False,
                   "sha256": hashlib.sha256(contents[path]).hexdigest()}]})
    contents["manifest.json"] = bundle_v3.canonical_json(manifest)


def _tamper_image(contents):
    path = next(p for p in contents if p.endswith("customer-app.bin"))
    contents[path] = contents[path][:-1] + bytes([contents[path][-1] ^ 0xFF])


@pytest.mark.parametrize("make_archive, status, code, reason", [
    (lambda: b"not a zip archive", 422, "bundle_incompatible", "BUNDLE_ARCHIVE_INVALID"),
    (lambda: user_bundle(route=_variant_route(target={"board": "other-board"})).archive,
     422, "bundle_incompatible", "BUNDLE_TARGET_MISMATCH"),
    # A Bundle may not bring its own flash geometry / Provider configuration.
    (lambda: user_bundle(route=_variant_route(flash_size=131072)).archive,
     422, "bundle_resource_not_qualified", "BUNDLE_RESOURCE_NOT_ROUTE"),
    (lambda: user_bundle(route=_variant_route(target_config="target/stm32f4x.cfg")).archive,
     422, "bundle_resource_not_qualified", "BUNDLE_RESOURCE_NOT_ROUTE"),
    (lambda: _rezip(user_bundle().archive, lambda c: c.update({"payload/extra.sh": b"#!/bin/sh\n"})),
     422, "bundle_incompatible", "BUNDLE_NOT_CANONICAL"),
    (lambda: _rezip(user_bundle().archive, _tamper_image),
     422, "bundle_incompatible", "BUNDLE_FILE_MISMATCH"),
    # Several Images need an explicit choice this contract version cannot express.
    (lambda: _rezip(user_bundle().archive, _two_images),
     422, "bundle_incompatible", "BUNDLE_PACKAGE_SET_UNSUPPORTED"),
    # An unreferenced FPGA package cannot change the selected image.
    (lambda: _rezip(user_bundle().archive, _fpga_package),
     422, "bundle_incompatible", "RESOURCE_FPGA_PACKAGE_INVALID"),
    (lambda: b"\x00" * (bundle_v3.MAX_BUNDLE_ARCHIVE_BYTES + 1),
     413, "bundle_too_large", None),
])
def test_incompatible_bundle_fails_closed_before_any_ppu_contact(
        tmp_path, make_archive, status, code, reason):
    workflow, coord, gateway = make(tmp_path)
    with pytest.raises(ProgrammingError) as caught:
        workflow.plan(ALIAS, bundle_body(make_archive()))
    assert (caught.value.status, caught.value.code) == (status, code)
    if reason is not None:
        assert caught.value.message == reason
    assert coord.calls == [] and gateway.posts == [] and workflow._plans == {}


def test_bundle_for_another_ic_or_invalid_site_is_refused(tmp_path):
    workflow, coord, gateway = make(tmp_path)
    archive = user_bundle().archive
    for body, code in (
            (bundle_body(archive, icpn="STM32F407VGT6"), "programming_route_not_found"),
            (bundle_body(archive, site=65), "invalid_request")):
        with pytest.raises(ProgrammingError) as caught:
            workflow.plan(ALIAS, body)
        assert caught.value.code == code
    assert coord.calls == [] and gateway.posts == []
    # The same v2 Profile is independent of physical Site; the PPU validates
    # actual Site/interface availability, and the Job Binding pins each Site.
    p1 = workflow.plan(ALIAS, bundle_body(archive, site=1))["plan"]
    p2 = workflow.plan(ALIAS, bundle_body(archive, site=2))["plan"]
    assert p1["resource"]["resource_set_sha256"] == p2["resource"]["resource_set_sha256"]
    assert p1["job_binding_sha256"] != p2["job_binding_sha256"]


@pytest.mark.parametrize("body", [
    lambda a: {**bundle_body(a), "image_base64": base64.b64encode(image()).decode()},
    lambda a: bundle_body(a, image_filename="app.bin"),
    lambda a: bundle_body(a, address=0x08000000, length=1024),
    lambda a: {**bundle_body(a, operation="erase"), "address": 0x08000000, "length": 1024},
    lambda a: {**bundle_body(a), "bundle_base64": "not base64!"},
    lambda a: {**bundle_body(a), "bundle_base64": ""},
])
def test_bundle_source_request_shape_is_strict(tmp_path, body):
    workflow, coord, gateway = make(tmp_path)
    with pytest.raises(ProgrammingError) as caught:
        workflow.plan(ALIAS, body(user_bundle().archive))
    assert caught.value.status == 400
    assert coord.calls == [] and gateway.posts == []


def test_bundle_source_must_carry_the_resources_of_the_route_that_declares_its_operations(tmp_path):
    """A Bundle with different Flash geometry cannot substitute for the selected Route."""
    workflow, coord, gateway = make(tmp_path)
    body = bundle_body(user_bundle(route=_variant_route(erase_granularity=2048)).archive)
    body.pop("operation", None)
    with pytest.raises(ProgrammingError) as caught:
        workflow.plan(ALIAS, {**body, "operations": ["erase", "program", "verify"]})
    assert caught.value.code == "bundle_resource_not_qualified"
    assert coord.calls == [] and gateway.posts == []
    # The same list with a Bundle of the operations Route is admitted.
    own = user_bundle(route=OPS_ROUTE)
    admitted = bundle_body(own.archive)
    admitted.pop("operation", None)
    planned = workflow.plan(
        ALIAS, {**admitted, "operations": ["erase", "program", "verify"]})["plan"]
    assert planned["source"] == "bundle" and planned["operations"] == ["erase", "program", "verify"]
    assert planned["bundle"]["archive_sha256"] == own.archive_sha256


def test_bundle_source_plan_is_single_use_and_never_resubmits_after_unknown(tmp_path):
    workflow, _coord, gateway = make(
        tmp_path, gateway=FakeGateway(image=image(), post_raises=True))
    planned = workflow.plan(ALIAS, bundle_body(user_bundle().archive))["plan"]
    start = {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN}
    run = workflow.run_status(ALIAS, workflow.start(ALIAS, start)["run"]["run_id"])["run"]
    assert run["outcome"] == "OUTCOME_UNKNOWN" and run["job_submission_count"] == 1
    assert run["auto_retry"] == "DISABLED" and len(gateway.posts) == 1
    with pytest.raises(ProgrammingError) as consumed:
        workflow.start(ALIAS, start)
    assert consumed.value.code == "programming_plan_not_found"
    again = workflow.plan(ALIAS, bundle_body(user_bundle().archive))["plan"]
    with pytest.raises(ProgrammingError) as latched:
        workflow.start(ALIAS, {"plan_id": again["plan_id"], "confirm": CONFIRM_TOKEN})
    assert latched.value.code == "programming_outcome_unknown_unresolved"
    assert len(gateway.posts) == 1


def test_user_bundle_passes_the_host_only_ppu_bundle_verifier(tmp_path):
    route = _route()
    built, raw = bundle_v3.route_bundle_from_archive(route, user_bundle().archive)
    assert raw == image() and built.archive == user_bundle().archive
    path = tmp_path / "customer.zip"
    path.write_bytes(built.archive)
    verified = ppu_unified_deployment.verify_host_only_bundle(
        path, expected_sha256=built.archive_sha256, target_profile=route.target)
    assert [p.kind for p in verified.packages] == [
        "platform-provider", "programming-profile", "firmware-asset"]


def custom_fpga_bundle(route, raw, bitstream=b"host test", fpga_version="1.0.0"):
    from dataclasses import replace
    from .ppu_fpga_qualification_fixture import SYNTHETIC_HWH, synthetic_image

    explicit = replace(route, capabilities={**route.capabilities, "fpga_package": "custom-ip"})
    files, _ = synthetic_image(bytes.fromhex("ffffffff665599aa") + bitstream,
                               hwh_bytes=SYNTHETIC_HWH, manifest_overrides={
        "uio_name": "uio1",
        "mmio_resources": None,  # Legacy ABI-v5 shape with both Sites.
        "expected_uio": {"backend": "devmem", "platform_node": "43c00000.amba",
                         "driver": "uio_pdrv_genirq", "runtime": "suspended",
                         "maps": [[0x43C00000, 0x10000]]},
    })
    # A devmem Manifest names its platform node, never a UIO ordinal.
    manifest_path = "fpga/plasma-image-manifest.json"
    metadata = json.loads(files[manifest_path])
    del metadata["uio_name"]
    files[manifest_path] = bundle_v3.canonical_json(metadata)
    members = {f"payload/packages/custom-ip/{path}": raw for path, raw in files.items()}
    package = bundle_v3._package_entry(members, "custom-ip", "fpga-image", fpga_version, [])
    built = bundle_v3.build_image_bundle(
        explicit, raw, image_filename="customer.bin", asset_package_id="customer",
        bundle_name="customer-release", fpga=package, fpga_members=members)
    return built, members, metadata


def test_explicit_bundle_binds_custom_fpga_to_the_selected_route_and_ppu(tmp_path):
    from contextlib import nullcontext
    from pl.hil import fpga_image_root
    from .test_ppu_b3_fpga_load_gate1 import root_sandbox
    from .test_ppu_b3_z2_install_gate1 import b3_request, make_coordinator

    route = _route()
    built, members, metadata = custom_fpga_bundle(route, image())
    workflow, _, _ = make(tmp_path)
    resource, resource_sha, accepted, _, _ = workflow._build_route_resources(
        route, image=None, archive=built.archive, filename=None)
    assert accepted.archive == built.archive
    assert (resource["fpga_package"], resource_sha) == ("custom-ip", built.resource_set_sha256)
    for member in (path for path in members if path.endswith((".bin", ".json"))):
        tampered = _rezip(built.archive, lambda contents: contents.update({member: b"changed"}))
        with pytest.raises(bundle_v3.BundleBuildError, match="BUNDLE_FILE_MISMATCH"):
            bundle_v3.identity_from_archive(tampered)

    archive = tmp_path / "customer.zip"
    archive.write_bytes(built.archive)
    co = make_coordinator(tmp_path)
    co.execute_bundle_v3_install(b3_request(archive, built.archive_sha256))
    co.activate_staged_asset_set(built.archive_sha256, quiescence_lease=nullcontext)
    helper = co._asset_helper()
    assert helper.read_active_resource_identity(co.paths.product_root)["resource_set_sha256"] == resource_sha
    assert not any(entry["image_id"] == metadata["image_id"] for entry in helper.FPGA_LIBRARY)
    co._site_engine = lambda: SimpleNamespace(
        selected_identity=lambda **_: {"selection": "READY", "driver_abi": 5, "adapter_driver": "plasma_swd"})
    state = tmp_path / "fpga-state.json"
    requirement = {"site_ids": [1, 2], "operations": ["erase", "program", "verify"]}
    decision = co.plan_job_fpga(requirement, target=route.target, root_state=state)
    assert (decision["decision"], decision["asset_set_sha256"], decision["image_id"]) == (
        "switch", built.archive_sha256, metadata["image_id"])
    assert co.plan_job_fpga(
        {"site_ids": [3], "operations": ["verify"]}, target=route.target, root_state=state,
    )["code"] == "FPGA_IMAGE_INCOMPATIBLE"
    co.quiescence_lease = nullcontext
    co.root_bundle_loader = fpga_image_root.bundle_load
    with root_sandbox(tmp_path, co.paths.product_root / "assets/staged") as (_, operations):
        switched = co.switch_job_fpga(built.archive_sha256, requirement, target=route.target,
                                      root_state=state, api_transaction_id="c" * 32)
    assert switched["fpga_load"]["identity"] == "IDENTITY_PASS"
    assert operations.count("run:download") == 1 and "run:restore" not in operations
    assert co.asset_status()["asset_set_sha256"] == built.archive_sha256



def test_u7_a_run_without_its_batch_reservation_is_blocked_before_any_job_post(tmp_path):
    """U7: the Manager never sends a Programming Job outside its Batch
    Resource Reservation; the refusal is definite (BLOCKED), never UNKNOWN."""
    workflow, _coordinator, gateway = make(tmp_path)
    planned = workflow.plan(ALIAS, plan_body())["plan"]
    started = workflow.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN},
                             execution_owner_id="batch-without-reservation")
    run = workflow.run_status(ALIAS, started["run"]["run_id"])["run"]
    assert (run["outcome"], run["reason"]) == ("BLOCKED", "RESOURCE_RESERVATION_MISSING")
    assert gateway.posts == []
    assert gateway.resource_reservation is None


def test_physical_plan_refuses_mock_runtime_snapshot_before_job_submission(tmp_path):
    workflow, _coordinator, gateway = make(tmp_path)
    planned = workflow.plan(ALIAS, plan_body())["plan"]
    with pytest.raises(ProgrammingError) as denied:
        BundleProgrammingWorkflow.start(
            workflow, ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN},
            execution_owner_id="physical-batch", mock_runtime={"profile": {}})
    assert denied.value.code == "mock_runtime_class_required"
    assert planned["plan_id"] in workflow._plans
    assert gateway.posts == []


# ------------------------------------- Programming Profile v2 Phase 2 (Manager)
#
# The Manager derives the Profile from the Route's Resource Set, plans with the
# capabilities the PPU's installed interface reports, sends only intent and
# digests, and confirms the PPU's own Plan (rebuilt with the PPU's Job ID).

def completion_routes(tmp_path, permitted=("NO_RESET", "RESET_HALT", "RESET_RUN")) -> Path:
    root = tmp_path / "completion-routes"
    root.mkdir(exist_ok=True)
    name = "z2-site2-stm32f103c8t6-operations.json"
    data = json.loads((ROUTES / name).read_text())
    data["profile"]["completion"] = {"permitted": list(permitted)}
    (root / name).write_text(json.dumps(data))
    return root


def completion_workflow(tmp_path, permitted=("NO_RESET", "RESET_HALT", "RESET_RUN"),
                        **gateway_kw):
    root = completion_routes(tmp_path, permitted)
    sha = register_resource(bundle_v3.load_route(root / "z2-site2-stm32f103c8t6-operations.json"))
    coord = FakeCoordinator(active_sha="e" * 64)
    gateway = FakeGateway(image=image(), coordinator=coord, resource_for=lambda _a: sha,
                          **gateway_kw)
    workflow, _c, _g = make(tmp_path, coordinator=coord, gateway=gateway)
    workflow.routes_root = root
    return workflow, coord, gateway


@pytest.mark.parametrize("operations", LEGAL_LISTS, ids=lambda ops: "+".join(ops))
def test_default_job_requests_no_reset_and_confirms_the_ppu_plan(tmp_path, operations):
    workflow, _coord, gateway = ops_workflow(tmp_path)
    planned, run = plan_run(workflow, ops_body(operations))
    assert planned["execution"]["target_finalization"] == "NO_RESET"
    [post] = gateway.posts
    assert post["execution_intent"] == {
        key: planned["execution"][key] for key in (
            "target_finalization", "profile_snapshot_sha256", "provider_capabilities_sha256")}
    # The Plan digest never goes into the Binding it hashes.
    assert "execution_plan_sha256" not in post["job_binding"]
    assert run["outcome"] == "PASS", run
    receipt = run["receipt"]
    assert receipt["expected_execution_plan_sha256"] == receipt["observed_execution_plan_sha256"]
    assert receipt["expected_profile_snapshot_sha256"] == \
        receipt["observed_profile_snapshot_sha256"]
    assert receipt["finalization"] == {
        "requested": "NO_RESET", "reported_requested": "NO_RESET",
        "execution": "NOT_REQUESTED", "observed_target_state": "NOT_OBSERVED",
        "verified": False}
    assert receipt["flash_steps_verified"] is True


@pytest.mark.parametrize("finalization", ["RESET_HALT", "RESET_RUN"])
def test_explicit_finalization_is_requested_executed_but_never_verified_unobserved(
        tmp_path, finalization):
    workflow, _coord, gateway = completion_workflow(tmp_path)
    _planned, run = plan_run(workflow, ops_body(["erase", "program", "verify"],
                                                target_finalization=finalization))
    assert gateway.posts[0]["execution_intent"]["target_finalization"] == finalization
    assert run["outcome"] == "PASS", run
    assert run["receipt"]["finalization"] == {
        "requested": finalization, "reported_requested": finalization,
        "execution": "SUCCEEDED", "observed_target_state": "NOT_OBSERVED", "verified": False}


def test_observed_halt_after_reset_halt_is_the_only_verified_state(tmp_path):
    workflow, _coord, gateway = completion_workflow(
        tmp_path)
    gateway.finalization_override = {"observed_target_state": "HALTED"}
    _planned, run = plan_run(workflow, ops_body(["program"], target_finalization="RESET_HALT"))
    assert run["receipt"]["finalization"]["verified"] is True


@pytest.mark.parametrize("body, code", [
    ({"target_finalization": "RESET_RUN"}, "execution_plan_denied"),      # Route permits NO_RESET only
    ({"target_finalization": "RUN_FOREVER"}, "invalid_request"),
])
def test_unpermitted_or_unknown_finalization_never_reaches_the_ppu(tmp_path, body, code):
    workflow, _coord, gateway = completion_workflow(tmp_path, permitted=("NO_RESET",))
    with pytest.raises(ProgrammingError) as caught:
        workflow.plan(ALIAS, ops_body(["erase", "program", "verify"], **body))
    assert caught.value.code == code
    if code == "execution_plan_denied":
        assert "FINALIZATION_NOT_AUTHORIZED" in str(caught.value)
    assert gateway.posts == []


def test_read_never_requests_a_reset(tmp_path):
    workflow, _coord, gateway = completion_workflow(tmp_path)
    with pytest.raises(ProgrammingError) as caught:
        workflow.plan(ALIAS, {"icpn": ICPN, "site_id": 2, "operation": "read",
                              "address": 0x08000000, "length": 256,
                              "target_finalization": "RESET_RUN"})
    assert caught.value.code == "read_finalization_denied"
    assert gateway.posts == []


@pytest.mark.parametrize("override", [None, {"schema": "nope"}])
def test_ppu_without_installed_capabilities_is_refused_before_submission(tmp_path, override):
    workflow, _coord, gateway = ops_workflow(tmp_path)
    gateway.capabilities_override = override
    with pytest.raises(ProgrammingError) as caught:
        workflow.plan(ALIAS, ops_body(["program"]))
    assert caught.value.code == "execution_plan_denied"
    assert gateway.posts == []


def test_installed_capability_without_the_requested_finalization_is_refused(tmp_path):
    workflow, _coord, gateway = completion_workflow(tmp_path)
    gateway.capabilities_override = profile_v2.installed_capabilities(
        "openocd-platform-reference",
        [{"id": "programming", "operations": ["erase", "program", "verify"],
          "segmented": False, "finalizations": ["NO_RESET"]},
         {"id": "read", "operations": ["read"], "segmented": False,
          "finalizations": ["NO_RESET"]}]).data
    with pytest.raises(ProgrammingError) as caught:
        workflow.plan(ALIAS, ops_body(["program"], target_finalization="RESET_RUN"))
    assert "FINALIZATION_UNSUPPORTED" in str(caught.value)
    assert gateway.posts == []


@pytest.mark.parametrize("echo, reason", [
    ({"execution_plan_sha256": "0" * 64}, "EXECUTION_PLAN_NOT_CONFIRMED"),
    ({"profile_snapshot_sha256": "0" * 64}, "EXECUTION_PLAN_NOT_CONFIRMED"),
    ({"provider_capabilities_sha256": "0" * 64}, "EXECUTION_PLAN_NOT_CONFIRMED"),
    ({"target_finalization": "RESET_RUN"}, "EXECUTION_PLAN_NOT_CONFIRMED"),
])
def test_ppu_plan_identity_that_does_not_match_is_not_a_pass(tmp_path, echo, reason):
    workflow, _coord, _gateway = ops_workflow(tmp_path, echo=echo)
    _planned, run = plan_run(workflow, ops_body(["program"]))
    assert run["outcome"] == "FAIL" and run["reason"] == reason


@pytest.mark.parametrize("override, reason", [
    ({"execution": "SUCCEEDED"}, "FINALIZATION_NOT_CONFIRMED"),       # RESET ran unrequested
    ({"requested": "RESET_RUN"}, "FINALIZATION_NOT_CONFIRMED"),
    ({"execution": "bogus"}, "FINALIZATION_NOT_CONFIRMED"),
])
def test_receipt_finalization_that_was_not_requested_is_not_a_pass(tmp_path, override, reason):
    workflow, _coord, gateway = ops_workflow(tmp_path)
    gateway.finalization_override = override
    _planned, run = plan_run(workflow, ops_body(["erase", "program", "verify"]))
    assert run["outcome"] == "FAIL" and run["reason"] == reason
    assert run["receipt"]["finalization"]["verified"] is False


def test_failed_finalization_keeps_flash_evidence_and_is_never_retried(tmp_path):
    from plasma_manager.programming_batch import retry_eligibility
    workflow, _coord, gateway = completion_workflow(tmp_path, job_final="failed")
    sha = hashlib.sha256(image()).hexdigest()
    length = len(image())
    gateway.worker_failure = {
        "code": "FINALIZATION_FAILED", "failed_step": None, "flash_steps_passed": True,
        "operations": ["erase", "program", "verify"],
        "steps": {"erase": {"erase_address": 0x08000000,
                            "erase_length": -(-length // 1024) * 1024},
                  "program": {"write_address": 0x08000000, "bytes_written": length,
                              "image_sha256": sha},
                  "verify": {"verify_address": 0x08000000, "bytes_verified": length,
                             "readback_sha256": sha}},
        "finalization": {"requested": "RESET_RUN", "execution": "FAILED",
                         "observed_target_state": "NOT_OBSERVED"}}
    _planned, run = plan_run(workflow, ops_body(["erase", "program", "verify"],
                                                target_finalization="RESET_RUN"))
    assert run["outcome"] == "FAIL" and run["reason"] == "FINALIZATION_FAILED"
    receipt = run["receipt"]
    assert receipt["flash_steps_verified"] is True
    assert receipt["observed_steps"] == receipt["expected_steps"]
    assert receipt["finalization"]["execution"] == "FAILED"
    assert receipt["safe_off"] is True
    assert retry_eligibility(run) == (False, "FINALIZATION_FAILED_NOT_RETRYABLE")
    assert len(gateway.posts) == 1


def test_profile_edited_during_a_batch_is_never_adopted(tmp_path):
    """The Batch's Resources (and so its Profile) are the Active Set: an edited
    Route yields another Resource Set, which the plan refuses."""
    workflow, _coord, gateway = ops_workflow(tmp_path)
    plan_run(workflow, ops_body(["program"]))
    root = completion_routes(tmp_path, ("NO_RESET", "RESET_RUN"))
    workflow.routes_root = root
    with pytest.raises(ProgrammingError) as caught:
        workflow.plan(ALIAS, ops_body(["program"], target_finalization="RESET_RUN"))
    assert caught.value.code == "batch_resource_not_active"
    assert len(gateway.posts) == 1


@pytest.mark.parametrize("terminal_state", ["success", "failed"])
def test_poll_job_keeps_nonterminal_progress_volatile(terminal_state):
    """PERF-03: live telemetry is never another durable transaction."""
    import threading
    from plasma_manager.programming import _Run

    workflow = object.__new__(BundleProgrammingWorkflow)
    workflow.status_observer = None
    workflow._lock = threading.RLock()
    workflow.monotonic = lambda: 0.0
    workflow.job_deadline_s = 10.0
    workflow.job_poll_interval_s = 0.1
    workflow.sleep = lambda _seconds: None
    run = _Run("run", ALIAS, 1, {})
    persisted = []
    workflow._emit_locked = lambda events, **_kw: persisted.extend(events)
    queued = {"job_id": "job", "state": "queued", "progress_percent": 0}
    running = {"job_id": "job", "state": "running", "progress_percent": 10}
    final = {"job_id": "job", "state": terminal_state, "progress_percent": 100,
             "result": {"evidence": "terminal"}}
    observations = iter([queued, dict(queued), running, dict(running), final])
    def observe(_client, path):
        assert path == "/api/status"
        job = next(observations)
        return {"terminal_evidence": [job] if job["state"] == terminal_state else [],
                "sites": [{"site_id": 1, "latest_job": job}]}

    workflow._gateway_get = observe

    assert workflow._poll_job(run, object(), "job") == final
    assert persisted == []          # progress is memory only; RUN.RESULT logs the end
    assert run.job["job_id"] == "job"
    assert run.job["state"] == terminal_state


def test_other_site_journal_write_excludes_live_progress():
    """A durable update for Site 2 must not persist Site 1 telemetry."""
    import threading
    from plasma_manager.programming import _Run

    workflow = object.__new__(BundleProgrammingWorkflow)
    workflow._lock = threading.RLock()
    workflow._starts = {}
    first = _Run("first", ALIAS, 1, {})
    second = _Run("second", ALIAS, 2, {})
    first.job = {"job_id": "job-1", "state": "running", "stage": "program",
                 "progress_percent": 73, "bytes_done": 730}
    workflow._runs = {run.run_id: run for run in (first, second)}
    written = []
    workflow._emit_locked = lambda events, **_kw: written.extend(events)

    workflow._update(second, job_submission_count=1)

    assert first.job["progress_percent"] == 73
    # One line names Site 2's one change; Site 1 is not logged at all.
    assert [(e["data"]["key"], e["data"]["set"]) for e in written] == [
        ("second", {"job_submission_count": 1})]


def test_polling_gap_fetches_exact_persisted_terminal_receipt():
    """A newer Job never substitutes for the one the Manager must verify."""
    import threading
    from plasma_manager.programming import _Run

    workflow = object.__new__(BundleProgrammingWorkflow)
    workflow.status_observer = None
    workflow._lock = threading.RLock()
    workflow.monotonic = lambda: 0.0
    workflow.job_deadline_s = 10.0
    run = _Run("run", ALIAS, 2, {})
    workflow._emit_locked = lambda events, **_kw: None
    seen = []
    terminal = {"job_id": "expected-job", "site_id": 2,
                "state": "success", "result": {"state": "success"}}

    def get(_client, path):
        seen.append(path)
        if path == "/api/status":
            return {"terminal_evidence": [],
                    "sites": [{"site_id": 2, "latest_job": {
                        "job_id": "newer-job", "state": "running"}}]}
        assert path == "/api/jobs/expected-job/receipt"
        return {"job": terminal}

    workflow._gateway_get = get
    assert workflow._poll_job(run, object(), "expected-job") == terminal
    assert seen == ["/api/status", "/api/jobs/expected-job/receipt"]


def _result_and_evidence(path):
    found = {item["event"]: item for item in lines(path)
             if item["event"] in ("RUN.RESULT", "RUN.EVIDENCE")}
    return found["RUN.RESULT"]["data"]["set"]["receipt"], found["RUN.EVIDENCE"]


def test_result_logs_the_verdict_and_a_restart_rebuilds_the_receipt(tmp_path):
    """D5: RUN.RESULT logs the Controller verdict; everything the PPU's own
    Job record says is logged once, in RUN.EVIDENCE, and rebuilt from it."""
    workflow, coord, gateway = make(tmp_path)
    _planned, run = run_once(workflow)
    before = workflow._runs[run["run_id"]].receipt
    logged, evidence = _result_and_evidence(workflow.journal_path)
    assert logged[FROM_EVIDENCE] is True and logged["safe_off_state"] == "VERIFIED"
    assert not {"job_id", "ppu_id", "observed_job_binding_sha256",
                "expected_job_binding_sha256", "expected_steps", "observed_steps"} & set(logged)
    assert evidence["data"]["group"] == [evidence["seq"] - 1, 2]  # one group with the RESULT
    restarted, _c, _g = make(tmp_path, coordinator=coord, gateway=gateway)
    assert restarted._runs[run["run_id"]].receipt == before
    assert terminal_evidence(restarted._runs[run["run_id"]].as_dict())[0] is True


@pytest.mark.parametrize("job_final,ack_lost,safe_off", [
    ("success", False, True), ("failed", True, True), ("failed", True, False)])
def test_a_restart_folds_the_same_run_the_manager_held(tmp_path, job_final, ack_lost, safe_off):
    """UEL-01 replay invariant (G1-A equivalence, v2): after a terminal Run,
    the Run a restart folds from the log equals the one the Manager held -
    every logged field, the rebuilt Receipt and an ACK still pending."""
    workflow, coord, gateway = make(tmp_path, gateway=FakeGateway(
        image=image(), job_final=job_final, safe_off=safe_off))
    if ack_lost:
        relay = gateway.relay

        def lost(method, path, **kwargs):
            if method == "POST" and path.endswith("/evidence-ack"):
                raise TimeoutError("ACK response lost")
            return relay(method, path, **kwargs)
        gateway.relay = lost
    _planned, run = run_once(workflow)
    held = workflow._runs[run["run_id"]].journal_dict()
    assert held["receipt"]["evidence_ack_pending"] is ack_lost
    restarted, _c, _g = make(tmp_path, coordinator=coord, gateway=gateway)
    folded = restarted._runs[run["run_id"]].journal_dict()
    assert {k: v for k, v in folded.items() if k != "updated_at"} == {
        k: v for k, v in held.items() if k != "updated_at"}


def _with_stage_events(gateway, status_events, receipt_events):
    """The PPU reports stage events in its Status and in its exact Receipt."""
    relay = gateway.relay

    def reported(method, path, **kwargs):
        status, headers, raw = relay(method, path, **kwargs)
        if method == "GET" and (path == "/api/status" or path.endswith("/receipt")):
            payload = json.loads(raw)
            if path == "/api/status":
                for job in payload["terminal_evidence"]:
                    job["stage_events"] = status_events
            else:
                payload["job"]["stage_events"] = receipt_events
            raw = json.dumps(payload).encode()
        return status, headers, raw
    gateway.relay = reported


STAGE_EVENTS = [{"sequence": 1, "stage": "erase", "state": "started"},
                {"sequence": 2, "stage": "erase", "state": "completed"}]


@pytest.mark.parametrize("status_events,once", [(STAGE_EVENTS, True), (STAGE_EVENTS[:1], False)])
@pytest.mark.parametrize("job_final", ["success", "failed"])
def test_result_logs_the_job_once_and_a_restart_rebuilds_it(tmp_path, job_final,
                                                            status_events, once):
    """The PPU's stage events are logged once, in RUN.EVIDENCE. A Job that
    differs from the evidence is logged whole. Either way a restart, also
    after a rotation, folds the Job the Manager held."""
    workflow, coord, gateway = make(tmp_path, gateway=FakeGateway(image=image(), job_final=job_final))
    _with_stage_events(gateway, status_events, STAGE_EVENTS)
    relay = gateway.relay

    def ack_lost(method, path, **kwargs):  # the Run stays open for the restart
        if method == "POST" and path.endswith("/evidence-ack"):
            raise TimeoutError("ACK response lost")
        return relay(method, path, **kwargs)
    gateway.relay = ack_lost
    _planned, run = run_once(workflow)
    held = dict(workflow._runs[run["run_id"]].job)
    assert held["stage_events"] == status_events
    logged = next(item for item in lines(workflow.journal_path)
                  if item["event"] == "RUN.RESULT")["data"]["set"]
    assert logged["receipt"][FROM_EVIDENCE] is True
    assert logged["job"] == ({"job_id": held["job_id"], "state": job_final} if once else held)
    workflow.production_log.rotate()
    restarted, _c, _g = make(tmp_path, coordinator=coord, gateway=gateway)
    assert restarted._runs[run["run_id"]].job == held


def test_unverifiable_evidence_rebuilds_no_job(tmp_path):
    workflow, coord, gateway = make(tmp_path)
    _with_stage_events(gateway, STAGE_EVENTS, STAGE_EVENTS)
    _planned, run = run_once(workflow)
    _logged, evidence = _result_and_evidence(workflow.journal_path)
    path = workflow.journal_path.parent / production_log.DIRECTORY_NAME / evidence["file"]
    data = bytearray(path.read_bytes())
    data[data.index(b'"sequence":1', evidence["offset"]) + len(b'"sequence":')] ^= 1
    path.write_bytes(bytes(data))
    restarted, _c, _g = make(tmp_path, coordinator=coord, gateway=gateway)
    loaded = restarted._runs[run["run_id"]]
    assert set(loaded.job) == {"job_id", "state"} and "job_id" not in loaded.receipt


def test_a_receipt_the_evidence_cannot_rebuild_is_logged_whole(tmp_path):
    workflow, _coord, _gateway = make(tmp_path)
    _planned, run = run_once(workflow)
    logged, evidence = _result_and_evidence(workflow.journal_path)
    job = evidence["data"]["evidence"]["job"]
    full = _receipt_from_job(logged, job)
    # A value the PPU record does not hold stays in the verdict.
    changed = json.loads(json.dumps(job))
    changed["result"]["image_size"] = full["observed_image_size"] + 1
    verdict = _receipt_verdict(full, changed)
    assert verdict["observed_image_size"] == full["observed_image_size"]
    assert _receipt_from_job(verdict, changed) == full
    # A Receipt without a field the rebuild would add is logged as it is.
    partial = {key: value for key, value in full.items() if key != "active_generation"}
    assert _receipt_verdict(partial, job) == partial


def test_restart_with_unverifiable_evidence_rebuilds_no_trusted_receipt(tmp_path):
    workflow, coord, gateway = make(tmp_path)
    _planned, run = run_once(workflow)
    _logged, evidence = _result_and_evidence(workflow.journal_path)
    path = workflow.journal_path.parent / production_log.DIRECTORY_NAME / evidence["file"]
    data = bytearray(path.read_bytes())
    line = data[evidence["offset"]:evidence["offset"] + evidence["length"]]
    at = line.index(b'"job_id":"', line.index(b'"evidence":')) + len(b'"job_id":"')
    data[evidence["offset"] + at] ^= 1                        # one byte inside the evidence
    path.write_bytes(bytes(data))
    restarted, _c, _g = make(tmp_path, coordinator=coord, gateway=gateway)
    receipt = restarted._runs[run["run_id"]].receipt
    assert "job_id" not in receipt and FROM_EVIDENCE not in receipt
    assert terminal_evidence(restarted._runs[run["run_id"]].as_dict()) == (
        False, "NO_TRUSTED_TERMINAL_JOB_STATE")


def test_receipt_rebuild_reads_evidence_only_at_restart(tmp_path):
    """D5 read cost: normal programming reads no evidence (first ACK uses the
    group it just wrote); a restart reads one line per loaded verdict Run."""
    workflow, coord, gateway = make(tmp_path)
    for _ in range(3):
        run_once(workflow)
    assert workflow.production_log.stats["evidence_reads"] == 0
    restarted, _c, _g = make(tmp_path, coordinator=coord, gateway=gateway)
    assert len(restarted._runs) == 3
    assert restarted.production_log.stats["evidence_reads"] == 3


def test_unverifiable_evidence_keeps_identity_and_never_acks_or_releases(tmp_path):
    """D5 recovery safety: a definite FAIL with SAFE_OFF verified whose ACK is
    still pending, its evidence altered on disk, then a restart. Identity,
    ownership and the lane hold stay; Retry is refused; every ACK retry
    re-verifies and sends nothing. RUN.EVIDENCE_INVALID is durable and logged
    once per failure (FIO-01 N3): another failure is logged again."""
    workflow, coord, gateway = make(tmp_path, gateway=FakeGateway(image=image(), job_final="failed"))
    relay = gateway.relay

    def lost(method, path, **kwargs):
        if method == "POST" and path.endswith("/evidence-ack"):
            raise TimeoutError("ACK response lost")
        return relay(method, path, **kwargs)
    gateway.relay = lost
    _planned, run = run_once(workflow)
    before = workflow._runs[run["run_id"]]
    assert run["outcome"] == "FAIL" and before.receipt["evidence_ack_pending"] is True
    assert retry_eligibility(before.as_dict())[0] is True
    _logged, evidence = _result_and_evidence(workflow.journal_path)
    path = workflow.journal_path.parent / production_log.DIRECTORY_NAME / evidence["file"]
    data = bytearray(path.read_bytes())
    line = data[evidence["offset"]:evidence["offset"] + evidence["length"]]
    data[evidence["offset"] + line.index(b'"job_id":"', line.index(b'"evidence":')) + 10] ^= 1
    path.write_bytes(bytes(data))
    sent = []

    def recorded(method, path, **kwargs):
        if method == "POST" and path.endswith("/evidence-ack"):
            sent.append(path)
        return relay(method, path, **kwargs)
    gateway.relay = recorded
    restarted, _c, _g = make(tmp_path, coordinator=coord, gateway=gateway)
    loaded = restarted._runs[run["run_id"]]
    assert (loaded.alias, loaded.site, loaded.job_submission_count) == (
        before.alias, before.site, before.job_submission_count)
    assert loaded.journal_dict()["plan"] == before.journal_dict()["plan"]   # logged identity
    assert loaded.plan["execution_owner_id"] == TEST_BATCH
    assert loaded.lane_held and "job_id" not in loaded.receipt
    assert retry_eligibility(loaded.as_dict()) == (False, "NO_TRUSTED_TERMINAL_JOB_STATE")
    log = restarted.production_log

    read_record, reads = log.read_record, []
    log.read_record = lambda *args: (reads.append(1), read_record(*args))[1]

    def retries(count):
        before = len(reads)
        for _ in range(count):
            restarted.retry_terminal_evidence_acks(restarted._record(ALIAS).endpoint)
        assert len(reads) == before + count                     # verified every time
        return [item["data"]["reason"] for item in lines(restarted.journal_path)
                if item["event"] == "RUN.EVIDENCE_INVALID"]
    syncs = log.stats["fsync_calls"]
    assert len(retries(3)) == 1 and log.stats["fsync_calls"] == syncs + 1
    path.rename(path.with_name("moved"))
    reasons = retries(2)
    assert len(reasons) == 2 and reasons[0] != reasons[1]
    path.with_name("moved").rename(path)
    assert len(retries(2)) == 3 and sent == []
    assert loaded.receipt["evidence_ack_pending"] is True


#: Gateway behaviour, Run outcome and what the ACK says about SAFE_OFF (#1987).
ENDED = {
    "success": ({}, "PASS", True),
    "failed": ({"job_final": "failed"}, "FAIL", True),
    "unproven": ({"job_final": "failed", "safe_off": False}, "FAIL", False),
    "denied": ({"job_final": "error", "worker_refusal": "denied"}, "BLOCKED", False),
}


@pytest.mark.parametrize("job_state", ENDED)
@pytest.mark.parametrize("ack_loss", [False, True, "expired"])
def test_terminal_evidence_ack_follows_durable_verification(tmp_path, ack_loss, job_state):
    """``expired``: the ACK response is lost and, before the retry, the PPU replay
    floor passed the ID and pruned it (PERF-04-03R CR02). The retry ends the
    Lost-ACK loop but is recorded as EXPIRED, never as a PPU-verified ACK."""
    behaviour, outcome, proven = ENDED[job_state]
    workflow, coord, gateway = ops_workflow(tmp_path, **behaviour)
    relay = gateway.relay
    attempts = []
    def transport(method, path, **kwargs):
        if method == "POST" and path.endswith("/evidence-ack"):
            stored = stored_journal(workflow.journal_path)
            run = stored["runs"][0]
            assert run["outcome"] == outcome
            assert run["receipt"]["evidence_ack_pending"] is True
            body = json.loads(kwargs["body"])
            assert (body["verified_outcome"], body["safe_off_verified"]) == (outcome, proven)
            assert body["job_id"] == run["receipt"]["job_id"]
            assert body["site_id"] == run["site_id"]
            assert body["ppu_id"] == run["receipt"]["ppu_id"]
            # The PPU's exact evidence is durable in the event log BEFORE the
            # ACK, once, with the digest the ACK carries (D5, CR08).
            line = next(item for item in lines(workflow.journal_path)
                        if item["event"] == "RUN.EVIDENCE")
            assert line["data"]["evidence_sha256"] == body["debug_evidence_sha256"]
            assert run["evidence_ref"]["sha256"] == body["debug_evidence_sha256"]
            proof = line["data"]["evidence"]
            assert production_log.record_digest(proof) == body["debug_evidence_sha256"]
            assert (proof["job_id"], proof["run_id"]) == (body["job_id"], run["run_id"])
            assert isinstance(proof["job"]["stage_events"], list)
            assert isinstance(proof["job"]["attempt_history"], list)
            assert "details" in proof["job"]["result"] and "error" in proof["job"]["result"]
            attempts.append(body)
            if ack_loss and len(attempts) == 1:
                raise TimeoutError("ACK response lost")
            if ack_loss == "expired":
                return 200, {}, b'{"ok": true, "evidence_ack": "EXPIRED"}'
            return 200, {}, b'{"ok": true, "evidence_ack": "ACKNOWLEDGED"}'
        return relay(method, path, **kwargs)
    gateway.relay = transport
    planned = workflow.plan(ALIAS, ops_body(["erase", "program", "verify"]))["plan"]
    started = workflow.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
    result = workflow.run_status(ALIAS, started["run"]["run_id"])["run"]
    assert result["outcome"] == outcome
    verdict = (result["reason"], result["receipt"]["safe_off_state"], retry_eligibility(result))
    run = workflow._runs[result["run_id"]]
    assert run.receipt["evidence_ack_pending"] is bool(ack_loss)
    assert ("evidence_ack" in run.receipt) is not bool(ack_loss)
    if ack_loss:
        restarted, _, _ = make(tmp_path, coordinator=coord, gateway=gateway)
        restarted.retry_terminal_evidence_acks(restarted._record(ALIAS).endpoint)
        run = restarted._runs[result["run_id"]]
        assert attempts[0] == attempts[1]
    assert run.receipt["evidence_ack_pending"] is False
    assert run.receipt["evidence_ack"] == ("EXPIRED" if ack_loss == "expired" else "ACKNOWLEDGED")
    stored = stored_journal(workflow.journal_path)["runs"][0]
    assert stored["evidence_ack"] == run.receipt["evidence_ack"]  # durable
    # The ACK is custody only: no result, safety state or Retry rule changed.
    after = run.as_dict()
    assert after["outcome"] == outcome
    assert (after["reason"], after["receipt"]["safe_off_state"], retry_eligibility(after)) == verdict


def _transport(gateway, ack=None, receipt=None):
    """``ack(body)`` answers an evidence ACK; ``receipt(job)`` sees or edits an exact Receipt."""
    relay = gateway.relay

    def transport(method, path, **kwargs):
        if ack is not None and path.endswith("/evidence-ack"):
            return gateway._resp(*ack(json.loads(kwargs["body"])))
        status, headers, raw = relay(method, path, **kwargs)
        if receipt is not None and method == "GET" and path.endswith("/receipt"):
            payload = json.loads(raw)
            receipt(payload["job"])
            raw = json.dumps(payload).encode()
        return status, headers, raw
    gateway.relay = transport


@pytest.mark.parametrize("missing", ["stage_events", "attempt_history", "original_job_binding", "result"])
def test_incomplete_evidence_of_an_unproven_fail_is_never_acknowledged(tmp_path, missing):
    sent, complete = [], []
    gateway = FakeGateway(image=image(), job_final="failed", safe_off=False)
    _transport(gateway, lambda body: sent.append(body) or (200, {"ok": True}),
               lambda job: None if complete else job.pop(missing))
    workflow, _, _ = make(tmp_path, gateway=gateway)
    _, result = run_once(workflow)
    endpoint, run = workflow._record(ALIAS).endpoint, workflow._runs[result["run_id"]]
    workflow.retry_terminal_evidence_acks(endpoint)
    assert run.outcome == "FAIL" and sent == [] and run.receipt["evidence_ack_pending"] is True
    assert not any(item["event"] == "RUN.EVIDENCE" for item in lines(workflow.journal_path))
    complete.append(True)
    workflow.retry_terminal_evidence_acks(endpoint)
    assert [body["safe_off_verified"] for body in sent] == [False]
    assert run.receipt["evidence_ack_pending"] is False


def test_an_older_ppu_keeps_the_receipt_until_it_is_updated(tmp_path):
    """New Controller, PPU before #1987: 400 for a FAIL without SAFE_OFF proof."""
    sent, updated = [], []
    gateway = FakeGateway(image=image(), job_final="failed", safe_off=False)

    def ppu(body):
        sent.append(body)
        return (200, {"ok": True, "evidence_ack": "ACKNOWLEDGED"}) if updated else (400, {"ok": False})
    _transport(gateway, ppu)
    workflow, coord, _ = make(tmp_path, gateway=gateway)
    _, result = run_once(workflow)
    endpoint = workflow._record(ALIAS).endpoint
    workflow.retry_terminal_evidence_acks(endpoint)
    assert workflow._runs[result["run_id"]].receipt["evidence_ack_pending"] is True
    restarted, _, _ = make(tmp_path, coordinator=coord, gateway=gateway)
    updated.append(True)
    restarted.retry_terminal_evidence_acks(endpoint)
    assert len(sent) == 3 and all(body == sent[0] for body in sent)
    assert sent[0]["safe_off_verified"] is False  # never overstated to be accepted
    assert restarted._runs[result["run_id"]].receipt["evidence_ack"] == "ACKNOWLEDGED"


def test_an_unknown_is_not_acknowledged_to_the_ppu_even_after_the_operator(tmp_path):
    sent = []
    gateway = FakeGateway(image=image(), post_raises=True)
    _transport(gateway, lambda body: sent.append(body) or (200, {"ok": True}))
    workflow, _, _ = make(tmp_path, gateway=gateway)
    _, result = run_once(workflow)
    assert result["outcome"] == "OUTCOME_UNKNOWN"
    workflow.acknowledge(ALIAS, result["run_id"], {"acknowledge": ACK_TOKEN})
    workflow.retry_terminal_evidence_acks(workflow._record(ALIAS).endpoint)
    assert sent == [] and workflow._runs[result["run_id"]].outcome == "OUTCOME_UNKNOWN"


def test_repeated_unproven_fails_leave_no_open_receipt_on_the_ppu(tmp_path):
    """The Manager's real ACK against the PPU's real Receipt store."""
    from plasma_core.job_logging import OutputManager, atomic_write_json
    store, answers = OutputManager(tmp_path / "ppu"), []
    gateway = FakeGateway(image=image(), job_final="failed", safe_off=False)

    def written(job):
        directory = store.job_directory(job["job_id"])
        atomic_write_json(directory / "job_state.json", job)
        atomic_write_json(directory / "result.json", {**job["result"], **{
            key: job[key] for key in ("job_id", "site_id", "operation", "state")}})

    def ppu(body):
        answers.append(store.acknowledge_evidence(**body))
        return 200, {"ok": True, "evidence_ack": answers[-1]}
    _transport(gateway, ppu, written)
    workflow, _, _ = make(tmp_path, gateway=gateway)
    for count in range(1, 9):
        _, result = run_once(workflow)
        assert (result["outcome"], result["reason"]) == ("FAIL", "SAFE_OFF_NOT_VERIFIED")
        use = store.measure_receipts()
        assert (len(use.names), use.diagnostics) == (0, count)
    assert answers == ["ACKNOWLEDGED"] * 8


def test_untrusted_terminal_evidence_is_never_acknowledged(tmp_path):
    gateway = FakeGateway(image=image(), echo=False)
    workflow, _, _ = make(tmp_path, gateway=gateway)
    relay = gateway.relay
    acks = []
    def transport(method, path, **kwargs):
        if path.endswith("/evidence-ack"):
            acks.append(path)
        return relay(method, path, **kwargs)
    gateway.relay = transport
    _, result = run_once(workflow)
    assert result["outcome"] != "PASS"
    assert not result["receipt"]["evidence_ack_pending"]
    logged = {item["event"]: item["data"] for item in lines(workflow.journal_path)}
    assert logged["RUN.RESULT"]["ppu_job"]["job_id"] == result["receipt"]["job_id"]  # kept, no ACK base
    assert "RUN.EVIDENCE" not in logged
    assert acks == []


@pytest.mark.parametrize("behaviour", [{}, {"job_final": "failed", "safe_off": False}])
def test_terminal_persistence_failure_prevents_evidence_ack(tmp_path, behaviour):
    gateway = FakeGateway(image=image(), **behaviour)
    workflow, _, _ = make(tmp_path, gateway=gateway)
    persist = workflow._emit_locked
    relay = gateway.relay
    def durable(*args, **kwargs):
        if any(isinstance(run.receipt, dict) for run in workflow._runs.values()):
            raise OSError("terminal journal unavailable")
        return persist(*args, **kwargs)
    workflow._emit_locked = durable
    acks = []
    def transport(method, path, **kwargs):
        if path.endswith("/evidence-ack"):
            acks.append(path)
        return relay(method, path, **kwargs)
    gateway.relay = transport
    try:
        run_once(workflow)
    except OSError:
        pass
    assert all(run.outcome != "OUTCOME_UNKNOWN" or
               run.receipt.get("evidence_ack_pending") is True
               for run in workflow._runs.values() if isinstance(run.receipt, dict))

    assert acks == []


def test_failed_append_fails_closed_and_is_never_claimed_durable(tmp_path):
    """A log write that fails is never reported as durable and latches new
    work; the log keeps the last durable state (recovery reads that)."""
    from plasma_manager.programming import _Run

    workflow, _, _ = make(tmp_path)
    run = _Run("a" * 32, ALIAS, 1, {})
    with workflow._lock:
        workflow._runs[run.run_id] = run
        workflow._emit_locked([workflow._run_event(run, "RUN.ACCEPTED", "test", new=True)])
    log = workflow.production_log

    def unavailable(*args, **kwargs):
        raise OSError("journal unavailable")

    log.append = unavailable
    with pytest.raises(OSError):
        workflow._update(run, state="finished", outcome="PASS")
    assert workflow._journal_failure == "RUN_JOURNAL_OSError"
    assert log.entities("run")[run.run_id]["outcome"] is None      # not claimed durable
    del log.append                                                  # storage is back,
    planned = workflow.plan(ALIAS, plan_body())["plan"]
    with pytest.raises(ProgrammingError):                           # yet the latch holds
        workflow.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
