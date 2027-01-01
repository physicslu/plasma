"""#1871: a removed PPU's pending evidence ACKs are told before the removal and
closed only by a person, never as an ACK. Real Batch coordinator, workflow and
production log; the PPUs are in-process fakes. Host-only; no device."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from plasma_manager import asgi, production_log as pl
from plasma_manager.bootstrap_server import BootstrapManagerRequest
from plasma_manager.programming import ProgrammingError
from plasma_manager.registry import PPURegistryStore
from plasma_manager.server import PPUOperationGate

from .test_ack_backlog_isolation import Bench

CLOSE = {"ppu_alias": "bad", "reason": "board is broken", "close": "PPU_REMOVED_FOR_GOOD"}


def refused(bench, body, status, code):
    with pytest.raises(ProgrammingError) as exc:
        bench.workflow.close_without_ack(body)
    assert (exc.value.status, exc.value.code) == (status, code)


def removed(tmp_path, count):
    bench = Bench(tmp_path)
    bench.fill(count)
    del bench.registry["bad"]
    return bench


def history(bench):
    return b"".join(path.read_bytes() for path in
                    sorted(bench.workflow.production_log.history.iterdir()) if path.is_file())


@pytest.mark.parametrize("count", (0, 1, 64))
def test_the_numbers_before_a_removal(tmp_path, count):
    bench = Bench(tmp_path)
    bench.fill(count)
    assert bench.workflow.open_items("bad") == {"pending_acks": count, "unknown_runs": 0}
    assert bench.workflow.open_items("good") == {"pending_acks": 0, "unknown_runs": 0}
    assert bench.workflow.removed_ppu_acks()["removed_ppus"] == []
    del bench.registry["bad"]
    assert bench.workflow.removed_ppu_acks()["removed_ppus"] == (
        [{"ppu_alias": "bad", "pending_acks": count, "unknown_runs": 0}] if count else [])


@pytest.mark.parametrize("count", (1, 64))
def test_a_person_closes_them_and_it_is_never_an_ack(tmp_path, count):
    bench = removed(tmp_path, count)
    pending, before, sent = bench.pending(), history(bench), len(bench.acks)
    posts = len(bench.gateways["bad"].posts)
    answer = bench.workflow.close_without_ack({**CLOSE, "actor": "station"})
    assert len(answer["closed"]) == count and not bench.pending()
    assert len(bench.acks) == sent and len(bench.gateways["bad"].posts) == posts
    for _ in range(2):  # the same after a restart
        runs = [r for r in bench.workflow._runs.values() if r.receipt["job_id"] in pending]
        assert {r.receipt["evidence_ack"] for r in runs} <= {"CLOSED_WITHOUT_ACK"}
        assert {r.outcome for r in runs} <= {"PASS"}
        assert not bench.pending()
        bench.restart()
    after = history(bench)
    assert after.startswith(before)  # only appended
    lines = [json.loads(line.split(b"\t", 1)[1]) for line in after[len(before):].splitlines()
             if b"RUN.CLOSED_WITHOUT_ACK" in line]
    assert len(lines) == count
    assert all((d["actor"], d["reason"], d["full_receipt_kept"]) ==
               ("station", "board is broken", True) for d in lines)
    assert b"RUN.ACKED" not in after[len(before):]
    refused(bench, CLOSE, 404, "pending_ack_not_found")


def test_old_files_are_free_again(tmp_path):
    bench = removed(tmp_path, 1)
    log = bench.workflow.production_log
    first = log._file
    for _ in range(3):
        bench.passes("good")
        log.rotate()
    assert first in pl._log_files(log.directory)
    with pytest.raises(pl.ProductionLogError):
        pl.refuse_open_items(log.directory)
    bench.workflow.close_without_ack(CLOSE)
    for _ in range(3):
        bench.passes("good")
        log.rotate()
    assert first not in pl._log_files(log.directory)
    pl.refuse_open_items(log.directory)


def test_a_registered_ppu_is_refused_and_still_delivers(tmp_path):
    bench = Bench(tmp_path)
    bench.fill(1)
    refused(bench, CLOSE, 409, "ppu_still_registered")
    del bench.registry["bad"]
    bench.registry["bad"] = bench.endpoints["bad"]  # back under the old alias
    bench.lost = False
    bench.workflow.retry_terminal_evidence_acks(bench.endpoints["bad"])
    assert not bench.pending()
    assert {r.receipt["evidence_ack"] for r in bench.workflow._runs.values()} == {"ACKNOWLEDGED"}


def test_an_unknown_run_is_counted_and_never_closed_here(tmp_path):
    bench = removed(tmp_path, 2)
    run = next(iter(bench.workflow._runs.values()))
    run.outcome, run.acknowledged = "OUTCOME_UNKNOWN", False
    assert bench.workflow.open_items("bad") == {"pending_acks": 2, "unknown_runs": 1}
    bench.workflow.close_without_ack(CLOSE)
    assert (run.outcome, run.acknowledged) == ("OUTCOME_UNKNOWN", False)
    assert bench.workflow.open_items("bad") == {"pending_acks": 0, "unknown_runs": 1}


@pytest.mark.parametrize("change", (
    {"close": "yes"}, {"reason": " "}, {"reason": "a\nb"}, {"reason": "x" * 201}, {"ppu_alias": 1},
    {"actor": "machine:robot"}, {"extra": 1}))
def test_a_wrong_request_closes_nothing(tmp_path, change):
    bench = removed(tmp_path, 1)
    refused(bench, {**CLOSE, **change}, 400, "invalid_request")
    assert len(bench.pending()) == 1


def test_an_ack_on_its_way_is_not_closed(tmp_path):
    bench = removed(tmp_path, 1)
    bench.workflow._ack_inflight.add(next(iter(bench.workflow._runs)))
    refused(bench, CLOSE, 409, "evidence_ack_in_flight")
    assert len(bench.pending()) == 1


def test_the_removal_and_the_close_over_http(tmp_path):
    bench = Bench(tmp_path / "bench")
    bench.fill(2)
    store = PPURegistryStore((), tmp_path / "registry.json")
    store.add(alias="bad", endpoint="http://127.0.0.2:18080")
    store.add(alias="good", endpoint="http://127.0.0.3:18080")
    bench.workflow.registry = store

    class RequestType(BootstrapManagerRequest):
        programming_workflow = bench.workflow
        registry_store = store
        operation_gate = PPUOperationGate()
        _platform_write_block = lambda self, alias: None  # noqa: E731
        _alias_has_active_execution = lambda self, alias: False  # noqa: E731

    client = TestClient(asgi.create_app(RequestType), client=("127.0.0.1", 1))
    route = "/api/programming/removed-ppu-acks"

    def asked(method, path, body=None):
        reply = client.request(method, path, **({} if body is None else {"json": body}))
        return reply.status_code, reply.json()

    status, body = asked("DELETE", "/api/registry/bad")
    assert (status, body["error"]["code"], body["open_items"]) == (
        409, "ppu_open_items", {"pending_acks": 2, "unknown_runs": 0})
    assert store.record_by_alias("bad") is not None
    assert asked("DELETE", "/api/registry/bad?open_items=yes")[0] == 409
    assert asked("POST", route, CLOSE)[1]["error"]["code"] == "ppu_still_registered"
    # Numbers that cannot be read are never "nothing open".
    RequestType._open_items, kept = (lambda self, alias: None), RequestType._open_items
    assert asked("DELETE", "/api/registry/good")[1]["open_items"] is None
    RequestType._open_items = kept
    assert asked("DELETE", "/api/registry/good")[0] == 200  # nothing open: as before
    assert asked("DELETE", "/api/registry/bad?open_items=confirmed")[0] == 200
    assert store.record_by_alias("bad") is None
    assert asked("GET", route)[1]["removed_ppus"] == [
        {"ppu_alias": "bad", "pending_acks": 2, "unknown_runs": 0}]
    assert asked("POST", route, {**CLOSE, "close": ""})[0] == 400
    status, body = asked("POST", route, CLOSE)
    assert status == 200 and len(body["closed"]) == 2
    assert asked("GET", route)[1]["removed_ppus"] == []
