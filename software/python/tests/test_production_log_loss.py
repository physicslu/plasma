"""A lost or damaged production log blocks programming only (#1950, R2)."""
from __future__ import annotations

from http import HTTPStatus
from pathlib import Path
import subprocess
import sys

import pytest

from plasma_manager import production_log as pl
from plasma_manager.bootstrap_server import BootstrapManagerRequest
from plasma_manager.config import ManagerConfig, PPURegistryEntry
from plasma_manager.server import configure_manager_request

from .test_bundle_programming_workflow import (
    ACK_TOKEN, ALIAS, CONFIRM_TOKEN, FakeGateway, image, make, plan_body, run_once)


def start(root: Path):
    """One Manager start: the same configuration step the service runs."""
    class Request(BootstrapManagerRequest):
        answer = None

        def _json(self, status, payload):
            type(self).answer = (int(status), payload)
    config = ManagerConfig("127.0.0.1", 18180, 1.0, 1.0,
                           (PPURegistryEntry("http://ppu.invalid:18080", "one"),),
                           registry_state_path=root / "registry.json")
    configure_manager_request(config, Request)
    return Request


def stop(request) -> None:
    if request.programming_workflow is not None:
        request.programming_workflow.production_log.close()


def ask(request):
    """A programming request, as the HTTP layer dispatches it."""
    handler = object.__new__(request)
    handler._programming_call(lambda: (HTTPStatus.ACCEPTED, handler._batches().start_batch({})))
    return request.answer


def used(root: Path) -> Path:
    request = start(root)
    request.prepare_programming()
    request.programming_workflow.production_log.notice("SYS", "INFO", "TEST.EVENT", "in use")
    stop(request)
    return root / pl.DIRECTORY_NAME


def tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and p.name != pl.LOCK_NAME}


def test_a_first_start_creates_the_log_and_a_restart_keeps_it(tmp_path):
    directory = used(tmp_path)
    assert (directory / pl.HEAD_NAME).is_file()
    request = start(tmp_path)
    assert request._programming().production_log.fresh is False
    assert ask(request)[0] == HTTPStatus.BAD_REQUEST        # admission judges the request itself
    stop(request)


def lose(root: Path, how: str) -> None:
    directory = root / pl.DIRECTORY_NAME
    newest = pl._log_files(directory)[-1]
    if how in ("log", "log_and_registry", "log_and_history"):
        for path in directory.iterdir():
            path.unlink()
        directory.rmdir()
    if how == "log_and_registry":
        (root / "registry.json").unlink()
    if how == "log_and_history":
        for path in (root / pl.HISTORY_DIRECTORY_NAME).iterdir():
            path.unlink()
    if how == "head":
        (directory / pl.HEAD_NAME).unlink()
    if how == "head_damaged":
        (directory / pl.HEAD_NAME).write_bytes(b"{")
    if how == "event_damaged":
        with (directory / newest).open("ab") as stream:
            stream.write(b"garbage\n")
    if how == "head_and_events":            # an empty LOG.OPEN file is no proof of a first start
        (directory / pl.HEAD_NAME).unlink()
        for name in pl._log_files(directory):
            path = directory / name
            path.write_bytes(path.read_bytes().split(b"\n")[0] + b"\n")
        (root / "registry.json").unlink()


@pytest.mark.parametrize("how, code", [
    ("log", "production_log_missing"),
    ("log_and_registry", "production_log_missing"),
    ("log_and_history", "production_log_missing"),
    ("head", "production_log_missing"),
    ("head_and_events", "production_log_missing"),
    ("head_damaged", "production_log_head_unreadable"),
    ("event_damaged", "production_log_corrupt"),
])
def test_a_lost_log_blocks_programming_with_its_reason_and_changes_nothing(tmp_path, how, code):
    used(tmp_path)
    lose(tmp_path, how)
    if how == "head":
        code = "production_log_head_missing"      # events without a HEAD: already refused
    before = {k: v for k, v in tree(tmp_path).items() if k != "registry.json"}
    for _restart in range(2):
        request = start(tmp_path)                 # the Manager itself starts
        request.prepare_programming()
        assert request.bootstrap_coordinator is not None   # recovery and pairing go on
        status, payload = ask(request)
        assert (status, payload["error"]["code"]) == (HTTPStatus.SERVICE_UNAVAILABLE, code)
        assert "Programming is blocked" in payload["error"]["message"]
        assert request.programming_workflow is None
    assert {k: v for k, v in tree(tmp_path).items() if k != "registry.json"} == before


