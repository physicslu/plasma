#!/usr/bin/env python3
"""Site seal recovery: the one way back from ``<state>/seals/site<N>.sealed``.

A seal is never cleared by a Worker restart, a session end or any Package
request. The Site Worker runs this procedure by itself (``ownership`` given: it
holds the Site), at most ``MAX_ATTEMPTS`` times per seal. The root CLI below is
the operator's way, with the Worker stopped. Every precondition must be proven:

  1. the seal marker exists and is well-formed;
  2. the Site Worker service is NOT running (no in-memory owner of the seal),
     or it is the caller and holds the Site's lock;
  3. the Runtime reports no active execution lease (or the Runtime is down);
     for the Worker: no Session owns the Site;
  4. no OpenOCD process and no Site admission record (single owner absent);
  5. the Hardware Adapter re-verifies SAFE_OFF for that Site.

FPGA Image lifecycle is owned by the PPU Loader, never by Site recovery.

Evidence before state transition: the SAFE_OFF proof and a copy of the marker
are durable in the evidence directory before the marker is removed, which is the
last step. On any failure, crash or power loss before that the Site stays sealed;
a removal that cannot be made durable puts the marker back. One recovery runs at
a time. Every attempt writes a root-private evidence record. ``diagnose`` runs
checks 1-5 only and changes nothing.

usage: ppu_site_recovery.py diagnose <site> | recover <site> --operator <name>
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping

EVIDENCE_SCHEMA = "plasma.ppu.site-seal-recovery.v1"
#: Automatic verifications per seal: each one briefly drives SWD.
MAX_ATTEMPTS = 3


def _marker(seal_dir: Path, site: int) -> tuple[Path, dict | None]:
    path = seal_dir / f"site{site}.sealed"
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return path, None
    except (OSError, ValueError):
        return path, {"unparseable": True}
    return path, data if isinstance(data, dict) else {"unparseable": True}


def checks(site: int, *, adapter, seal_dir: Path,
           worker_active: Callable[[], bool | None] | None = None,
           runtime_lease: Callable[[], str] | None = None,
           ownership: Callable[[], Mapping[str, str]] | None = None) -> dict[str, Any]:
    """Read-only precondition matrix. Values: PASS / FAIL / UNKNOWN."""
    path, marker = _marker(seal_dir, site)
    out: dict[str, Any] = {"site": site, "marker_path": str(path), "marker": marker}
    out["seal_present"] = ("PASS" if marker and not marker.get("unparseable") and marker.get("site") == site
                           else "FAIL")
    out["site_supported"] = "PASS" if site in adapter.supported_sites else "FAIL"
    if ownership is not None:
        owned = dict(ownership())
        out.update(owned)
        out["preconditions"] = "PASS" if all(value == "PASS" for value in (
            out["seal_present"], out["site_supported"], *owned.values())) else "BLOCKED"
        return out
    active = worker_active()
    out["worker_stopped"] = "PASS" if active is False else "FAIL" if active else "UNKNOWN"
    lease = runtime_lease()
    out["no_active_job"] = "PASS" if lease in ("idle", "runtime_down") else (
        "FAIL" if lease == "busy" else "UNKNOWN")
    out["runtime_lease"] = lease
    try:
        leftover = adapter.startup_sealed_sites()
        running = getattr(adapter, "_openocd_running", lambda: False)()
        out["no_external_owner"] = "FAIL" if site in leftover or running else "PASS"
    except Exception as exc:
        out["no_external_owner"] = "UNKNOWN"
        out["owner_error"] = type(exc).__name__
    keys = ("seal_present", "site_supported", "worker_stopped", "no_active_job",
            "no_external_owner")
    out["preconditions"] = "PASS" if all(out[k] == "PASS" for k in keys) else "BLOCKED"
    return out


def _fsync(path: Path, flags: int = os.O_DIRECTORY) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _new_name(evidence_dir: Path, site: int, suffix: str, create: Callable[[Path], Any]) -> tuple[Path, Any]:
    """``create`` an evidence name that never replaces an existing one."""
    stem = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-site{site}"
    n = 0
    while True:
        path = evidence_dir / f"{stem}{f'-{n}' if n else ''}{suffix}"
        try:
            return path, create(path)
        except FileExistsError:
            n += 1


def _write_evidence(evidence_dir: Path, site: int, outcome: str, payload: Mapping[str, Any]) -> Path:
    """Durable on return: content and name."""
    raw = json.dumps({"schema": EVIDENCE_SCHEMA, "outcome": outcome, **payload},
                     sort_keys=True, indent=1).encode()
    path, fd = _new_name(evidence_dir, site, f"-{outcome}.json", lambda name: os.open(
        name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    _fsync(evidence_dir)
    return path


def _seal_evidence(evidence_dir: Path, kind: str, seal: str) -> list[Path]:
    """This seal's records of one kind, oldest first. Raises if unreadable."""
    return sorted((evidence_dir / name for name in os.listdir(evidence_dir)
                   if name.endswith(f"-{kind}-{seal}.json")),
                  key=lambda path: path.lstat().st_mtime_ns)


