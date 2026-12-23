"""Console B3 body (``installManagerPpuBundle``) is accepted by the Manager.

The Console sends ``mode: "activate"`` for both of its B3 buttons ("Install
Only" = activate without FPGA load, "Install and Load FPGA" = activate with
FPGA load), which is the PPU default the Console relied on before ``mode``
became mandatory. The exact key set is locked against the TypeScript source by
``controller/web/tests/ppu-generic-bundle-pr3-contract.test.mjs``.
"""
from __future__ import annotations

import pytest

from plasma_manager.bootstrap import (
    BootstrapManagerError, BootstrapRequestRefused, ManagerBootstrapCoordinator,
)

UPLOAD = "a" * 32
DIGEST = "b" * 64
ADMISSION = "c" * 32
DEVICE = "ppu-device-" + "0" * 32


def console_b3_body(fpga_load: bool) -> dict:
    # Mirrors controller/web/app/engineering/ppu-bootstrap-api.ts installManagerPpuBundle.
    return {"kind": "bundle", "upload_id": UPLOAD, "archive_sha256": DIGEST,
            "admission_transaction_id": ADMISSION, "mode": "activate",
            "fpga_load": fpga_load}


class FakeBootstrapClient:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    def start_deployment(self, token: str, device_id, body: dict):
        self.sent.append(body)
        authorization = body["authorization"]
        return 202, {"ok": True, "deployment": {
            "upload_id": body["upload_id"], "state": "queued",
            "admission_transaction_id": ADMISSION, "mode": body["mode"],
            "fpga_load": body["fpga_load"],
            "owner_authorization": {"status": "OWNER_AUTHORIZED",
                                    "action": authorization["action"],
                                    "subject_sha256": DIGEST},
        }}


def coordinator(client: FakeBootstrapClient) -> ManagerBootstrapCoordinator:
    instance = ManagerBootstrapCoordinator(None, None, 1.0)
    instance._authenticated = lambda alias: (alias, None, client, {}, DEVICE, "t" * 43)
    return instance


@pytest.mark.parametrize(("fpga_load", "action"), [
    (False, "bundle.activate"),
    (True, "bundle.activate-fpga-load"),
])
def test_console_b3_body_is_accepted_and_forwards_activate_mode(fpga_load, action):
    client = FakeBootstrapClient()
    status, response = coordinator(client).start_deployment("z2", console_b3_body(fpga_load))
    assert status == 202 and response["ok"] is True
    (sent,) = client.sent
    assert set(sent) == {"kind", "upload_id", "mode", "fpga_load", "authorization"}
    assert sent["mode"] == "activate" and sent["fpga_load"] is fpga_load
    assert sent["authorization"]["action"] == action


def test_console_b3_body_without_mode_is_still_rejected():
    body = console_b3_body(False)
    del body["mode"]
    client = FakeBootstrapClient()
    with pytest.raises(BootstrapManagerError, match="mode and fpga_load"):
        coordinator(client).start_deployment("z2", body)
    assert client.sent == []


# --- ADR-0004 Job FPGA resolution: plan pass-through, owner-authorized execute ---

PLAN_TX = "d" * 32
FPGA_SHA = "e" * 64


class FakeFpgaClient:
    def __init__(self, deployment=None) -> None:
        self.sent: list[dict] = []
        self.deployment = deployment

    def start_deployment(self, token: str, device_id, body: dict):
        self.sent.append(body)
        if "requirement" in body:
            return 200, {"ok": True, "deployment": {"state": "fpga_reused"}}
        authorization = body["authorization"]
        return 202, {"ok": True, "deployment": self.deployment or {
            "kind": "fpga-resolve", "state": "queued", "plan_transaction_id": PLAN_TX,
            "owner_authorization": {"status": "OWNER_AUTHORIZED",
                                    "action": authorization["action"],
                                    "subject_sha256": authorization["subject_sha256"]}}}


def test_fpga_resolve_plan_passes_the_exact_requirement_without_authorization():
    client = FakeFpgaClient()
    requirement = {"site_ids": [1, 2], "operations": ["erase", "program", "verify"]}
    status, _ = coordinator(client).start_deployment(
        "z2", {"kind": "fpga-resolve", "requirement": requirement})
    assert status == 200
    assert client.sent == [{"kind": "fpga-resolve", "requirement": requirement}]


