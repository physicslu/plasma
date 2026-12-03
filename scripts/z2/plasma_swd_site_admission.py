"""Root-only Site admission records for SWD and bounded native IIC.

Runs on Z2 as root with the native ARMv7 Python 3.12.13. It grants nothing by
itself: it re-runs the *protected, source-pinned* Root G5 live admission
(``pl.hil.fpga_image_root.live_report`` with ``require_mmio=True``) while
holding the Root reload fence, and only then writes a short-lived,
root-private ``key=value`` record for the Runtime Site adapter. The OpenOCD
``plasma_swd`` adapter itself does not read it (it only holds the Site lock
and checks that PL holds a loaded Image).

Schema v4 adds the Root-policy Pin Router facts of the admitted Site
(``pin_router_base`` / ``swd_route``; ``none`` for the fixed-pin SWD Image),
derived only from the protected ``fpga_image_guard`` resource table and the
Root-validated Manifest resource names. The Runtime Site adapter passes the
route to OpenOCD (``plasma_swd route``); a Manifest never chooses pads.

It never loads FPGA, never writes the Root journal, never maps MMIO and never
touches the DUT. DUT voltage is neither measured nor attested here.

``axi_isolation_proven=1`` means the protected Root admission accepted the
current AXI policy (``UNPROVEN_ACCEPTED_FOR_SOURCE_BOUND_DEVELOPMENT``); the
exact policy string is emitted in the receipt and is NOT a production proof.

usage: plasma_swd_site_admission.py admit|revoke|admit-iic|revoke-iic <site>
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import time
from pathlib import Path

PROTECTED_ROOT = Path("/opt/plasma/privileged/fpga-root")
RECORD_DIR = Path("/run/plasma-z2-swd05")
RECORD_TTL_S = 300
SCHEMA = "plasma.swd.ps-admission.v4"
IIC_SCHEMA = "plasma.iic.ps-admission.v1"
AXI_POLICY = "UNPROVEN_ACCEPTED_FOR_SOURCE_BOUND_DEVELOPMENT"


class SiteAdmissionDenied(RuntimeError):
    pass


def need(ok: bool, code: str) -> None:
    if not ok:
        raise SiteAdmissionDenied(code)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _private_root_file(path: Path) -> os.stat_result:
    st = os.lstat(path)
    need(path.is_absolute() and not path.is_symlink() and
         (st.st_mode & 0o170000) == 0o100000 and st.st_uid == 0 and
         st.st_mode & 0o077 == 0, "FILE_NOT_ROOT_PRIVATE:" + path.name)
    return st


def verify_protected_tree(root: Path = PROTECTED_ROOT) -> str:
    """Check fixed, Linux-root-owned installed sources, without runtime rehash.

    File SHA256 qualification belongs to the install-time provisioner.
    SWD retains code-manifest stat identity and hardware owner locks.
    """
    need(root.is_absolute() and ".." not in root.parts,
         "PRIVILEGED_CODE_ROOT_INVALID")
    def require_owned(path: Path, directory: bool) -> os.stat_result:
        info = path.lstat()
        need((stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
             and info.st_uid == 0 and info.st_mode & 0o022 == 0,
             "PRIVILEGED_CODE_SOURCE_UNTRUSTED")
        return info

    for directory in (*reversed(root.parents), root):
        require_owned(directory, True)
    for relative in ("pl/hil/fpga_image_root.py", "pl/hil/fpga_image_guard.py",
                     "pl/hil/fpga_image_admission.py",
                     "software/python/plasma_interfaces/linux_mmio.py"):
        current = root
        for part in Path(relative).parts[:-1]:
            current = current / part
            require_owned(current, True)
        require_owned(root / relative, False)
    private = root / ".plasma-privileged-code.json"
    info = _private_root_file(private)
    need(0 < info.st_size <= 16384, "PRIVILEGED_CODE_MANIFEST_INVALID")
    return hashlib.sha256(private.read_bytes()).hexdigest()


def render_record(fields: dict, *, protocol: str = "swd") -> str:
    need(protocol in ("swd", "iic"), "PROTOCOL_DENIED")
    order = (
        "schema", "site_id", "boot_id", "trusted_code_sha256",
        "image_manifest_sha256", "loaded_image_sha256", "image_id",
        "root_image_session_id", "abi_version", "site_bitmap",
        "trusted_code_verified", "manager_operating", "active_image_attested",
        "axi_isolation_proven", "owner_scan_complete",
        "recovery_available", "journal_dev", "journal_ino", "journal_size",
        "journal_mtime_ns", "record_expires_epoch",
        "code_manifest_dev", "code_manifest_ino", "code_manifest_size",
        "code_manifest_mtime_ns", "pin_router_base") + (
            ("swd_route",) if protocol == "swd" else ("iic_base", "iic_route"))
    need(set(fields) == set(order), "RECORD_FIELDS_INCOMPLETE")
    out = []
    for key in order:
        value = str(fields[key])
        need("\n" not in value and "=" not in value and value != "",
             "RECORD_VALUE_INVALID:" + key)
        out.append(f"{key}={value}\n")
    return "".join(out)


def route_fields(router: tuple[int, int] | None) -> dict[str, str]:
    """Record/receipt text of guard.site_router(): fixed width upper-case hex
    or ``none`` for an Image without this Site's Pin Router."""
    if router is None:
        return {"pin_router_base": "none", "swd_route": "none"}
    base, route = router
    need(0 <= base <= 0xFFFFFFFF and 0 < route < 1 << 48, "ROUTER_POLICY_INVALID")
    return {"pin_router_base": f"0x{base:08X}", "swd_route": f"0x{route:012X}"}


