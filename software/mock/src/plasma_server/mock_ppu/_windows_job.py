"""Windows lifetime ownership for the dedicated three-process Mock launcher.

The launcher itself enters the job *before* spawning any of its children.
The job is unnamed, its handle is not inherited, and no breakaway flag is
enabled. Windows closes this process's sole handle if SCM terminates it.
"""

from __future__ import annotations

import sys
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


def _assign_self() -> int:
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

    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise c.WinError(c.get_last_error())
    info = ExtendedLimitInformation()
    info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if (not kernel.SetInformationJobObject(job, 9, c.byref(info), c.sizeof(info))
            or not kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess())):
        error = c.WinError(c.get_last_error())
        kernel.CloseHandle(job)
        raise error
    # Intentionally keep this handle open for the entire supervisor lifetime.
    # Explicitly closing it here would terminate this process as well.
    return job
