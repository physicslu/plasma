"""ISO-01 P2 (F4): one PPU's malformed HTTP answer stays that PPU's failure.

The malformed bytes cross a real loopback socket and the real PPUHttpClient, so
the parser errors are the ones urllib and json raise. Host-only; no device.
"""
from __future__ import annotations

import socket
import threading

import pytest

from plasma_manager.client import PPUHTTPError, PPUHttpClient, PPUTransportError
from plasma_manager.config import ManagerConfig, PPURegistryEntry
from plasma_manager.fleet import FleetAggregator

from .test_programming_batch_lanes import Harness
from .test_programming_batch_targets import one, with_start

OK = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"


def body(data: bytes, length: int | None = None) -> bytes:
    return OK + b"Content-Length: %d\r\n\r\n" % (len(data) if length is None else length) + data


MALFORMED = {
    "status_line": b"\x00garbage\r\n\r\n",
    "status_code": b"HTTP/1.1 abc OK\r\n\r\n",
    "empty": b"",
    "header_too_long": b"HTTP/1.1 200 OK\r\nX: " + b"a" * 70000 + b"\r\n\r\n",
    "too_many_headers": b"HTTP/1.1 200 OK\r\n" + b"X: a\r\n" * 200 + b"\r\n",
    "truncated_body": body(b'{"ok":', 500),
    "bad_chunk": OK + b"Transfer-Encoding: chunked\r\n\r\nZZ\r\n{}\r\n",
    "error_truncated_body": b"HTTP/1.1 500 X\r\nContent-Length: 500\r\n\r\n{",
    "not_utf8": body(b"\xff\xfe\x00"),
    "not_json": body(b"<html>"),
    "json_null": body(b"null"),
    "json_list": body(b"[]"),
    "json_empty": body(b"{}"),
    "json_wrong_types": body(b'{"ok": true, "ppu": [], "sites": 5, "terminal_evidence": {}}'),
    "json_wrong_inner": body(b'{"ok": true, "ppu": {"active_asset_set": 1, "resource_reservation": 2}, "sites": [3]}'),
    "json_deep": body(b"[" * 100000),
}


class RawServer:
    """Answers every connection with the same bytes."""

    def __init__(self, answer: bytes) -> None:
        self.answer = answer
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.endpoint = f"http://127.0.0.1:{self.listener.getsockname()[1]}"
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                peer, _ = self.listener.accept()
            except OSError:
                return
            with peer:
                try:
                    peer.recv(65536)
                    peer.sendall(self.answer)
                except OSError:
                    pass

    def close(self) -> None:
        self.listener.close()


@pytest.fixture
def raw(request):
    server = RawServer(MALFORMED[request.param])
    yield server
    server.close()


@pytest.mark.parametrize("raw", list(MALFORMED), indirect=True)
def test_malformed_answer_blocks_only_its_ppu_and_recovers_without_restart(tmp_path, raw):
    h = Harness(tmp_path, (1,), aliases=("bad", "good"))
    client = h.workflow.gateway_client_factory(
        h.workflow.registry.record_by_alias("bad").endpoint, 1)
    healthy, armed = client.relay, threading.Event()
    wire = PPUHttpClient(raw.endpoint, 2.0)

    def relay(method, path, **kwargs):
        if armed.is_set() and method == "GET":
            return wire.relay(method, path, **kwargs)
        return healthy(method, path, **kwargs)

    client.relay = relay
    admission = h.batches._site_block

    def block(alias, site, **kwargs):
        if alias == "bad":
            armed.set()
        return admission(alias, site, **kwargs)

    h.batches._site_block = block
    h.start([one("bad", 1), one("good", 1)])
    batch = h.finish()
    units = {unit["ppu_alias"]: unit for unit in batch["units"]}
    # The bad PPU is refused with an explicit reason and got no Job.
    assert units["bad"]["outcome"] == "BLOCKED" and units["bad"]["reason"]
    assert units["bad"]["failure_domain"] in ("TARGET_STATE_UNAVAILABLE", "TARGET_NOT_READY")
    assert h.gateways["bad"].posts == []
    # The healthy PPU submitted, completed and ACKed.
    assert units["good"]["outcome"] == "PASS" and len(h.gateways["good"].posts) == 1
    run = next(r for r in h.workflow._runs.values() if r.alias == "good")
    assert run.receipt["evidence_ack_pending"] is False
    assert h.workflow._control_failure is None and h.batches._control_failure is None
    # The fault clears: the same Manager programs that PPU again.
    armed.clear()
    h.batches._site_block = admission
    h.start([one("bad", 1)])
    assert h.finish()["outcome"] == "PASS"


