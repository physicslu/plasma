"""Windows lifetime ownership for the dedicated three-process Mock launcher.

The launcher itself enters the job *before* spawning any of its children.
The job is unnamed, its handle is not inherited, and no breakaway flag is
enabled. Windows closes this process's sole handle if SCM terminates it.
"""

from __future__ import annotations

import sys
import os
from threading import Lock


_job: int | None = None
_job_lock = Lock()


def own_launcher_process_tree() -> None:
    """Assign this dedicated Windows supervisor to a kill-on-close job.

    Never call from the Manager, Bootstrap, Gateway, or a shared test runner.
    A failed assignment is fatal to startup; launching children without
    lifetime ownership would permit two Cohorts to serve the same Mock identity.
    """
    if sys.platform != "win32":
        raise OSError("Windows Mock job ownership requires native Windows")

    global _job
    with _job_lock:
        if _job is None:
            _job = _assign_self()


def _create_job(name: str | None) -> int:
    import ctypes as c
    from ctypes import wintypes as w

    class BasicLimitInformation(c.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", c.c_int64), ("PerJobUserTimeLimit", c.c_int64),
            ("LimitFlags", w.DWORD), ("MinimumWorkingSetSize", c.c_size_t),
            ("MaximumWorkingSetSize", c.c_size_t), ("ActiveProcessLimit", w.DWORD),
            ("Affinity", c.c_size_t), ("PriorityClass", w.DWORD), ("SchedulingClass", w.DWORD),
        ]

    class IoCounters(c.Structure):
        _fields_ = [(name, c.c_uint64) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
        )]

    class ExtendedLimitInformation(c.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimitInformation), ("IoInfo", IoCounters),
            ("ProcessMemoryLimit", c.c_size_t), ("JobMemoryLimit", c.c_size_t),
            ("PeakProcessMemoryUsed", c.c_size_t), ("PeakJobMemoryUsed", c.c_size_t),
        ]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [c.c_void_p, w.LPCWSTR]
    kernel.CreateJobObjectW.restype = w.HANDLE
    kernel.SetInformationJobObject.argtypes = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD]
    kernel.SetInformationJobObject.restype = w.BOOL
    kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    kernel.AssignProcessToJobObject.restype = w.BOOL
    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.CloseHandle.restype = w.BOOL

    job = kernel.CreateJobObjectW(None, name)
    if not job:
        raise c.WinError(c.get_last_error())
    info = ExtendedLimitInformation()
    info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel.SetInformationJobObject(job, 9, c.byref(info), c.sizeof(info)):
        error = c.WinError(c.get_last_error())
        kernel.CloseHandle(job)
        raise error
    # Intentionally keep this handle open for the entire supervisor lifetime.
    # Explicitly closing it here would terminate this process as well.
    return job


def _assign_self() -> int:
    import ctypes as c
    from ctypes import wintypes as w
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    kernel.AssignProcessToJobObject.restype = w.BOOL
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    parent = os.environ.get("PLASMA_MOCK_PARENT_JOB")
    if parent is not None:
        import re
        if re.fullmatch(r"Local\\plasma-mock-[0-9a-f]{32}", parent) is None:
            raise OSError("invalid parent Mock lifetime identity")
        kernel.OpenJobObjectW.argtypes, kernel.OpenJobObjectW.restype = [w.DWORD, w.BOOL, w.LPCWSTR], w.HANDLE
        handle = kernel.OpenJobObjectW(1, False, parent)  # JOB_OBJECT_ASSIGN_PROCESS
        if not handle:
            raise c.WinError(c.get_last_error())
        try:
            if not kernel.AssignProcessToJobObject(handle, kernel.GetCurrentProcess()):
                raise c.WinError(c.get_last_error())
        finally:
            kernel.CloseHandle(handle)
    job = _create_job(None)
    if not kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess()):
        error = c.WinError(c.get_last_error())
        kernel.CloseHandle(job)
        raise error
    return job


def mock_fleet_size(path) -> tuple[int, int]:
    """Bounded installed topology; independent of per-Batch Mock settings."""
    from pathlib import Path
    import yaml

    path = Path(path)
    if not path.exists():
        return 8, 8
    settings = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(settings, dict) or set(settings) != {"ppus", "sites_per_ppu"}:
        raise ValueError("mock-fleet.yaml requires ppus and sites_per_ppu")
    counts = settings["ppus"], settings["sites_per_ppu"]
    if any(type(n) is not int or not 1 <= n <= 8 for n in counts):
        raise ValueError("installed Mock fleet counts must be integers in 1..8")
    return counts


