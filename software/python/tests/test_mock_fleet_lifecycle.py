"""The built-in Mock fleet runs only while an operator wants it (#1921)."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from plasma_manager import mock_fleet as module
from plasma_manager.mock_fleet import MockFleet, MockFleetError, LaunchdMockProcess, SystemdMockProcess
from plasma_manager.registry import PPURegistryStore
from plasma_manager.server import PPUOperationGate

OWN = {f"mock-ppu-{n:02d}": f"http://127.0.80.{n}:18080" for n in range(1, 9)}


class Process:
    def __init__(self, state="stopped"):
        self.current, self.starts, self.stops, self.fail_stop = state, 0, 0, False
        self.release = threading.Event()
        self.release.set()

    def size(self):
        return 8

    def state(self):
        if isinstance(self.current, Exception):
            raise self.current
        return self.current

    def start(self):
        self.starts += 1
        self.current = "running"

    def stop(self):
        self.stops += 1
        self.release.wait(5)
        if self.fail_stop:
            raise OSError("access denied")
        self.current = "stopped"


class Fixture:
    def __init__(self, tmp_path, state="running", registered=True):
        self.registry = PPURegistryStore((), tmp_path / "registry.json")
        self.process, self.gate = Process(state), PPUOperationGate()
        self.classes = dict.fromkeys(OWN, "mock")
        self.operation = dict.fromkeys(OWN, "IDLE")
        self.open_work: set[str] = set()
        self.batches = SimpleNamespace(
            _lock=threading.RLock(), _batches={},
            workflow=SimpleNamespace(has_open_work=lambda endpoint: endpoint in self.open_work,
                                     unresolved_unknown_runs=self.unresolved))
        self.unknown: list[dict] = []
        self.reports: dict[str, dict] = {}
        if registered:
            for alias, endpoint in OWN.items():
                self.add(alias, endpoint)
        self.fleet = MockFleet(
            self.process, registry=self.registry, gate=self.gate, coordinator=lambda: self,
            batches=lambda: self.batches, identities=lambda: OWN,
            fleet_item=lambda alias: {"observation": {"state": "current"}, "gateway_live": True,
                                      "ppu": self.reports.get(alias)})
        self.credentials = SimpleNamespace(ppu_class=lambda alias: self.classes.get(alias, "unknown"))

    def add(self, alias, endpoint):
        self.registry.add(alias=alias, endpoint=endpoint)
        self.registry.set_lifecycle(alias, "commissioned")

    def status(self, alias):
        if self.operation[alias] is None:
            raise OSError("no answer")
        return {"pairing": {"device_authenticated": True},
                "bootstrap": {"operation": {"operation_state": self.operation[alias]}}}

    def unresolved(self, aliases):
        aliases = set(aliases)
        return [run for run in self.unknown if run["ppu_alias"] in aliases]

    def lock(self, alias, operation="BOOTING"):
        """As a PPU reports itself after its Runtime was killed inside a Batch."""
        self.reports[alias] = {"operation_state": operation, "resource_reservation": {
            "state": "RECOVERY_REQUIRED", "reason": "RUNTIME_RESTARTED",
            "recovery_id": alias[-2:] * 16, "owner_id": "b" * 32}}

    def lifecycles(self):
        return {r.alias: r.lifecycle for r in self.registry.records()}

    def settle(self):
        deadline = time.monotonic() + 5
        while self.fleet._stopping:
            assert time.monotonic() < deadline
            time.sleep(0.01)


def test_the_fleet_is_stopped_until_started_and_a_second_start_adds_nothing(tmp_path):
    f = Fixture(tmp_path, "stopped", registered=False)
    assert f.fleet.status()["state"] == "stopped"
    assert f.fleet.start()["state"] == "starting"      # running, nothing registered yet
    f.fleet.start()
    assert f.process.starts == 1
    for alias, endpoint in OWN.items():
        f.add(alias, endpoint)
    assert f.fleet.status() == {"state": "running", "ready_ppus": 8, "expected_ppus": 8, "error": None,
                                "recovery": {"ppus": [], "unknown_runs": []}}


@pytest.mark.parametrize("operation", ["BOOTING", "RECOVERY"])
@pytest.mark.parametrize("count", [1, 8])
def test_a_locked_mock_is_shown_as_recovery_required_not_as_starting(tmp_path, count, operation):
    """#1954: it said "starting" without an end and without a reason."""
    f = Fixture(tmp_path)
    for alias in list(OWN)[:count]:
        f.lock(alias, operation)
    status = f.fleet.status()
    assert (status["state"], status["ready_ppus"]) == ("recovery_required", 8 - count)
    assert [ppu["ppu_alias"] for ppu in status["recovery"]["ppus"]] == list(OWN)[:count]
    assert status["recovery"]["ppus"][0] == {
        "ppu_alias": "mock-ppu-01", "operation_state": operation, "reason": "RUNTIME_RESTARTED",
        "recovery_id": "01" * 16, "batch_id": "b" * 32}


