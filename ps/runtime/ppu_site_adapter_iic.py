"""C-3 EEPROM adapter over the existing Root-admitted IIC Site session.

The root-owned service must supply a verified admission implementation, the
installed native Pin Router library and FPGA identity observer. This module
does not register itself, select a live route, or install privileged code.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import time
from typing import Any, Callable

from plasma_interfaces.axi_iic import (
    ADMISSION_DIR, AxiIicTransport, IicProgrammingSession, site_apertures,
    DEFAULT_IIC_CLOCK_HZ, timing_profile,
)
from plasma_interfaces.eeprom_24c import Eeprom24cProvider, EepromGeometry
from plasma_interfaces.linux_mmio import LinuxMMIO
from plasma_interfaces.pin_router import PinRouter
from ppu_site_worker import (ImageChangedBeforeHardware, MemoryProfile, TransportDenied,
                             TransportUnknown, require_image_unchanged)


@dataclass
class IicJobSession:
    transfer: Callable
    # Only the trusted Host session sets this after observed release.
    release_verified: bool = False


@contextmanager
def root_iic_job_session(site: int, *, admit: Callable, revoke: Callable,
                         router_library: Any, requested_hz: int = DEFAULT_IIC_CLOCK_HZ,
                         confirm_image: Callable[[], None] = lambda: None):
    """Reuse existing native ownership, never acquire an unadmitted aperture.

    The caller is the trusted Root service, not an uploaded Profile or Package.
    On any unproven outcome retain the admission record for reconciliation;
    no blind revoke, retry or second hardware session.
    """
    if os.geteuid() != 0 or site not in (1, 2):
        raise TransportDenied("IIC_ROOT_SITE_REQUIRED")
    # Validate before Root admission, not after a hardware owner is opened.
    timing_profile(requested_hz)
    record = ADMISSION_DIR / f"iic-site{site}-admission"
    if os.path.lexists(record):
        raise TransportDenied("SITE_ADMISSION_RECORD_PRESENT")
    def proven_revoke() -> None:
        revoked = revoke(site)
        if (revoked.get("result") != "SITE_ADMISSION_RECORD_REVOKED"
                or revoked.get("site_id") != site
                or revoked.get("existed") is not True or os.path.lexists(record)):
            raise TransportUnknown("IIC_ADMISSION_REVOKE_UNPROVEN")

    receipt = admit(site)
    apertures = site_apertures(site)
    resource = (apertures[0].base, apertures[1].base, 0xDC0000)
    if (receipt.get("result") != "SITE_ADMISSION_RECORD_ISSUED"
            or receipt.get("site_id") != site
            or receipt.get("record") != str(record)
            or receipt.get("iic_base") != f"0x{resource[0]:08X}"
            or receipt.get("pin_router_base") != f"0x{resource[1]:08X}"
            or receipt.get("iic_route") != f"0x{resource[2]:012X}"):
        raise TransportUnknown("IIC_ADMISSION_RECEIPT_INVALID")
    try:
        confirm_image()
    except ImageChangedBeforeHardware:
        # No aperture is open yet, so removing our own record is safe.
        proven_revoke()
        raise
    with LinuxMMIO(apertures, site_owner=site, site_owner_protocol="iic") as mmio:
        with mmio.claim_site(site, resource[0]) as iic, mmio.claim_site(site, resource[1]) as pins:
            driver = AxiIicTransport(iic.read32, iic.write32, base=resource[0],
                                     requested_hz=requested_hz)
            router = PinRouter(router_library, pins.read32, pins.write32,
                               site_id=site, base=resource[1])
            with IicProgrammingSession(driver, router, site=site, resource=resource) as native:
                session = IicJobSession(native.transfer)
                yield session
            # IicProgrammingSession.__exit__ has verified idle/disabled bus,
            # Router OFF, native lock release and unchanged route generation.
            # Keep the Linux Site/reload locks until the record is revoked.
            proven_revoke()
    session.release_verified = True


class IicEepromAdapter:
    """One selected Provider inside the existing C-3 operation guard."""

    name = "iic-eeprom-24c"
    supported_sites = frozenset({1, 2})
    operations = frozenset({"programming", "read"})
    finalizations = ("NO_RESET",)
    supports_stage_events = True
    execution_procedures = (
        {"id": "programming", "operations": ["program", "verify"],
         "segmented": False, "finalizations": ["NO_RESET"]},
        {"id": "read", "operations": ["read"], "segmented": False,
         "finalizations": ["NO_RESET"]},
    )

    def __init__(self, *, driver_abi: str, session_factory: Callable,
                 identity: Callable, startup_sealed_sites: Callable,
                 platform: dict[str, str] | None = None,
                 clock: Callable = time.monotonic, sleep: Callable = time.sleep):
        # ABI and all callbacks are installed Host configuration, not Job data.
        self.provider_bindings = frozenset({("eeprom-24c", "fpga", driver_abi)})
        self._session_factory = session_factory
        self._identity = identity
        self.platform = dict(platform or {})
        self._startup_sealed_sites = startup_sealed_sites
        self.clock, self.sleep = clock, sleep

    def identity(self):
        return self._identity()

    def startup_sealed_sites(self):
        return self._startup_sealed_sites()

    def run(self, site, operation, *, deadline, cancel, image=None,
            flash_range=None, operations=None, finalization="NO_RESET", stage_event=None,
            expected_identity=None):
        if site not in self.supported_sites or finalization != "NO_RESET":
            raise TransportDenied("IIC_ROUTE_UNSUPPORTED")
        bound = image if operation == "programming" else flash_range
        if (operation not in self.operations or bound is None
                or not isinstance(bound.profile, MemoryProfile)):
            raise TransportDenied("IIC_PROFILE_REQUIRED")
        try:
            settings = dict(bound.profile.settings)
            requested_hz = settings.pop("iic_clock_hz", DEFAULT_IIC_CLOCK_HZ)
            geometry = EepromGeometry(**settings)
        except (TypeError, ValueError) as exc:
            raise TransportDenied("IIC_GEOMETRY_INVALID") from exc
        try:
            timing_profile(requested_hz)
        except ValueError as exc:
            raise TransportDenied("IIC_CLOCK_RATE_UNSUPPORTED") from exc
        if (bound.profile.address < 0
                or bound.profile.address + bound.profile.size > geometry.capacity_bytes):
            raise TransportDenied("IIC_GEOMETRY_MISMATCH")
        if operation == "programming" and operations not in (
                ("program",), ("verify",), ("program", "verify")):
            raise TransportDenied("IIC_OPERATIONS_UNSUPPORTED")
        if cancel.is_set() or self.clock() >= deadline:
            raise TransportDenied("IIC_JOB_EXPIRED")
        try:
            confirm = {} if expected_identity is None else {
                "confirm_image": lambda: require_image_unchanged(self._identity, expected_identity)}
            # Legacy profiles and their existing host fixtures keep the
            # default factory call; explicit fast modes must reach the
            # same trusted Site session, never an alternative MMIO path.
            session_context = (self._session_factory(site, **confirm)
                               if requested_hz == DEFAULT_IIC_CLOCK_HZ else
                               self._session_factory(site, requested_hz=requested_hz, **confirm))
            with session_context as session:
                def transfer(messages):
                    if cancel.is_set() or self.clock() >= deadline:
                        raise TransportUnknown("IIC_JOB_INTERRUPTED")
                    return session.transfer(messages)

                provider = Eeprom24cProvider(geometry, transfer, clock=self.clock, sleep=self.sleep)
                if operation == "read":
                    actual = provider.read(bound.address, bound.length, deadline=deadline)
                    result = {"read_address": bound.address, "read_length": bound.length,
                              "bytes_read": len(actual), "sha256": hashlib.sha256(actual).hexdigest(),
                              "data_base64": base64.b64encode(actual).decode("ascii")}
                else:
                    steps = {}
                    for op in operations:
                        if stage_event is not None:
                            stage_event(op, "started")
                        if op == "program":
                            provider.program(bound.load_address, bound.payload, deadline=deadline)
                            steps[op] = {"write_address": bound.load_address,
                                         "bytes_written": len(bound.payload),
                                         "image_sha256": hashlib.sha256(bound.payload).hexdigest()}
                        else:
                            actual = provider.verify(bound.load_address, bound.payload, deadline=deadline)
                            steps[op] = {"verify_address": bound.load_address,
                                         "bytes_verified": len(actual),
                                         "readback_sha256": hashlib.sha256(actual).hexdigest()}
                        if stage_event is not None:
                            stage_event(op, "completed")
                    result = {"operations": list(operations), "steps": steps}
            if session.release_verified is not True:
                raise TransportUnknown("IIC_RELEASE_UNPROVEN")
            if cancel.is_set() or self.clock() >= deadline:
                raise TransportUnknown("IIC_JOB_INTERRUPTED")
        except (TransportUnknown, ImageChangedBeforeHardware):
            raise
        except Exception as exc:
            # Once session admission starts, a generic failure cannot prove
            # that no write occurred or that release was safe.
            raise TransportUnknown("IIC_SESSION_OUTCOME_UNPROVEN") from exc
        return {**result, "result": "PASS", "safe_off": session.release_verified,
                "safe_off_evidence": {"iic_session_release_verified": session.release_verified},
                "finalization": {"requested": "NO_RESET", "execution": "NOT_REQUESTED",
                                 "observed_target_state": "NOT_OBSERVED"}}