def _write_private(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, text.encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def admit(site: int, *, protocol: str = "swd") -> dict:
    need(site in (1, 2), "SITE_INVALID")
    need(protocol in ("swd", "iic"), "PROTOCOL_DENIED")
    need(os.geteuid() == 0, "ROOT_REQUIRED")
    started_ns = time.monotonic_ns()
    code_sha256 = verify_protected_tree()
    source_info = _private_root_file(PROTECTED_ROOT / ".plasma-privileged-code.json")
    sys.path.insert(0, str(PROTECTED_ROOT))
    from pl.hil import fpga_image_guard as guard  # noqa: E402 (protected tree)
    from pl.hil import fpga_image_root as root  # noqa: E402
    need(Path(root.__file__).resolve() ==
         PROTECTED_ROOT / "pl/hil/fpga_image_root.py", "ROOT_MODULE_NOT_PROTECTED")
    root.trusted_local()
    release = root.read_image_manifest()
    try:  # Exact Site resources from the protected Root policy.
        guard.devmem_resources(release)
        if protocol == "swd":
            selected = route_fields(guard.site_router(release, site))
        else:
            iic, router, route = guard.site_iic(release, site)
            selected = {"pin_router_base": f"0x{router:08X}",
                        "iic_base": f"0x{iic:08X}",
                        "iic_route": f"0x{route:012X}"}
    except guard.TargetSafetyDenied as exc:
        raise SiteAdmissionDenied("RELEASE_NOT_ABI5_INDEPENDENT" if protocol == "swd"
                                  else "RELEASE_NOT_IIC_ADMITTED") from exc
    port = guard.RootZ2TargetPort(release=release)
    now = time.time()
    preflight_ns = time.monotonic_ns()
    # ADR-0007: fence SH + this Site's lock EX, so the other Site's running
    # OpenOCD stays compatible while reload and this Site's owner are refused.
    with port.exclusive(site=site):
        need(site not in guard.site_admission_records(),
             "SITE_ADMISSION_RECORD_PRESENT")
        lock_ns = time.monotonic_ns()
        state = root.read_state(release)
        need(state is not None and state["status"] == "IMAGE" and
             state["image"] == release.firmware_name and
             state["manifest_sha256"] == root.manifest_sha256() and
             state["firmware_sha256"] == release.firmware_sha256,
             "ROOT_JOURNAL_NOT_HELD_IMAGE")
        # The census exempts only the other Site's owner admitted on this
        # exact boot and Root IMAGE session.
        port.bind_site_session(boot_id=state["boot_id"], session_id=state["session_id"])
        # The protected Root journal has already proved the same-boot Image.
        # Runtime admission checks live hardware; dmesg history is not durable.
        journal_ns = time.monotonic_ns()
        report = root.live_site_admission_report(port, release)
        live_ns = time.monotonic_ns()
        need(report["target_boot_id"] == state["boot_id"],
             "BOOT_CHANGED_MANUAL_REVIEW")
        need(report["mmio_backend"] == "devmem" and
             report["axi_isolation"] == AXI_POLICY and
             report["bin_sha256"] == release.firmware_sha256,
             "ROOT_REPORT_NOT_DEVMEM_ADMITTED")
        js = _private_root_file(root.STATE)
        record = render_record({
            "schema": SCHEMA if protocol == "swd" else IIC_SCHEMA, "site_id": site,
            "boot_id": state["boot_id"], "trusted_code_sha256": code_sha256,
            "image_manifest_sha256": state["manifest_sha256"],
            "loaded_image_sha256": state["firmware_sha256"],
            "image_id": state["image_id"],
            "root_image_session_id": state["session_id"],
            "abi_version": 5, "site_bitmap": release.site_bitmap,
            "trusted_code_verified": 1, "manager_operating": 1,
            "active_image_attested": 1, "axi_isolation_proven": 1,
            "owner_scan_complete": 1,
            "recovery_available": 1,
            "journal_dev": js.st_dev, "journal_ino": js.st_ino,
            "journal_size": js.st_size, "journal_mtime_ns": js.st_mtime_ns,
            "record_expires_epoch": int(now) + RECORD_TTL_S,
            "code_manifest_dev": source_info.st_dev,
            "code_manifest_ino": source_info.st_ino,
            "code_manifest_size": source_info.st_size,
            "code_manifest_mtime_ns": source_info.st_mtime_ns,
            **selected,
        }, protocol=protocol)
        guard.protected(RECORD_DIR, file=False)
        target = RECORD_DIR / f"{protocol}-site{site}-admission"
        _write_private(target, record)
        record_ns = time.monotonic_ns()
    return {
        "result": "SITE_ADMISSION_RECORD_ISSUED", "site_id": site,
        "record": str(target),
        "record_sha256": hashlib.sha256(record.encode()).hexdigest(),
        "boot_id": state["boot_id"], "trusted_code_sha256": code_sha256,
        "root_image_session_id": state["session_id"],
        "image_id": state["image_id"],
        "axi_isolation_policy": report["axi_isolation"],
        "production_qualification": report["production_qualification"],
        "voltage_source": "NOT_MEASURED",
        **selected,
        "record_expires_epoch": int(now) + RECORD_TTL_S,
        "timing_ms": {
            "preflight": round((preflight_ns - started_ns) / 1e6, 3),
            "lock_and_fence": round((lock_ns - preflight_ns) / 1e6, 3),
            "root_journal": round((journal_ns - lock_ns) / 1e6, 3),
            "live_report": round((live_ns - journal_ns) / 1e6, 3),
            "record_commit": round((record_ns - live_ns) / 1e6, 3),
            "total": round((time.monotonic_ns() - started_ns) / 1e6, 3),
            **port.admission_timing_ms,
        },
    }


def revoke(site: int, *, protocol: str = "swd") -> dict:
    need(site in (1, 2) and os.geteuid() == 0, "REVOKE_DENIED")
    need(protocol in ("swd", "iic"), "PROTOCOL_DENIED")
    target = RECORD_DIR / f"{protocol}-site{site}-admission"
    existed = target.exists()
    if existed:
        _private_root_file(target)
        target.unlink()
    return {"result": "SITE_ADMISSION_RECORD_REVOKED", "site_id": site,
            "existed": existed}


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] not in ("admit", "revoke", "admit-iic", "revoke-iic") or argv[1] not in ("1", "2"):
        print("usage: plasma_swd_site_admission.py admit|revoke|admit-iic|revoke-iic 1|2", file=sys.stderr)
        return 2
    action, _, suffix = argv[0].partition("-")
    protocol = "iic" if suffix == "iic" else "swd"
    try:
        result = (admit if action == "admit" else revoke)(int(argv[1]), protocol=protocol)
    except Exception as exc:  # report a stable denial code only
        print(f"PLASMA_{protocol.upper()}_SITE_ADMISSION=" + json.dumps(
            {"result": "DENIED", "error": type(exc).__name__,
             "code": str(exc)[:160]}, sort_keys=True))
        return 1
    print(f"PLASMA_{protocol.upper()}_SITE_ADMISSION=" + json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