def test_recovery_without_a_locked_reservation_offers_nothing_to_unlock(tmp_path):
    f = Fixture(tmp_path)
    f.reports["mock-ppu-02"] = {"operation_state": "RECOVERY", "resource_reservation": {"state": "NONE"}}
    status = f.fleet.status()
    assert status["state"] == "recovery_required"
    assert status["recovery"]["ppus"][0]["recovery_id"] is None


def test_a_mock_that_really_starts_or_is_stopped_is_not_recovery_required(tmp_path):
    f = Fixture(tmp_path)
    f.registry.set_lifecycle("mock-ppu-01", "disabled")
    f.reports["mock-ppu-01"] = {"operation_state": "BOOTING", "resource_reservation": {"state": "NONE"}}
    assert f.fleet.status()["state"] == "starting"
    f.lock("mock-ppu-01")
    f.process.current = "stopped"
    assert f.fleet.status()["state"] == "stopped" and f.fleet.status()["recovery"]["ppus"] == []


def test_unknown_results_are_listed_for_the_built_in_mock_only(tmp_path):
    f = Fixture(tmp_path)
    f.unknown = [{"run_id": n * 32, "ppu_alias": alias} for n, alias in
                 (("1", "mock-ppu-01"), ("2", "mock-ppu-02"), ("3", "mock-ppu-03"), ("4", "z2"))]
    f.classes["mock-ppu-02"] = "physical"
    f.registry.compare_and_swap_endpoint(
        "mock-ppu-03", expected_endpoint=OWN["mock-ppu-03"], new_endpoint="http://192.168.1.9:18080")
    f.lock("mock-ppu-02")
    status = f.fleet.status()
    assert [run["ppu_alias"] for run in status["recovery"]["unknown_runs"]] == ["mock-ppu-01"]
    assert status["recovery"]["ppus"] == []            # a Physical PPU is never offered here
    f.batches.workflow.unresolved_unknown_runs = lambda aliases: 1 / 0
    assert f.fleet.status()["recovery"]["unknown_runs"] is None     # unreadable is not "none"


def test_nothing_in_the_mock_owner_ever_unlocks_a_ppu(tmp_path):
    """Start, stop, polling and Manager start only observe a locked Mock."""
    f = Fixture(tmp_path)
    f.lock("mock-ppu-01")
    asked = []
    f.recovery_action = lambda *args: asked.append(args)
    f.fleet.start()
    f.operation["mock-ppu-02"] = "BOOTING"
    with pytest.raises(MockFleetError):
        f.fleet.stop()
    for _ in range(3):
        f.fleet.status()
    f.fleet.forget_stopped()
    assert asked == [] and f.fleet.status()["state"] == "recovery_required"


