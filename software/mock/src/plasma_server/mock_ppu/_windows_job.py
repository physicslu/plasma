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


def run_with_manager(main, *, root, control_plane, config) -> None:
    """The installed Manager owns its Mock launcher even on abrupt death."""
    import ctypes as c
    from ctypes import wintypes as w
    import ipaddress
    import subprocess
    import threading
    import uuid
    from pathlib import Path
    import yaml

    settings = yaml.safe_load(Path(config).read_text(encoding="utf-8"))["manager"]
    host, port = settings["host"], settings["port"]
    if sys.platform != "win32" or not ipaddress.ip_address(host).is_loopback:
        raise OSError("installed native Mock requires a native loopback Manager")
    ppu_count, site_count = mock_fleet_size(Path(config).parent / "mock-fleet.yaml")
    # The MSI preserves ProgramData. Before loading the canonical credential
    # store, narrowly repair the observed inherited installer ACL, never an
    # arbitrary configured path or foreign identity.
    from plasma_core import windows_state
    product = Path(os.environ["ProgramData"]) / "Plasma"
    registry = settings.get("registry_state_path", os.environ.get("PLASMA_MANAGER_REGISTRY_STATE_PATH_FALLBACK"))
    if (windows_state.current_sid() == "S-1-5-18"
            and Path(root).absolute() == product / "mock-ppu"
            and registry is not None
            and Path(registry) == product / "state" / "manager-registry.json"):
        if windows_state.restrict_inherited_credential_acl(product / "state" / "bootstrap-credentials.json"):
            print("Windows existing Bootstrap credential DACL restricted; review prior credential exposure", flush=True)
    job_name = "Local\\plasma-mock-" + uuid.uuid4().hex
    job = _create_job(job_name)
    stopped = threading.Event()
    child = None
    try:
        child = subprocess.Popen([
            sys.executable, "-I", "-B", "-m", "plasma_server.mock_ppu", "serve",
            "--root", str(root), "--control-plane", str(control_plane),
            "--host", "127.0.0.1", "--fleet-size", str(ppu_count), "--sites", str(site_count),
            "--mock-runtime-profile", str(Path(root).parent / "state" / "mock-runtime-profile.yaml"),
            "--manager-url", f"http://{host}:{port}", "--log-dir", str(Path(root).parent / "mock-logs"),
        ], env=dict(os.environ, PLASMA_MOCK_PARENT_JOB=job_name, PYTHONUNBUFFERED="1"))

        def observe() -> None:
            while not stopped.wait(0.5):
                if child.poll() is not None:
                    # Returning HTTP-ready with a dead required Mock is never
                    # accepted. SCM owns restart policy for the whole service.
                    os._exit(2)
        threading.Thread(target=observe, name="native-mock-owner", daemon=True).start()
        main()
    finally:
        stopped.set()
        close = c.WinDLL("kernel32", use_last_error=True).CloseHandle
        close.argtypes, close.restype = [w.HANDLE], w.BOOL
        close(job)  # Terminates only this Manager-owned Mock cohort.
        if child is not None:
            child.wait(timeout=15)
