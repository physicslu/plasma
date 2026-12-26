"""A lost or damaged production log blocks programming only (#1950, R2)."""
from __future__ import annotations

from http import HTTPStatus
import json
from pathlib import Path
import subprocess
import sys

import pytest

from plasma_manager import production_log as pl
from plasma_manager.bootstrap_server import BootstrapManagerRequest
from plasma_manager.config import ManagerConfig, PPURegistryEntry
from plasma_manager.server import configure_manager_request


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


def test_a_new_log_is_only_started_explicitly_and_leaves_a_permanent_entry(tmp_path):
    def command():
        return subprocess.run([sys.executable, "-m", "plasma_manager.production_log", "start-new",
                               str(tmp_path), "archived as state.archive.1"],
                              capture_output=True, text=True)
    used(tmp_path)
    refused = command()
    assert refused.returncode != 0 and "PRODUCTION_LOG_EXISTS" in refused.stderr
    kept = tmp_path / pl.HISTORY_DIRECTORY_NAME
    old = tree(kept)
    last = max(r["seq"] for name in old for _o, _n, r in pl.iter_lines(kept / name))
    (tmp_path / pl.DIRECTORY_NAME).rename(tmp_path / "archive")
    done = command()
    assert done.returncode == 0, done.stderr
    assert {name: tree(kept)[name] for name in old} == old      # the permanent record stays
    new = [r["seq"] for name in tree(kept).keys() - old.keys()
           for _o, _n, r in pl.iter_lines(kept / name)]
    assert min(new) == last + 1
    assert any("LOG.STARTED_NEW" in p.read_text() and "state.archive.1" in p.read_text()
               for p in kept.glob("*.log"))
    request = start(tmp_path)
    assert ask(request)[0] == HTTPStatus.BAD_REQUEST
    assert json.loads((tmp_path / "registry.json").read_text())["ppus"]
    stop(request)