def test_stop_ends_the_processes_then_removes_only_the_built_in_entries(tmp_path):
    f = Fixture(tmp_path)
    f.add("z2", "http://192.168.1.10:18080")
    f.add("other-mock", "http://10.0.0.5:18080")
    f.classes.update({"z2": "physical", "other-mock": "mock"})
    f.fleet.stop()
    f.settle()
    assert f.process.current == "stopped"
    assert set(f.lifecycles()) == {"z2", "other-mock"}
    assert f.fleet.status()["state"] == "stopped" and f.fleet.status()["error"] is None
    assert f.gate.try_begin_managed_write("mock-ppu-01")


@pytest.mark.parametrize("change", [
    lambda f: f.classes.update({"mock-ppu-01": "physical"}),
    lambda f: f.registry.compare_and_swap_endpoint(
        "mock-ppu-01", expected_endpoint=OWN["mock-ppu-01"], new_endpoint="http://192.168.1.9:18080")])
def test_a_mock_alias_that_is_another_device_is_never_removed(tmp_path, change):
    f = Fixture(tmp_path)
    change(f)
    f.fleet.stop()
    f.settle()
    assert f.lifecycles() == {"mock-ppu-01": "commissioned"}


def _active_batch(f):
    f.batches._batches["b"] = {"outcome": None, "targets": [{"ppu_alias": "mock-ppu-08"}]}


@pytest.mark.parametrize(("arrange", "code"), [
    (_active_batch, "mock_fleet_busy"),
    (lambda f: f.open_work.add(OWN["mock-ppu-08"]), "mock_fleet_open_work"),
    (lambda f: f.operation.update({"mock-ppu-08": "PROGRAMMING"}), "mock_fleet_busy"),
    (lambda f: f.operation.update({"mock-ppu-08": "DEPLOYMENT"}), "mock_fleet_busy"),
    (lambda f: f.operation.update({"mock-ppu-08": None}), "mock_fleet_state_unknown"),
    (lambda f: f.gate.try_begin_managed_write("mock-ppu-08"), "mock_fleet_busy"),
    (lambda f: setattr(f.process, "current", OSError("no bus")), "mock_fleet_state_unknown"),
])
def test_stop_is_refused_and_changes_nothing_while_work_is_open_or_unknown(tmp_path, arrange, code):
    f = Fixture(tmp_path)
    arrange(f)
    with pytest.raises(MockFleetError) as refused:
        f.fleet.stop()
    assert refused.value.code == code and refused.value.status == 409
    assert f.process.stops == 0
    assert f.lifecycles() == dict.fromkeys(OWN, "commissioned")
    assert f.gate.try_begin_platform_launch("mock-ppu-01")      # nothing stays held


def test_a_stop_never_ends_the_batch_it_is_refused_for(tmp_path):
    """A lane that finds its PPU held ends BLOCKED, so a stop that held the
    PPUs before it looked for a Batch would end that Batch and then succeed."""
    f = Fixture(tmp_path)
    _active_batch(f)
    hold = f.gate.try_begin_platform_launch

    def blocks_the_lane(alias):
        f.batches._batches["b"]["outcome"] = "BLOCKED"
        return hold(alias)
    f.gate.try_begin_platform_launch = blocks_the_lane
    with pytest.raises(MockFleetError) as refused:
        f.fleet.stop()
    assert refused.value.code == "mock_fleet_busy"
    assert f.batches._batches["b"]["outcome"] is None and f.process.stops == 0


def test_no_batch_or_registry_write_is_admitted_while_stopping(tmp_path):
    f = Fixture(tmp_path)
    f.process.release.clear()
    assert f.fleet.stop()["state"] == "stopping"
    assert f.lifecycles() == dict.fromkeys(OWN, "disabled")
    assert not f.gate.try_begin_managed_write("mock-ppu-01")
    with pytest.raises(MockFleetError, match="still stopping"):
        f.fleet.start()
    f.fleet.stop()
    f.process.release.set()
    f.settle()
    assert (f.process.starts, f.process.stops, f.lifecycles()) == (0, 1, {})


def test_a_failed_stop_is_reported_and_the_fleet_stays_usable(tmp_path):
    f = Fixture(tmp_path)
    f.process.fail_stop = True
    f.fleet.stop()
    f.settle()
    assert "access denied" in f.fleet.status()["error"]
    assert f.lifecycles() == dict.fromkeys(OWN, "commissioned")