def test_programming_returns_when_the_original_files_do(tmp_path):
    directory = used(tmp_path)
    directory.rename(tmp_path / "aside")
    request = start(tmp_path)
    assert ask(request)[0] == HTTPStatus.SERVICE_UNAVAILABLE
    (directory / pl.LOCK_NAME).unlink()
    directory.rmdir()
    (tmp_path / "aside").rename(directory)
    assert ask(request)[0] == HTTPStatus.BAD_REQUEST
    stop(request)


def test_mock_fleet_stop_reports_the_log_reason(tmp_path):
    used(tmp_path)
    lose(tmp_path, "log")
    request = start(tmp_path)
    handler = object.__new__(request)
    handler.command = "POST"
    handler._read_json_object = dict

    class Fleet:
        def stop(self):
            handler._batches()
    request.mock_fleet = Fleet()
    assert handler._mock_fleet_request("/api/mock-fleet/stop") is True
    assert request.answer[0] == HTTPStatus.SERVICE_UNAVAILABLE
    assert request.answer[1]["error"]["code"] == "production_log_missing"


def start_new(root: Path, archive: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-m", "plasma_manager.production_log", "start-new",
                           str(root), str(archive)], capture_output=True, text=True)


def results(root: Path, older: bool = False) -> Path:
    """A used Controller with one PASS and one UNKNOWN Cycle in two files."""
    log = pl.ProductionLog(root / pl.DIRECTORY_NAME)
    if older:                       # it never deletes a log file (#1957)
        log._reclaim = lambda: None
    for n, outcome in enumerate(("PASS", "OUTCOME_UNKNOWN")):
        log.append([
            pl.event("RUN.RESULT", outcome, category="DAT",
                     **{"set": {"outcome": outcome, "reason": "TEST"}}),
            pl.event("CYCLE.SETTLED", outcome, category="DAT",
                     record={"type": "probe", "batch_id": "b1", "n": n, "outcome": outcome})],
            barrier=True)
        log.rotate("manual")
    log.close()
    return root / pl.HISTORY_DIRECTORY_NAME


def counted(root: Path) -> list[str]:
    """What Production History counts, through the running Manager."""
    request = start(root)
    batches = object.__new__(request)._batches()
    found = [line["data"]["record"]["outcome"]
             for line in batches.production_log.scan(events=("CYCLE.SETTLED",))]
    stop(request)
    return found


def sequence(directory: Path) -> list[int]:
    return [record["seq"] for name in pl._log_files(directory)
            for _offset, _length, record in pl.iter_lines(directory / name)]


@pytest.mark.parametrize("case", ["log lost", "log damaged", "all state archived",
                                  "history short", "history from an older Manager missing"])
def test_a_new_log_keeps_history_and_unknowns_and_repeats_nothing(tmp_path, case):
    state, archive = tmp_path / "state", tmp_path / "state.archive.1"
    state.mkdir()
    history = results(state, older="older Manager" in case)
    full = tree(history)
    refused = start_new(state, tmp_path)
    assert refused.returncode != 0 and "PRODUCTION_LOG_EXISTS" in refused.stderr
    assert tree(history) == full
    names = pl._log_files(history)
    if case == "all state archived":
        state.rename(archive)
        state.mkdir()
    else:
        archive.mkdir()
        if case == "log lost":
            for path in (state / pl.DIRECTORY_NAME).iterdir():
                path.unlink()
        else:
            (state / pl.DIRECTORY_NAME).rename(archive / pl.DIRECTORY_NAME)
    if case == "log damaged":        # the permanent record knows more than the log
        path = archive / pl.DIRECTORY_NAME / names[1]
        path.write_bytes(b"garbage\n" + b"".join(path.read_bytes().splitlines(True)[2:]))
    if case == "history short":      # a crash before the last lines reached it
        path = history / names[-2]
        for name in names[-1:]:
            (history / name).unlink()
        path.write_bytes(path.read_bytes()[:-30])
    if case == "history from an older Manager missing":
        for name in names[:-1]:
            (history / name).unlink()
    before = tree(archive)
    done = start_new(state, archive)
    assert done.returncode == 0, done.stderr
    assert tree(archive) == before                                 # only read
    assert {name: tree(history)[name] for name in names} == full   # complete again
    seqs = sequence(history)
    assert seqs == list(range(1, len(seqs) + 1))                   # nothing twice, no gap
    new = tree(history)[pl._log_files(history)[len(names)]].decode()
    assert "STARTED_NEW" in new.splitlines()[0]
    assert "previous log archived as state.archive.1" in new
    for _restart in range(2):
        assert counted(state) == ["PASS", "OUTCOME_UNKNOWN"]       # each counted once
    seqs = sequence(history)
    assert len(seqs) == len(set(seqs))