def _last_error(evidence_dir: Path, seal: str) -> str:
    try:
        return str(json.loads(_seal_evidence(evidence_dir, "denied", seal)[-1].read_text())["error"])
    except (OSError, ValueError, LookupError, TypeError):
        return "VERIFICATION_INTERRUPTED"


def recover(site: int, *, operator: str, adapter, seal_dir: Path, evidence_dir: Path,
            worker_active: Callable[[], bool | None] | None = None,
            runtime_lease: Callable[[], str] | None = None,
            ownership: Callable[[], Mapping[str, str]] | None = None,
            timeout_s: float = 60.0) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", operator or ""):
        raise SystemExit("OPERATOR_NAME_REQUIRED")
    evidence_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    _fsync(evidence_dir.parent)
    lock = os.open(evidence_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return _recover(site, operator, adapter, seal_dir, evidence_dir, worker_active,
                        runtime_lease, ownership, timeout_s, lock)
    finally:
        os.close(lock)


def _recover(site: int, operator: str, adapter, seal_dir: Path, evidence_dir: Path,
             worker_active: Callable[[], bool | None] | None,
             runtime_lease: Callable[[], str] | None,
             ownership: Callable[[], Mapping[str, str]] | None,
             timeout_s: float, lock: int) -> dict[str, Any]:
    def check() -> dict[str, Any]:
        return checks(site, adapter=adapter, seal_dir=seal_dir, worker_active=worker_active,
                      runtime_lease=runtime_lease, ownership=ownership)

    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        locked = True
    except OSError:
        locked = False
    pre = check()
    record: dict[str, Any] = {"operator": operator, "time": time.time(), "checks": pre}
    attempt: Path | None = None
    kind = "denied"

    def denied(result: str = "DENIED_STILL_SEALED", **detail: Any) -> dict[str, Any]:
        record.update(result=result, **detail)
        if ownership is not None and attempt is None:
            return record  # asked again every minute, hardware untouched: no file
        try:
            record["evidence"] = str(_write_evidence(evidence_dir, site, kind, record))
        except OSError as exc:
            record.update(evidence=None, evidence_error=type(exc).__name__)
        return record

    if not locked:
        return denied(error="RECOVERY_IN_PROGRESS")
    if pre["preconditions"] != "PASS":
        return denied(**({} if ownership is None else {"error": "SITE_OWNER_PRESENT"
                         if pre["seal_present"] == "PASS" else "SEAL_UNREADABLE"}))
    if ownership is not None:
        # Counted per seal and durable before the hardware is touched, so that
        # neither a restart nor a crash during a verification adds one.
        seal = hashlib.sha256(json.dumps(pre["marker"], sort_keys=True).encode()).hexdigest()[:16]
        try:
            used = len(_seal_evidence(evidence_dir, "attempt", seal))
            if used >= MAX_ATTEMPTS:
                return denied(error="SAFE_OFF_ATTEMPTS_USED:" + _last_error(evidence_dir, seal))
            record["attempt"] = used + 1
            attempt = _write_evidence(evidence_dir, site, f"attempt-{seal}", record)
        except OSError as exc:
            return denied(error="EVIDENCE_NOT_DURABLE:" + type(exc).__name__)
        kind = f"denied-{seal}"
    try:
        verify = dict(adapter.verify_safe_off(site, deadline=time.monotonic() + timeout_s))
    except Exception as exc:  # TransportDenied / TransportUnknown / anything: stay sealed
        if attempt is not None and getattr(exc, "before_hardware", False):
            with contextlib.suppress(OSError):  # still there: it counts
                attempt.unlink()
            attempt = None
        return denied(safe_off="FAIL", error=getattr(exc, "code", type(exc).__name__))
    # Re-check after the hardware step: nothing may have changed meanwhile.
    post = check()
    record.update(safe_off=verify, post_checks=post)
    if post["preconditions"] != "PASS":
        return denied()
    if post["marker"] != pre["marker"]:
        return denied(error="SEAL_CHANGED_DURING_RECOVERY")
    marker = Path(pre["marker_path"])
    try:
        archived, _ = _new_name(evidence_dir, site, ".sealed", lambda name: os.link(
            marker, name, follow_symlinks=False))
        _fsync(archived, 0)
        record.update(marker_sha256=hashlib.sha256(archived.read_bytes()).hexdigest(),
                      archived_marker=str(archived), result="SEAL_REMOVAL_AUTHORIZED")
        record["evidence"] = str(_write_evidence(evidence_dir, site, "authorized", record))
    except OSError as exc:
        return denied(error="EVIDENCE_NOT_DURABLE:" + type(exc).__name__)
    try:
        marker.unlink()
        _fsync(seal_dir)
    except OSError as exc:
        error = "SEAL_REMOVAL_NOT_DURABLE:" + type(exc).__name__
        try:
            with contextlib.suppress(FileExistsError):
                os.link(archived, marker, follow_symlinks=False)
        except OSError:
            return denied("RECOVERY_INCOMPLETE", error=error)   # never reported as recovered
        with contextlib.suppress(OSError):
            _fsync(seal_dir)
        return denied(error=error)
    # The seal is gone and its proof is durable. This last record only confirms it.
    record["result"] = "RECOVERED"
    with contextlib.suppress(OSError):
        record["evidence"] = str(_write_evidence(evidence_dir, site, "recovered", record))
    return record


def main(argv: list[str]) -> int:  # pragma: no cover - thin production wiring
    import subprocess
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import ppu_site_worker as worker
    from ppu_site_adapter_abi5 import Abi5OpenocdAdapter
    import ppu_site_worker_service as svc

    if os.geteuid() != 0:
        print("SITE_RECOVERY_REQUIRES_ROOT", file=sys.stderr)
        return 77
    if len(argv) < 2 or argv[0] not in ("diagnose", "recover") or argv[1] not in ("1", "2"):
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 64
    site = int(argv[1])
    try:
        engine = svc.load_engine()
    except svc.EngineNotReady as exc:
        print(f"SITE_WORKER_ENGINE_NOT_READY:{exc.code}", file=sys.stderr)
        return 1
    adapter = Abi5OpenocdAdapter(openocd_root=engine.openocd_root, python=svc.PYTHON,
                                 adapter_khz=engine.adapter_khz,
                                 adapter_driver=engine.adapter_driver)

    def worker_active() -> bool | None:
        r = subprocess.run(["systemctl", "is-active", "plasma-site-worker.service"],
                           capture_output=True, text=True)
        state = r.stdout.strip()
        return False if state in ("inactive", "failed") else True if state == "active" else None

    def runtime_lease() -> str:
        r = subprocess.run(["systemctl", "is-active", "plasma-server.service"], capture_output=True, text=True)
        if r.stdout.strip() in ("inactive", "failed"):
            return "runtime_down"
        snap = worker.runtime_lease_snapshot(svc.RUNTIME_CONTROL)
        return "unknown" if snap is None else "busy" if snap.get("busy") else "idle"

    common = dict(adapter=adapter, seal_dir=svc.STATE / "seals", worker_active=worker_active,
                  runtime_lease=runtime_lease)
    if argv[0] == "diagnose":
        out = checks(site, **common)
    else:
        if len(argv) != 4 or argv[2] != "--operator":
            print("recover requires --operator <name>", file=sys.stderr)
            return 64
        out = recover(site, operator=argv[3], evidence_dir=svc.STATE / "recovery", **common)
    print(json.dumps(out, sort_keys=True, indent=1))
    return 0 if out.get("preconditions") == "PASS" or out.get("result") == "RECOVERED" else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