def test_a_dead_mock_is_failed_not_restarted_and_can_be_cleaned_up(tmp_path):
    f = Fixture(tmp_path, "failed")
    assert f.fleet.status()["state"] == "failed" and f.fleet.status()["error"]
    assert f.process.starts == 0
    f.fleet.stop()
    f.settle()
    assert f.lifecycles() == {}


@pytest.mark.parametrize(("state", "left"), [("stopped", 0), ("failed", 0), ("running", 8)])
def test_manager_start_forgets_only_a_mock_that_is_not_running(tmp_path, state, left):
    f = Fixture(tmp_path, state)
    f.fleet.forget_stopped()
    assert len(f.lifecycles()) == left


def test_an_installation_without_a_mock_is_unsupported_and_untouched(tmp_path, monkeypatch):
    monkeypatch.delenv("PLASMA_MOCK_UNIT", raising=False)
    monkeypatch.delenv("PLASMA_MOCK_LAUNCH_AGENT", raising=False)
    assert module.installed_mock_process("http://127.0.0.1:18180") is None
    f = Fixture(tmp_path)
    f.fleet.process = None
    f.fleet.forget_stopped()
    assert f.fleet.status()["state"] == "unsupported" and len(f.lifecycles()) == 8
    for action in (f.fleet.start, f.fleet.stop):
        with pytest.raises(MockFleetError) as refused:
            action()
        assert refused.value.code == "mock_fleet_unsupported"


def test_built_in_identities_are_the_launcher_s_own(tmp_path):
    own = module.built_in_identities()
    assert list(own) == list(OWN) and len(set(own.values())) == 8
    assert all(url.startswith("http://127.0.") for url in own.values())


@pytest.mark.parametrize(("shown", "expected"), [
    ("LoadState=loaded\nActiveState=active\n", "running"),
    ("LoadState=loaded\nActiveState=deactivating\n", "running"),
    ("LoadState=loaded\nActiveState=inactive\n", "stopped"),
    ("LoadState=loaded\nActiveState=failed\n", "failed"),
    ("LoadState=not-found\nActiveState=inactive\n", None),
    ("", None),
])
def test_systemd_state_is_never_guessed(monkeypatch, shown, expected):
    calls = []

    def run(command, **_kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout=shown, stderr="")

    monkeypatch.setattr(module.subprocess, "run", run)
    process = SystemdMockProcess("plasma-mock-ppu.service")
    if expected is None:
        with pytest.raises(OSError):
            process.state()
    else:
        assert process.state() == expected
    assert calls[0][:4] == ["systemctl", "--user", "show", "plasma-mock-ppu.service"]


class Launchd:
    """``/bin/launchctl`` for one agent, as printed by macOS 26."""

    def __init__(self, monkeypatch, state="not running", tail="\tlast exit code = (never exited)\n", ignores=()):
        self.shown, self.tail, self.ignores, self.calls = state, tail, ignores, []
        monkeypatch.setattr(module.subprocess, "run", self.run)
        monkeypatch.setattr(module.os, "killpg", self.killpg)

    def run(self, command, **_kwargs):
        assert command[0] == "/bin/launchctl" and command[-1].endswith("/com.plasma.mock")
        self.calls.append(command[1:-1])
        if self.shown is None:
            return SimpleNamespace(returncode=113, stdout="", stderr="Could not find service")
        if command[1] == "kickstart":
            self.shown = "running"
        if command[1] == "kill" and command[2] not in self.ignores:
            self.shown = "not running"
            self.tail = "\tlast terminating signal = Killed: 9\n" if command[2] == "SIGKILL" else "\tlast exit code = 0\n"
        pid = "\tpid = 4321\n" if self.shown == "running" else ""
        return SimpleNamespace(returncode=0, stderr="", stdout=(
            f"gui/501/com.plasma.mock = {{\n\tstate = {self.shown}\n{pid}{self.tail}"
            "\tspawn type = background\n\tresource coalition = {\n\t\tstate = active\n\t}\n}\n"))

    def killpg(self, pgid, signum):
        assert (pgid, signum) == (4321, 0)
        if self.shown != "running":
            raise ProcessLookupError