def test_the_old_log_cannot_come_back_after_a_new_start(tmp_path):
    """Its next sequence numbers would be used twice."""
    state, archive = tmp_path / "state", tmp_path / "archive"
    state.mkdir()
    results(state)
    archive.mkdir()
    (state / pl.DIRECTORY_NAME).rename(archive / pl.DIRECTORY_NAME)
    pl.start_new_log(state, archive)
    (state / pl.DIRECTORY_NAME).rename(tmp_path / "new")
    (archive / pl.DIRECTORY_NAME).rename(state / pl.DIRECTORY_NAME)
    assert ask(start(state))[1]["error"]["code"] == "production_history_ahead"


def test_an_interrupted_new_start_is_marked_and_leaves_nothing_half_done(tmp_path, monkeypatch):
    state, archive = tmp_path / "state", tmp_path / "archive"
    state.mkdir()
    full = tree(results(state))
    state.rename(archive)
    state.mkdir()
    (state / f"{pl.HISTORY_DIRECTORY_NAME}.copy").mkdir()          # died in the copy
    monkeypatch.setattr(pl.ProductionLog, "append",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("died")))
    with pytest.raises(OSError):
        pl.start_new_log(state, archive)
    monkeypatch.undo()
    history = state / pl.HISTORY_DIRECTORY_NAME
    assert full.items() <= tree(history).items()
    assert any("STARTED_NEW" in path.read_text() for path in history.glob("*.log"))
    assert counted(state) == ["PASS", "OUTCOME_UNKNOWN"]


def test_real_runs_count_as_open_until_they_are_settled(tmp_path):
    """The Manager's own records, not hand-written events."""
    directory = tmp_path / pl.DIRECTORY_NAME
    gateway = FakeGateway(image=image(), post_raises=True)
    workflow, _coordinator, _gateway = make(tmp_path, gateway=gateway)
    _planned, run = run_once(workflow)
    assert run["outcome"] == "OUTCOME_UNKNOWN"
    assert pl.open_items(directory) == [f"Run {run['run_id']}: OUTCOME_UNKNOWN, not acknowledged"]
    with pytest.raises(pl.ProductionLogError, match="PRODUCTION_LOG_OPEN_ITEMS"):
        pl.refuse_open_items(directory)
    workflow.acknowledge(ALIAS, run["run_id"], {"acknowledge": ACK_TOKEN})
    assert pl.open_items(directory) == []
    # A Run that is accepted and still executes.
    gateway.post_raises, pending = False, []
    workflow.spawn = pending.append
    planned = workflow.plan(ALIAS, plan_body())["plan"]
    workflow.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
    assert [item.split(": ")[1] for item in pl.open_items(directory)] == ["not finished"]
    pending[0]()
    held = [r for r in workflow._runs.values()
            if isinstance(r.receipt, dict) and r.receipt.get("evidence_ack_pending") is True]
    assert len(pl.open_items(directory)) == len(held)
    assert len(gateway.posts) == 2


def test_a_real_unknown_batch_and_a_pending_ack_are_open_items(tmp_path):
    from .test_programming_batch_lanes import Harness
    from .test_programming_batch_targets import one
    h = Harness(tmp_path, (1, 2), aliases=("z2", "peer"))
    h.gateways["peer"].unknown.add(1)
    original = h.workflow._ack_terminal_evidence_once
    h.workflow._ack_terminal_evidence_once = (
        lambda run, client: None if (run.alias, run.site) == ("z2", 2) else original(run, client))
    h.start([one("z2", 1, 2), one("peer", 1)])
    batch = h.finish()
    assert batch["outcome"] == "OUTCOME_UNKNOWN"
    runs = {(run.alias, run.site): run.run_id for run in h.workflow._runs.values()}
    directory = h.workflow.production_log.directory
    assert sorted(pl.open_items(directory)) == sorted([
        f"Batch {batch['batch_id']}: OUTCOME_UNKNOWN",
        f"Run {runs[('peer', 1)]}: OUTCOME_UNKNOWN, not acknowledged",
        f"Run {runs[('z2', 2)]}: evidence ACK pending"])
    h.batches.acknowledge("peer", runs[("peer", 1)], {"acknowledge": ACK_TOKEN})
    assert pl.open_items(directory) == [f"Run {runs[('z2', 2)]}: evidence ACK pending"]
