"""Root-only IIC Site admission using the existing protected FPGA Root path.

This separate entry point preserves the SHA-pinned SWD OpenOCD engine.
It only issues/revokes a short-lived record; it never maps MMIO or drives DUT.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import time

# Isolated (-I -B -S) Root invocation uses only its release-bound sibling.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import plasma_swd_site_admission as shared

SCHEMA = "plasma.iic.ps-admission.v1"


def render_record(fields: dict, *, protocol: str = "iic") -> str:
    """Use the SWD record fields and replace only protocol-specific routing."""
    shared.need(protocol in ("iic", "spi", "uart"), "SITE_PROTOCOL_DENIED")
    schema = f"plasma.{protocol}.ps-admission.v1"
    router = fields["pin_router_base"]
    swd_fields = dict(fields)
    native_base = swd_fields.pop(f"{protocol}_base")
    native_route = swd_fields.pop(f"{protocol}_route")
    clock_base = swd_fields.pop("spi_clock_base", None) if protocol == "spi" else None
    swd_fields.update(schema=shared.SCHEMA, swd_route="0x000000000000")
    lines = shared.render_record(swd_fields).splitlines()
    lines = [f"schema={schema}" if line.startswith("schema=") else line
             for line in lines if not line.startswith("swd_route=")]
    lines.extend((f"{protocol}_base={native_base}", f"{protocol}_route={native_route}"))
    if clock_base is not None:
        shared.need(clock_base == f"0x{0x43600000+(int(fields['site_id'])-1)*0x10000:08X}",
                    "SPI_CLOCK_POLICY_INVALID")
        lines.append(f"spi_clock_base={clock_base}")
    shared.need(router.startswith("0x"), "ROUTER_POLICY_INVALID")
    return "\n".join(lines) + "\n"


def admit(site: int, *, protocol: str = "iic", require_programmable: bool = False) -> dict:
    shared.need(protocol in ("iic", "spi", "uart") and
                (not require_programmable or protocol == "spi"), "SITE_PROTOCOL_DENIED")
    shared.need(site in (1, 2) and os.geteuid() == 0, f"{protocol.upper()}_ROOT_SITE_REQUIRED")
    code_sha = shared.verify_protected_tree()
    source_info = shared._private_root_file(
        shared.PROTECTED_ROOT / ".plasma-privileged-code.json")
    sys.path.insert(0, str(shared.PROTECTED_ROOT))
    from pl.hil import fpga_image_guard as guard  # noqa: E402
    from pl.hil import fpga_image_root as root  # noqa: E402
    shared.need(Path(root.__file__).resolve() ==
                shared.PROTECTED_ROOT / "pl/hil/fpga_image_root.py",
                "ROOT_MODULE_NOT_PROTECTED")
    root.trusted_local()
    release = root.read_image_manifest()
    native, router, route = {"iic": guard.site_iic, "spi": guard.site_spi,
                             "uart": guard.site_uart}[protocol](release, site)
    clock = guard.site_spi_clock(release, site) if protocol == "spi" else None
    # The programmable Provider must not issue a legacy admission record.
    # Check the protected image resource before any owner record or MMIO access.
    if require_programmable:
        shared.need(clock is not None, "SPI_PROGRAMMABLE_IMAGE_REQUIRED")
    port = guard.RootZ2TargetPort(release=release)
    with port.exclusive(site=site):
        shared.need(site not in guard.site_admission_records(),
                    "SITE_ADMISSION_RECORD_PRESENT")
        state = root.read_state(release)
        shared.need(state is not None and state["status"] == "IMAGE" and
                    state["image"] == release.firmware_name and
                    state["manifest_sha256"] == root.manifest_sha256() and
                    state["firmware_sha256"] == release.firmware_sha256,
                    "ROOT_JOURNAL_NOT_HELD_IMAGE")
        port.bind_site_session(boot_id=state["boot_id"],
                               session_id=state["session_id"])
        report = root.live_site_admission_report(port, release)
        shared.need(report["target_boot_id"] == state["boot_id"] and
                    report["mmio_backend"] == "devmem" and
                    report["axi_isolation"] == shared.AXI_POLICY and
                    report["bin_sha256"] == release.firmware_sha256,
                    "ROOT_REPORT_NOT_DEVMEM_ADMITTED")
        js = shared._private_root_file(root.STATE)
        expires = int(time.time()) + shared.RECORD_TTL_S
        fields = {
            "schema": f"plasma.{protocol}.ps-admission.v1", "site_id": site, "boot_id": state["boot_id"],
            "trusted_code_sha256": code_sha,
            "image_manifest_sha256": state["manifest_sha256"],
            "loaded_image_sha256": state["firmware_sha256"],
            "image_id": state["image_id"],
            "root_image_session_id": state["session_id"],
            "abi_version": 5, "site_bitmap": release.site_bitmap,
            "trusted_code_verified": 1, "manager_operating": 1,
            "active_image_attested": 1, "axi_isolation_proven": 1,
            "owner_scan_complete": 1, "recovery_available": 1,
            "journal_dev": js.st_dev, "journal_ino": js.st_ino,
            "journal_size": js.st_size, "journal_mtime_ns": js.st_mtime_ns,
            "record_expires_epoch": expires,
            "code_manifest_dev": source_info.st_dev,
            "code_manifest_ino": source_info.st_ino,
            "code_manifest_size": source_info.st_size,
            "code_manifest_mtime_ns": source_info.st_mtime_ns,
            "pin_router_base": f"0x{router:08X}",
            f"{protocol}_base": f"0x{native:08X}", f"{protocol}_route": f"0x{route:012X}",
        }
        if clock is not None:
            fields["spi_clock_base"] = f"0x{clock:08X}"
        record = render_record(fields, protocol=protocol)
        guard.protected(shared.RECORD_DIR, file=False)
        target = shared.RECORD_DIR / f"{protocol}-site{site}-admission"
        shared._write_private(target, record)
    return {"result": "SITE_ADMISSION_RECORD_ISSUED", "site_id": site,
            "record": str(target), "record_sha256": hashlib.sha256(record.encode()).hexdigest(),
            "boot_id": state["boot_id"], "root_image_session_id": state["session_id"],
            f"{protocol}_base": fields[f"{protocol}_base"], "pin_router_base": fields["pin_router_base"],
            f"{protocol}_route": fields[f"{protocol}_route"], "record_expires_epoch": expires,
            "voltage_source": "NOT_MEASURED"}


def revoke(site: int, *, protocol: str = "iic") -> dict:
    shared.need(protocol in ("iic", "spi", "uart"), "SITE_PROTOCOL_DENIED")
    shared.need(site in (1, 2) and os.geteuid() == 0, f"{protocol.upper()}_REVOKE_DENIED")
    target = shared.RECORD_DIR / f"{protocol}-site{site}-admission"
    existed = target.exists()
    if existed:
        shared._private_root_file(target)
        target.unlink()
    return {"result": "SITE_ADMISSION_RECORD_REVOKED", "site_id": site,
            "existed": existed}


def main(argv: list[str], *, protocol: str = "iic") -> int:
    actions = ("admit", "revoke", "admit-programmable") if protocol == "spi" else ("admit", "revoke")
    if len(argv) != 2 or argv[0] not in actions or argv[1] not in ("1", "2"):
        print(f"usage: plasma_{protocol}_site_admission.py {'|'.join(actions)} 1|2", file=sys.stderr)
        return 2
    try:
        if argv[0] == "admit-programmable":
            result = admit(int(argv[1]), protocol=protocol, require_programmable=True)
        else:
            result = (admit if argv[0] == "admit" else revoke)(int(argv[1]), protocol=protocol)
    except Exception as exc:
        print(f"PLASMA_{protocol.upper()}_SITE_ADMISSION=" + json.dumps(
            {"result": "DENIED", "error": type(exc).__name__,
             "code": str(exc)[:160]}, sort_keys=True))
        return 1
    print(f"PLASMA_{protocol.upper()}_SITE_ADMISSION=" + json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