@pytest.mark.parametrize(("state", "tail", "expected"), [
    ("running", "", "running"),
    ("spawn scheduled", "", "running"),
    ("not running", "\tlast exit code = (never exited)\n", "stopped"),
    ("not running", "\tlast exit code = 0\n", "stopped"),
    ("not running", "\tlast exit code = 1\n", "failed"),
    ("not running", "\tlast terminating signal = Killed: 9\n", "failed"),
    ("something new", "", None),
    (None, "", None),
])
def test_launchd_state_is_never_guessed(monkeypatch, state, tail, expected):
    Launchd(monkeypatch, state, tail)
    process = LaunchdMockProcess("com.plasma.mock")
    if expected is None:
        with pytest.raises(OSError):
            process.state()
    else:
        assert process.state() == expected


def test_launchd_stop_ends_the_whole_group_and_acknowledges_a_failure(monkeypatch):
    agent = Launchd(monkeypatch)
    process = LaunchdMockProcess("com.plasma.mock")
    process.start()
    process.stop()
    assert process.state() == "stopped"
    assert [c for c in agent.calls if c[0] != "print"] == [["kickstart"], ["kill", "SIGTERM"]]
    process.start()
    agent.shown, agent.tail = "not running", "\tlast exit code = 1\n"   # died by itself
    assert process.state() == "failed"
    process.stop()
    assert process.state() == "stopped"


def test_launchd_stop_kills_a_mock_that_ignores_it_and_reports_one_it_cannot_end(monkeypatch):
    clock = iter(range(0, 10_000, 10))
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda _s: None))
    agent = Launchd(monkeypatch, "running", ignores=("SIGTERM",))
    process = LaunchdMockProcess("com.plasma.mock")
    process.stop()
    assert process.state() == "stopped"
    agent.shown, agent.ignores = "running", ("SIGTERM", "SIGKILL")
    with pytest.raises(OSError, match="did not end"):
        process.stop()
    assert process.state() == "running"


def test_the_macos_manager_owns_the_installed_agent_with_one_ppu(monkeypatch):
    monkeypatch.setattr(module.sys, "platform", "darwin")
    monkeypatch.delenv("PLASMA_MOCK_LAUNCH_AGENT", raising=False)
    assert module.installed_mock_process("http://127.0.0.1:18180") is None
    monkeypatch.setenv("PLASMA_MOCK_LAUNCH_AGENT", "com.plasma.mock")
    process = module.installed_mock_process("http://127.0.0.1:18180")
    assert isinstance(process, LaunchdMockProcess) and process.size() == 1
    assert list(module.built_in_identities()) == ["mock-ppu-01"]


def test_http_surface_accepts_no_arguments_and_reports_refusals(tmp_path):
    from plasma_manager.bootstrap_server import BootstrapManagerRequest

    f = Fixture(tmp_path)
    _active_batch(f)

    class Request(BootstrapManagerRequest):
        mock_fleet = f.fleet

    def call(method, path, body=b"{}"):
        request, sent = object.__new__(Request), []
        request.command, request.path = method, path
        request._read_raw_body = lambda: body
        request._raw_response = lambda status, headers, payload: sent.append((int(status), payload))
        assert request._mock_fleet_request(path) is True
        return sent[0]

    assert call("GET", "/api/mock-fleet")[0] == 200
    assert call("POST", "/api/mock-fleet/start")[0] == 202
    status, payload = call("POST", "/api/mock-fleet/stop")
    assert status == 409 and b"mock_fleet_busy" in payload
    assert call("POST", "/api/mock-fleet/start", b'{"path":"/bin/sh"}')[0] == 400
    request = object.__new__(Request)
    request.command = "GET"
    assert request._mock_fleet_request("/api/mock-fleet/stop") is False


