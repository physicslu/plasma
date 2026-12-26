"""Operator-controlled lifetime of the built-in Mock fleet.

The Mock is a demo and test tool, so the Control Station does not run it until
an operator asks. This owner starts and stops the one installed Mock launcher
(the systemd user unit on Linux, a kill-on-close Job on Windows, the launchd
agent on macOS) and removes
its registry entries when it is gone. It takes no path, command or argument
from a request, never restarts the Mock by itself and never resends a Job.
It shows a Mock PPU that is locked after an interrupted Batch; it never unlocks one.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable

from .bootstrap import PPU_CLASS_MOCK, PPU_CLASS_PHYSICAL
from .registry import RegistryEntryNotFound

STOPPED, STARTING, RUNNING, STOPPING, FAILED, UNSUPPORTED, RECOVERY_REQUIRED = (
    "stopped", "starting", "running", "stopping", "failed", "unsupported", "recovery_required")
FLEET_LIMIT = 8


class MockFleetError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code = status, code


class SystemdMockProcess:
    """The Mock unit the Linux Control Station profile installed."""

    def __init__(self, unit: str) -> None:
        self.unit = unit

    def _systemctl(self, *args: str, timeout_s: float = 10.0) -> str:
        done = subprocess.run(["systemctl", "--user", *args], capture_output=True,
                              text=True, timeout=timeout_s)
        if done.returncode != 0:
            raise OSError(f"systemctl {args[0]} failed: {done.stderr.strip()[-300:]}")
        return done.stdout

    def size(self) -> int:
        return FLEET_LIMIT

    def state(self) -> str:
        """``running``, ``stopped`` or ``failed``; raises when it is unknown."""
        shown = dict(line.split("=", 1) for line in self._systemctl(
            "show", self.unit, "-p", "LoadState,ActiveState").splitlines() if "=" in line)
        if shown.get("LoadState") != "loaded":
            raise OSError(f"{self.unit} is not installed")
        active = shown.get("ActiveState")
        if active in ("active", "activating", "deactivating", "reloading"):
            return RUNNING
        if active in ("inactive", "failed"):
            return STOPPED if active == "inactive" else FAILED
        raise OSError(f"{self.unit} state is unknown: {active}")

    def start(self) -> None:
        self._systemctl("start", self.unit)

    def stop(self) -> None:
        # The unit allows itself 20 s before systemd kills the whole cgroup.
        self._systemctl("stop", self.unit, timeout_s=40.0)
        if self.state() == FAILED:
            self._systemctl("reset-failed", self.unit)


class LaunchdMockProcess:
    """The Mock agent the macOS package installed: loaded, never run at login.

    launchd ends the agent's whole process group with its launcher, so no
    role process outlives it, even on abrupt death.
    """

    def __init__(self, label: str) -> None:
        self.target = f"gui/{os.getuid()}/{label}"
        self._cleaned_up = False  # an operator's Stop acknowledged the last exit

    def _launchctl(self, *args: str) -> str:
        done = subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True, timeout=10.0)
        if done.returncode != 0:
            raise OSError(f"launchctl {args[0]} failed: {(done.stderr or done.stdout).strip()[-300:]}")
        return done.stdout

    def _shown(self) -> dict[str, str]:
        # Only the agent's own fields: nested sections are indented deeper.
        return dict(line[1:].split(" = ", 1) for line in self._launchctl("print", self.target).splitlines()
                    if line.startswith("\t") and not line.startswith("\t\t") and " = " in line)

    def size(self) -> int:
        return 1

    def state(self) -> str:
        """``running``, ``stopped`` or ``failed``; raises when it is unknown."""
        shown = self._shown()
        state = shown.get("state")
        if state in ("running", "spawn scheduled"):
            return RUNNING
        if state != "not running":
            raise OSError(f"{self.target} state is unknown: {state}")
        clean = ("last terminating signal" not in shown
                 and shown.get("last exit code") in (None, "0", "(never exited)"))
        return STOPPED if clean or self._cleaned_up else FAILED

    def start(self) -> None:
        self._launchctl("kickstart", self.target)
        self._cleaned_up = False

    def stop(self) -> None:
        # The launcher allows its roles 10 s before it kills them.
        if self.state() == RUNNING and not self._ended("SIGTERM", 20.0) and not self._ended("SIGKILL", 5.0):
            raise OSError("the Mock processes did not end")
        self._cleaned_up = True

    def _ended(self, signal_name: str, timeout_s: float) -> bool:
        pid = self._shown().get("pid")
        try:
            self._launchctl("kill", signal_name, self.target)
        except OSError:
            if self.state() == RUNNING:  # else it ended by itself meanwhile
                raise
        deadline = time.monotonic() + timeout_s
        while self.state() == RUNNING or (pid is not None and _group_exists(int(pid))):
            if time.monotonic() > deadline:
                return False
            time.sleep(0.1)
        return True


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # macOS: only ended, not yet reaped processes are left
        return True
    return True


def installed_mock_process(manager_url: str) -> Any | None:
    """The launcher this installation ships, or None (development)."""
    unit = os.environ.get("PLASMA_MOCK_UNIT")
    if sys.platform.startswith("linux") and unit:
        return SystemdMockProcess(unit)
    agent = os.environ.get("PLASMA_MOCK_LAUNCH_AGENT")
    if sys.platform == "darwin" and agent:
        return LaunchdMockProcess(agent)
    root, plane = (os.environ.get(name) for name in (
        "PLASMA_WINDOWS_MOCK_ROOT", "PLASMA_WINDOWS_MOCK_CONTROL_PLANE"))
    if sys.platform == "win32" and root and plane:
        from plasma_server.mock_ppu._windows_job import WindowsMockProcess
        return WindowsMockProcess(root=Path(root), control_plane=Path(plane), manager_url=manager_url)
    return None


def built_in_identities() -> dict[str, str]:
    """Alias to endpoint of every PPU the built-in launcher can register."""
    from plasma_server.mock_ppu import (
        DEFAULT_ALIAS, DEFAULT_GATEWAY_PORT, DEFAULT_HOST, DEFAULT_SERVER_PORT, DEFAULT_SITES,
        MockPPUSpec, fleet_specs)
    here = Path("/")
    first = MockPPUSpec(
        root=here / "mock-ppu", control_plane=here, alias=DEFAULT_ALIAS, sites=DEFAULT_SITES,
        host="127.0.0.1" if os.name == "nt" else DEFAULT_HOST,
        gateway_port=DEFAULT_GATEWAY_PORT, server_port=DEFAULT_SERVER_PORT)
    return {spec.alias: spec.gateway_url for spec in fleet_specs(first, 1 if sys.platform == "darwin" else FLEET_LIMIT)}


class MockFleet:
    def __init__(self, process: Any | None, *, registry: Any, gate: Any,
                 coordinator: Callable[[], Any], batches: Callable[[], Any],
                 fleet_item: Callable[[str], dict[str, Any] | None],
                 identities: Callable[[], dict[str, str]] = built_in_identities) -> None:
        self.process, self.registry, self.gate = process, registry, gate
        self._coordinator, self._batches, self._fleet_item = coordinator, batches, fleet_item
        self._identities = identities
        self._lock = threading.Lock()
        self._stopping = False
        self._error: str | None = None

    # -- observation ---------------------------------------------------------
    def _records(self) -> list[Any]:
        """Registry entries of the built-in Mock only: its own alias AND its
        own endpoint, and never a device that proved to be Physical."""
        own, credentials = self._identities(), self._coordinator().credentials
        return [record for record in self.registry.records()
                if record.alias in own and record.endpoint == own[record.alias]
                and credentials.ppu_class(record.alias) != PPU_CLASS_PHYSICAL]

    def _ready(self, locked: frozenset[str] = frozenset()) -> int:
        credentials = self._coordinator().credentials
        ready = 0
        for record in self._records():
            item = self._fleet_item(record.alias) or {}
            ready += (record.alias not in locked and record.lifecycle == "commissioned"
                      and credentials.ppu_class(record.alias) == PPU_CLASS_MOCK
                      and (item.get("observation") or {}).get("state") == "current"
                      and item.get("gateway_live") is True and not item.get("errors"))
        return ready

    def _locked(self) -> list[dict[str, Any]]:
        """Mock PPUs that admit no work until an operator recovers them, as the
        PPU itself reported. Without a ``recovery_id`` there is nothing to unlock."""
        locked = []
        for record in self._records():
            ppu = (self._fleet_item(record.alias) or {}).get("ppu") or {}
            reservation = ppu.get("resource_reservation") or {}
            held = reservation.get("state") == "RECOVERY_REQUIRED"
            if held or ppu.get("operation_state") == "RECOVERY":
                locked.append({"ppu_alias": record.alias, "operation_state": ppu.get("operation_state"),
                               "reason": reservation.get("reason") if held else None,
                               "recovery_id": reservation.get("recovery_id") if held else None,
                               "batch_id": reservation.get("owner_id") if held else None})
        return locked

    def _unknown_runs(self) -> list[dict[str, Any]] | None:
        """Unconfirmed results of the built-in Mock, also while it is stopped;
        None when they cannot be read."""
        elsewhere = {r.alias for r in self.registry.records()} - {r.alias for r in self._records()}
        credentials = self._coordinator().credentials
        own = [alias for alias in self._identities()
               if alias not in elsewhere and credentials.ppu_class(alias) != PPU_CLASS_PHYSICAL]
        try:
            return self._batches().workflow.unresolved_unknown_runs(own)
        except Exception:  # noqa: BLE001 - the Mock state is still reported
            return None

    def status(self) -> dict[str, Any]:
        status = self._process_status()
        locked = self._locked() if status["state"] in (STARTING, RUNNING) else []
        if locked:
            status["state"] = RECOVERY_REQUIRED
            status["ready_ppus"] = self._ready(frozenset(ppu["ppu_alias"] for ppu in locked))
        unknown = [] if status["state"] == UNSUPPORTED else self._unknown_runs()
        return {**status, "recovery": {"ppus": locked, "unknown_runs": unknown}}

    def _process_status(self) -> dict[str, Any]:
        if self.process is None:
            return {"state": UNSUPPORTED, "ready_ppus": 0, "expected_ppus": 0, "error": None}
        try:
            expected, state = self.process.size(), self.process.state()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return {"state": FAILED, "ready_ppus": 0, "expected_ppus": 0, "error": str(exc)}
        ready = self._ready() if state == RUNNING else 0
        if self._stopping:
            state = STOPPING
        elif state == RUNNING and ready < expected:
            state = STARTING
        error = self._error or ("the Mock launcher exited; see its log" if state == FAILED else None)
        return {"state": state, "ready_ppus": ready, "expected_ppus": expected, "error": error}

    # -- control -------------------------------------------------------------
    def _process_state(self) -> str:
        if self.process is None:
            raise MockFleetError(HTTPStatus.CONFLICT, "mock_fleet_unsupported",
                                 "this Control Station has no built-in Mock fleet")
        try:
            return self.process.state()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise MockFleetError(HTTPStatus.CONFLICT, "mock_fleet_state_unknown", str(exc)) from exc

    def start(self) -> dict[str, Any]:
        with self._lock:
            state = self._process_state()
            if self._stopping:
                raise MockFleetError(HTTPStatus.CONFLICT, "mock_fleet_stopping",
                                     "the Mock fleet is still stopping")
            if state != RUNNING:
                self._error = None
                try:
                    self.process.start()
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    self._error = str(exc)
                    raise MockFleetError(HTTPStatus.SERVICE_UNAVAILABLE,
                                         "mock_fleet_start_failed", str(exc)) from exc
        return self.status()

    def _require_idle(self, alias: str) -> None:
        """The PPU's own authenticated Operation State; no answer is a refusal."""
        try:
            platform = self._coordinator().status(alias)
            authenticated = platform["pairing"]["device_authenticated"] is True
            operation = platform["bootstrap"]["operation"]["operation_state"]
        except Exception as exc:  # noqa: BLE001 - unreadable is unknown, never idle
            raise MockFleetError(HTTPStatus.CONFLICT, "mock_fleet_state_unknown",
                                 f"{alias} state could not be read") from exc
        if not authenticated or operation != "IDLE":
            raise MockFleetError(HTTPStatus.CONFLICT, "mock_fleet_busy",
                                 f"{alias} is not idle ({operation})")

    def stop(self) -> dict[str, Any]:
        with self._lock:
            state = self._process_state()
            if self._stopping:
                return self.status()
            records = self._records()
            held = self._close_admission(records)
            try:
                if state == RUNNING:
                    for record in records:
                        if record.lifecycle == "commissioned":
                            self._require_idle(record.alias)
            except BaseException:
                try:
                    self._set_lifecycle(records, "commissioned")
                finally:
                    self._release(held)
                raise
            self._stopping, self._error = True, None
            threading.Thread(target=self._finish_stop, args=(records, held),
                             name="mock-fleet-stop", daemon=True).start()
        return self.status()

    def _close_admission(self, records: list[Any]) -> list[str]:
        """Refuse new Batches, in the same lock that admits them.

        Running work is checked before any PPU is held: holding first would
        make an admitted Batch end BLOCKED, and the check would then pass.
        """
        held: list[str] = []
        batches = self._batches()
        with batches._lock:
            aliases = {record.alias for record in records}
            if any(batch["outcome"] is None and aliases & {t["ppu_alias"] for t in batch["targets"]}
                   for batch in batches._batches.values()):
                raise MockFleetError(HTTPStatus.CONFLICT, "mock_fleet_busy",
                                     "a Batch is still running on the Mock fleet")
            if any(batches.workflow.has_open_work(record.endpoint) for record in records):
                raise MockFleetError(HTTPStatus.CONFLICT, "mock_fleet_open_work",
                                     "a Mock result is not confirmed yet")
            # Exclusive: no deployment, registry change or relayed write on
            # these PPUs from here until their entries are gone.
            try:
                for alias in self._identities():
                    if not self.gate.try_begin_platform_launch(alias):
                        raise MockFleetError(HTTPStatus.CONFLICT, "mock_fleet_busy",
                                             f"{alias} has a write in progress")
                    held.append(alias)
                self._set_lifecycle(records, "disabled")
            except BaseException:
                self._release(held)
                raise
        return held

    def _set_lifecycle(self, records: list[Any], lifecycle: str) -> None:
        changed: list[Any] = []
        try:
            for record in records:
                if record.lifecycle == "commissioned":
                    self.registry.set_lifecycle(record.alias, lifecycle)
                    changed.append(record)
        except Exception:
            for record in changed:
                self.registry.set_lifecycle(record.alias, "commissioned")
            raise

    def _finish_stop(self, records: list[Any], held: list[str]) -> None:
        try:
            self.process.stop()
            if self.process.state() == RUNNING:
                raise OSError("the Mock launcher is still running")
        except Exception as exc:  # noqa: BLE001 - reported, and the fleet stays usable
            self._error = f"stop failed: {exc}"
            try:
                self._set_lifecycle(records, "commissioned")
            except Exception as again:  # noqa: BLE001
                self._error += f"; entries stay disabled: {again}"
        else:
            self._remove_records()
        finally:
            self._release(held)
            self._stopping = False

    def _release(self, held: list[str]) -> None:
        for alias in held:
            self.gate.end_platform_launch(alias)

    def _remove_records(self) -> None:
        try:
            for record in self._records():
                try:
                    self.registry.remove(record.alias)
                except RegistryEntryNotFound:
                    pass
        except Exception as exc:  # noqa: BLE001
            self._error = f"Mock registry entries could not be removed: {exc}"

    def forget_stopped(self) -> None:
        """At Manager start: a Mock that is not running leaves no entries.

        Its credentials and Batch history stay, so a later start is the same
        fleet and an unconfirmed result is still confirmed then.
        """
        try:
            if self.process is not None and self.process.state() != RUNNING:
                self._remove_records()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            self._error = str(exc)