#: Phase -> which request of the bad PPU is answered with malformed bytes.
PHASES = {
    "reservation": (lambda method, path: path == "/api/resource-reservations", "BLOCKED", 0),
    "submission": (lambda method, path: path == "/api/jobs", "OUTCOME_UNKNOWN", 1),
}


@pytest.mark.parametrize("phase", list(PHASES))
@pytest.mark.parametrize("raw", ["status_line", "truncated_body", "bad_chunk", "json_deep"],
                         indirect=True)
def test_malformed_write_answer_is_never_guessed_or_resent(tmp_path, raw, phase):
    """A lost submission verdict stays UNKNOWN and is sent once; peers go on."""
    match, outcome, sent = PHASES[phase]
    h = Harness(tmp_path, (1,), aliases=("bad", "good"))
    client = h.workflow.gateway_client_factory(
        h.workflow.registry.record_by_alias("bad").endpoint, 1)
    healthy, wire, writes = client.relay, PPUHttpClient(raw.endpoint, 2.0), []

    def relay(method, path, **kwargs):
        if method == "POST" and match(method, path):
            writes.append(path)
            return wire.relay(method, path, **kwargs)
        return healthy(method, path, **kwargs)

    client.relay = relay
    h.start([one("bad", 1), one("good", 1)], retry_limit=3)
    units = {unit["ppu_alias"]: unit for unit in h.finish()["units"]}
    assert units["bad"]["outcome"] == outcome and units["bad"]["reason"]
    assert writes.count("/api/jobs") == sent
    assert units["good"]["outcome"] == "PASS"
    assert h.workflow._control_failure is None and h.batches._control_failure is None
    assert (h.workflow._unknown_latched("bad") is not None) is (outcome == "OUTCOME_UNKNOWN")
    assert h.workflow._unknown_latched("good") is None


NODE = {"ppu_id": "ppu-1", "facility_id": "f", "model": "m", "site_count": 1,
        "enabled_site_count": 1}


class HealthyPPU:
    def __init__(self, endpoint, timeout):
        self.ppu = {**NODE, "ppu_id": endpoint}

    def liveness(self):
        return 200, {"ok": True, "gateway": "alive"}

    def readiness(self):
        return 200, {"ok": True, "execution": "ready", "ppu_id": self.ppu["ppu_id"]}

    def node(self):
        from plasma_manager.fleet import PPU_FLEET_CONTRACT_VERSION
        return 200, {"ok": True, "contract_version": PPU_FLEET_CONTRACT_VERSION,
                     "node_role": "ppu", "manager_required": False, "ppu": self.ppu}

    def status(self):
        return 200, {"ok": True, "ppu": self.ppu, "sites": [{"site_id": 1}]}


@pytest.mark.parametrize("raw", [name for name in MALFORMED if name != "empty"], indirect=True)
def test_observation_marks_only_that_ppu_unconfirmed_and_recovers(raw):
    good, faulty = "http://good", threading.Event()
    faulty.set()

    def factory(endpoint, timeout):
        if endpoint == raw.endpoint and faulty.is_set():
            return PPUHttpClient(endpoint, timeout)
        return HealthyPPU(endpoint, timeout)

    fleet = FleetAggregator(ManagerConfig(ppus=(
        PPURegistryEntry(endpoint=raw.endpoint), PPURegistryEntry(endpoint=good))), factory)
    bad_view, good_view = fleet.fleet_snapshot()["ppus"]
    # An answer arrived, so this is not reported as a network outage.
    assert bad_view["transport_state"] == "reachable"
    assert bad_view["gateway_live"] is False and bad_view["execution_ready"] is False
    assert bad_view["errors"] and bad_view["ppu"] is None
    assert good_view["execution_ready"] is True and good_view["errors"] == []
    with pytest.raises(PPUTransportError):
        fleet.latest_status(raw.endpoint)
    assert fleet.latest_status(good)[1]["sites"] == [{"site_id": 1}]
    faulty.clear()
    recovered = fleet.fleet_snapshot()["ppus"][0]
    assert recovered["execution_ready"] is True and recovered["errors"] == []


def test_error_type_separates_malformed_http_from_a_lost_connection():
    for name, transport in (("status_line", False), ("error_truncated_body", False), ("empty", True)):
        server = RawServer(MALFORMED[name])
        try:
            with pytest.raises(PPUHTTPError) as caught:
                PPUHttpClient(server.endpoint, 2.0).liveness()
        finally:
            server.close()
        assert isinstance(caught.value, PPUTransportError) is transport