def test_the_served_manager_checks_the_batches_its_requests_run(tmp_path, monkeypatch):
    """Lazily created Manager state lives on the class that serves requests.
    A fleet owner bound to another class would see no Batch, and would open
    the production log a second time and take it from the running Manager."""
    import uvicorn
    from starlette.testclient import TestClient
    from plasma_manager import asgi, bootstrap_server
    from plasma_manager.config import load_manager_config

    process = Process("running")
    monkeypatch.setattr(bootstrap_server, "installed_mock_process", lambda _url: process)
    config = tmp_path / "manager.yaml"
    config.write_text(f'manager:\n  host: 127.0.0.1\n  port: 18280\n'
                      f'  registry_state_path: "{(tmp_path / "registry.json").as_posix()}"\nppus: []\n')
    answers = []

    def run(server):
        app = server.config.app
        with TestClient(app) as client:
            issue = lambda: client.post("/api/programming/starts", json={"kind": "batch"}).status_code
            answers.append(issue())
            client.get("/api/programming/batches/" + "0" * 32)
            state = app.state.request_type
            alias, endpoint = next(iter(module.built_in_identities().items()))
            state.registry_store.add(alias=alias, endpoint=endpoint)
            state.registry_store.set_lifecycle(alias, "commissioned")
            running = {"batch_id": "b", "outcome": None, "targets": [{"ppu_alias": alias}]}
            state.programming_batches._batches["b"] = running
            refused = client.post("/api/mock-fleet/stop", json={})
            del state.programming_batches._batches["b"]
            answers.extend([refused.status_code, refused.json()["error"]["message"], issue()])
        server.started = True

    monkeypatch.setattr(uvicorn.Server, "run", run)
    asgi.serve(load_manager_config(config))
    assert answers == [200, 409, "a Batch is still running on the Mock fleet", 200]
    assert process.stops == 0


def test_a_started_manager_has_one_coordinator_and_one_event_log(tmp_path, monkeypatch):
    """The start-up cleanup, the prepared workflow, the requests and the final
    flush use one set of Manager state, in whatever order they come first."""
    from dataclasses import replace
    import uvicorn
    from starlette.testclient import TestClient
    from plasma_manager import asgi, bootstrap_server, production_log
    from plasma_manager.config import load_manager_config

    monkeypatch.setattr(bootstrap_server, "installed_mock_process", lambda _url: Process("stopped"))
    created, flushed = [], []
    for module_, name in ((bootstrap_server, "VerifiedManagerBootstrapCoordinator"),
                          (production_log, "ProductionLog")):
        real = getattr(module_, name)
        monkeypatch.setattr(module_, name, lambda *a, _real=real, _name=name, **k:
                            (created.append(_name), _real(*a, **k))[1])
    flush = bootstrap_server.BundleProgrammingWorkflow.flush_log
    monkeypatch.setattr(bootstrap_server.BundleProgrammingWorkflow, "flush_log",
                        lambda self: (flushed.append(ended.is_set()), flush(self))[1])
    ended = threading.Event()
    config = tmp_path / "manager.yaml"
    config.write_text(f'manager:\n  host: 127.0.0.1\n  port: 18280\n'
                      f'  registry_state_path: "{(tmp_path / "registry.json").as_posix()}"\nppus: []\n')

    real_run = uvicorn.Server.run

    def run(server):
        def requests():
            deadline = time.monotonic() + 10
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.01)
            with TestClient(server.config.app) as client:
                client.post("/api/programming/starts", json={"kind": "batch"})
            for thread in threading.enumerate():
                if thread.name == "plasma-programming-start":
                    thread.join(10)
            ended.set()
            server.should_exit = True
        threading.Thread(target=requests, daemon=True).start()
        real_run(server)

    monkeypatch.setattr(uvicorn.Server, "run", run)
    asgi.serve(replace(load_manager_config(config), port=0))
    assert sorted(created) == ["ProductionLog", "VerifiedManagerBootstrapCoordinator"]
    assert True in flushed   # after the last request: CR09