def restrict_installed_credentials(config) -> None:
    """Before the Manager loads the canonical credential store, narrowly repair
    the observed inherited installer ACL, never an arbitrary configured path or
    foreign identity. The MSI preserves ProgramData."""
    from pathlib import Path
    import yaml
    from plasma_core import windows_state

    settings = yaml.safe_load(Path(config).read_text(encoding="utf-8"))["manager"]
    state = Path(os.environ["ProgramData"]) / "Plasma" / "state"
    registry = settings.get("registry_state_path", os.environ.get("PLASMA_MANAGER_REGISTRY_STATE_PATH_FALLBACK"))
    if (windows_state.current_sid() == "S-1-5-18" and registry is not None
            and Path(registry) == state / "manager-registry.json"):
        if windows_state.restrict_inherited_credential_acl(state / "bootstrap-credentials.json"):
            print("Windows existing Bootstrap credential DACL restricted; review prior credential exposure", flush=True)


class WindowsMockProcess:
    """The installed Mock launcher, started and stopped by its Manager.

    The Manager holds the only handle of a kill-on-close Job, so the Mock never
    outlives it, even on abrupt death. A dead Mock never stops the Manager.
    """

    def __init__(self, *, root, control_plane, manager_url: str) -> None:
        self.root, self.control_plane, self.manager_url = root, control_plane, manager_url
        self.size_file = root.parent / "config" / "mock-fleet.yaml"
        self._job: int | None = None
        self._child = None

    def size(self) -> int:
        return mock_fleet_size(self.size_file)[0]

    def state(self) -> str:
        if self._child is None:
            return "stopped"
        return "running" if self._child.poll() is None else "failed"

    def start(self) -> None:
        import ipaddress
        import subprocess
        import uuid
        from urllib.parse import urlsplit

        if sys.platform != "win32" or not ipaddress.ip_address(urlsplit(self.manager_url).hostname).is_loopback:
            raise OSError("installed native Mock requires a native loopback Manager")
        ppu_count, site_count = mock_fleet_size(self.size_file)
        self.stop()  # a launcher that died by itself still owns its Job
        name = "Local\\plasma-mock-" + uuid.uuid4().hex
        self._job = _create_job(name)
        product = self.root.parent
        try:
            self._child = subprocess.Popen([
                sys.executable, "-I", "-B", "-m", "plasma_server.mock_ppu", "serve",
                "--root", str(self.root), "--control-plane", str(self.control_plane),
                "--host", "127.0.0.1", "--fleet-size", str(ppu_count), "--sites", str(site_count),
                "--mock-runtime-profile", str(product / "state" / "mock-runtime-profile.yaml"),
                "--manager-url", self.manager_url, "--log-dir", str(product / "mock-logs"),
            ], env=dict(os.environ, PLASMA_MOCK_PARENT_JOB=name, PYTHONUNBUFFERED="1"))
        except BaseException:
            self.stop()
            raise

    def stop(self, timeout_s: float = 15.0) -> None:
        """End every process of the cohort and prove that none is left."""
        import ctypes as c
        from ctypes import wintypes as w
        import time

        if self._job is None:
            return
        kernel = c.WinDLL("kernel32", use_last_error=True)
        kernel.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
        kernel.TerminateJobObject.restype = w.BOOL
        kernel.QueryInformationJobObject.argtypes = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.c_void_p]
        kernel.QueryInformationJobObject.restype = w.BOOL
        kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [w.HANDLE], w.BOOL
        # A launcher stopped before it entered the Job has no children yet.
        if self._child is not None and self._child.poll() is None:
            self._child.kill()
        if not kernel.TerminateJobObject(self._job, 1):
            raise c.WinError(c.get_last_error())
        # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION: four 64-bit times, then
        # TotalPageFaultCount, TotalProcesses, ActiveProcesses, TotalTerminated.
        counts = (c.c_uint32 * 12)()
        deadline = time.monotonic() + timeout_s
        while True:
            if not kernel.QueryInformationJobObject(self._job, 1, counts, c.sizeof(counts), None):
                raise c.WinError(c.get_last_error())
            if counts[10] == 0:
                break
            if time.monotonic() > deadline:
                raise OSError(f"{counts[10]} Mock processes did not end")
            time.sleep(0.05)
        if self._child is not None:
            self._child.wait(timeout=timeout_s)
        kernel.CloseHandle(self._job)
        self._job = self._child = None