@pytest.mark.parametrize("body", [
    {"kind": "fpga-resolve"},
    {"kind": "fpga-resolve", "requirement": {"site_ids": [1]}},
    {"kind": "fpga-resolve", "requirement": {"site_ids": [1], "operations": ["program"]},
     "image_id": "x"},
    {"kind": "fpga-resolve", "plan_transaction_id": PLAN_TX},
    {"kind": "fpga-resolve", "plan_transaction_id": "D" * 32, "asset_set_sha256": FPGA_SHA},
    {"kind": "fpga-resolve", "plan_transaction_id": PLAN_TX, "asset_set_sha256": "e" * 63},
    {"kind": "fpga-resolve", "plan_transaction_id": PLAN_TX, "asset_set_sha256": FPGA_SHA,
     "authorization": {}},
])
def test_fpga_resolve_rejects_inexact_bodies_before_any_ppu_request(body):
    client = FakeFpgaClient()
    with pytest.raises(BootstrapManagerError):
        coordinator(client).start_deployment("z2", body)
    assert client.sent == []


def test_fpga_resolve_execute_issues_the_existing_fpga_load_owner_action():
    from plasma_manager.owner_authorization import ACTIVATE_FPGA_LOAD
    client = FakeFpgaClient()
    status, response = coordinator(client).start_deployment("z2", {
        "kind": "fpga-resolve", "plan_transaction_id": PLAN_TX, "asset_set_sha256": FPGA_SHA})
    assert status == 202 and response["deployment"]["state"] == "queued"
    (sent,) = client.sent
    assert set(sent) == {"kind", "plan_transaction_id", "authorization"}
    authorization = sent["authorization"]
    assert authorization["action"] == ACTIVATE_FPGA_LOAD
    assert authorization["subject_sha256"] == FPGA_SHA
    assert authorization["transaction_id"] == PLAN_TX
    assert authorization["device_id"] == DEVICE


@pytest.mark.parametrize("deployment", [
    {"kind": "fpga-resolve", "state": "fpga_planned", "plan_transaction_id": PLAN_TX},
    {"kind": "fpga-resolve", "state": "queued", "plan_transaction_id": "f" * 32,
     "owner_authorization": {"status": "OWNER_AUTHORIZED",
                             "action": "bundle.activate-fpga-load", "subject_sha256": FPGA_SHA}},
    {"kind": "fpga-resolve", "state": "queued", "plan_transaction_id": PLAN_TX,
     "owner_authorization": {"status": "OWNER_AUTHORIZED",
                             "action": "bundle.activate", "subject_sha256": FPGA_SHA}},
])
def test_fpga_resolve_execute_requires_a_queued_owner_authorized_answer(deployment):
    client = FakeFpgaClient(deployment)
    with pytest.raises(BootstrapManagerError, match="not a queued transaction"):
        coordinator(client).start_deployment("z2", {
            "kind": "fpga-resolve", "plan_transaction_id": PLAN_TX,
            "asset_set_sha256": FPGA_SHA})
    assert len(client.sent) == 1


EXECUTE = {"kind": "fpga-resolve", "plan_transaction_id": PLAN_TX, "asset_set_sha256": FPGA_SHA}


def answering(status, response):
    client = FakeBootstrapClient()
    client.start_deployment = lambda *_args: (status, response)
    return coordinator(client)


@pytest.mark.parametrize("body", [console_b3_body(False), EXECUTE])
@pytest.mark.parametrize("answer, code", [
    ({"error": "bootstrap_request_rejected", "message": "B3_B2_ADMISSION_EXPIRED"},
     "B3_B2_ADMISSION_EXPIRED"),
    ({"error": "operation_state_refused", "code": "DEPLOYMENT_RUNNING"}, "DEPLOYMENT_RUNNING"),
])
def test_the_ppus_own_refusal_is_a_known_result(body, answer, code):
    with pytest.raises(BootstrapRequestRefused, match="not a queued transaction") as refused:
        answering(409, {"ok": False, **answer}).start_deployment("z2", body)
    assert refused.value.code == code


@pytest.mark.parametrize("body", [console_b3_body(False), EXECUTE])
@pytest.mark.parametrize("status, response", [
    (401, {"ok": False, "error": "bootstrap_request_rejected", "message": "X"}),
    (500, {"ok": False, "error": "bootstrap_request_rejected", "message": "X"}),
    (409, {"ok": True, "error": "bootstrap_request_rejected", "message": "X"}),
    (409, {"ok": False, "error": "something_else", "message": "X"}),
    (409, {"ok": False, "error": "bootstrap_request_rejected"}),
    (202, {"ok": True, "deployment": {"state": "recovery_required"}}),
])
def test_any_other_answer_is_not_a_refusal(body, status, response):
    with pytest.raises(BootstrapManagerError) as unproven:
        answering(status, response).start_deployment("z2", body)
    assert not isinstance(unproven.value, BootstrapRequestRefused)
