"""Clock-policy proof adapter for the existing C-3 neutral-memory path.

Only Standard SPI mode 0, 3-byte address READ (03h), read/verify.
No erase/program capability or device qualification. Registration requires
verified same-release Root control plane and a programmable image at admission.
The installed trusted Host supplies the Root session and FPGA identity.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import os
import time
from typing import Callable

from plasma_interfaces.axi_spi import (
    ADMISSION_DIR, SPI_ROUTE, MAX_SCK_HZ, AxiSpiTransport,
    SpiProgrammingSession, site_apertures, spi_clock_divisor, _verify_admission,
)
from plasma_interfaces.linux_mmio import LinuxMMIO
from plasma_interfaces.pin_router import PinRouter
from ppu_site_worker import (ImageChangedBeforeHardware, MemoryProfile, TransportDenied,
                             TransportUnknown, require_image_unchanged)


@dataclass
class SpiJobSession:
    transfer: Callable
    nominal_sck_hz: int
    release_verified: bool = False


@contextmanager
def root_spi_job_session(site, *, requested_hz, admit, revoke, router_library,
                         confirm_image=lambda: None):
    """Existing SPI Root admission and exact same-Site MMIO ownership.

    No blind revoke on uncertainty. The trusted caller owns the C-3 Job
    lease and supplies installed Root callbacks, never uploaded code.
    """
    spi_clock_divisor(requested_hz)
    if os.geteuid() != 0 or site not in (1, 2):
        raise TransportDenied("SPI_ROOT_SITE_REQUIRED")
    record = ADMISSION_DIR / f"spi-site{site}-admission"
    if os.path.lexists(record):
        raise TransportDenied("SITE_ADMISSION_RECORD_PRESENT")
    apertures = site_apertures(site, programmable=True)
    resource = (apertures[0].base, apertures[1].base, SPI_ROUTE)
    clock_base = apertures[2].base
    def proven_revoke() -> None:
        revoked = revoke(site)
        if (revoked.get("result") != "SITE_ADMISSION_RECORD_REVOKED"
                or revoked.get("site_id") != site
                or revoked.get("existed") is not True or os.path.lexists(record)):
            raise TransportUnknown("SPI_ADMISSION_REVOKE_UNPROVEN")

    receipt = admit(site)
    if (receipt.get("result") != "SITE_ADMISSION_RECORD_ISSUED"
            or receipt.get("site_id") != site
            or receipt.get("record") != str(record)
            or receipt.get("spi_base") != f"0x{resource[0]:08X}"
            or receipt.get("pin_router_base") != f"0x{resource[1]:08X}"
            or receipt.get("spi_route") != f"0x{resource[2]:012X}"):
        raise TransportUnknown("SPI_ADMISSION_RECEIPT_INVALID")
    # The existing Root record, not Job data, proves the divider aperture.
    _verify_admission(site, resource, clock_base)
    try:
        confirm_image()
    except ImageChangedBeforeHardware:
        # No aperture is open yet, so removing our own record is safe.
        proven_revoke()
        raise
    with LinuxMMIO(apertures, site_owner=site, site_owner_protocol="spi") as mmio:
        with mmio.claim_site(site, resource[0]) as spi, \
             mmio.claim_site(site, resource[1]) as pins, \
             mmio.claim_site(site, clock_base) as divider:
            driver = AxiSpiTransport(spi.read32, spi.write32, base=resource[0])
            router = PinRouter(router_library, pins.read32, pins.write32,
                               site_id=site, base=resource[1])
            with SpiProgrammingSession(driver, router, site=site, resource=resource,
                                       clock_port=divider, requested_hz=requested_hz) as native:
                session = SpiJobSession(native.transfer, driver.nominal_sck_hz)
                yield session
            # Native release must have completed; retain Linux locks until
            # the matching Root record is removed and absence is observed.
            proven_revoke()
    session.release_verified = True


class SpiReadVerifyAdapter:
    """Read/verify only; trusted Host supplies release-bound Root callbacks."""

    name = "spi-read-verify"
    supported_sites = frozenset({1, 2})
    operations = frozenset({"programming", "read"})
    finalizations = ("NO_RESET",)
    supports_stage_events = True
    execution_procedures = (
        {"id": "programming", "operations": ["verify"],
         "segmented": False, "finalizations": ["NO_RESET"]},
        {"id": "read", "operations": ["read"],
         "segmented": False, "finalizations": ["NO_RESET"]},
    )

    def __init__(self, *, driver_abi, session_factory, identity,
                 startup_sealed_sites, platform=None, clock=time.monotonic):
        self.provider_bindings = frozenset({(self.name, "fpga", driver_abi)})
        self._session_factory = session_factory
        self._identity = identity
        self._startup_sealed_sites = startup_sealed_sites
        self.platform = dict(platform or {})
        self.clock = clock

    def identity(self):
        return self._identity()

    def startup_sealed_sites(self):
        return self._startup_sealed_sites()

    def run(self, site, operation, *, deadline, cancel, image=None,
            flash_range=None, operations=None, finalization="NO_RESET", stage_event=None,
            expected_identity=None):
        bound = image if operation == "programming" else flash_range
        if (site not in self.supported_sites or finalization != "NO_RESET"
                or operation not in self.operations or bound is None
                or not isinstance(bound.profile, MemoryProfile)
                or (operation == "programming" and operations != ("verify",))
                or (operation == "read" and "read" not in bound.profile.operations)
                or (operation == "programming" and "verify" not in bound.profile.operations)):
            raise TransportDenied("SPI_ROUTE_UNSUPPORTED")
        try:
            settings = bound.profile.settings
            if set(settings) != {"spi_clock_hz", "capacity_bytes"}:
                raise ValueError("SPI_PROFILE_FIELDS_INVALID")
            hz, capacity = settings["spi_clock_hz"], settings["capacity_bytes"]
            divisor = spi_clock_divisor(hz)
            if (type(capacity) is not int or not 0 < capacity <= 1 << 24
                    or not 0 <= bound.profile.address
                    or bound.profile.address + bound.profile.size > capacity):
                raise ValueError("SPI_PROFILE_RANGE_INVALID")
            address = bound.load_address if operation == "programming" else bound.address
            length = len(bound.payload) if operation == "programming" else bound.length
            bound.profile.check_range(address, length)
        except Exception as exc:
            raise TransportDenied("SPI_PROFILE_INVALID") from exc
        if cancel.is_set() or self.clock() >= deadline:
            raise TransportDenied("SPI_JOB_EXPIRED")
        try:
            if operation == "programming" and stage_event is not None:
                stage_event("verify", "started")
            confirm = {} if expected_identity is None else {
                "confirm_image": lambda: require_image_unchanged(self._identity, expected_identity)}
            with self._session_factory(site, requested_hz=hz, **confirm) as session:
                if session.nominal_sck_hz != MAX_SCK_HZ // divisor:
                    raise TransportUnknown("SPI_CLOCK_RECEIPT_MISMATCH")
                actual = bytearray()
                while len(actual) < length:
                    if cancel.is_set() or self.clock() >= deadline:
                        raise TransportUnknown("SPI_JOB_INTERRUPTED")
                    n = min(4096, length - len(actual))
                    tx = b"\x03" + (address + len(actual)).to_bytes(3, "big") + bytes(n)
                    rx = session.transfer(tx)
                    if type(rx) is not bytes or len(rx) != len(tx):
                        raise TransportUnknown("SPI_READ_RESPONSE_INVALID")
                    actual.extend(rx[4:])
            if session.release_verified is not True:
                raise TransportUnknown("SPI_RELEASE_UNPROVEN")
            if cancel.is_set() or self.clock() >= deadline:
                raise TransportUnknown("SPI_JOB_INTERRUPTED")
            data = bytes(actual)
            digest = hashlib.sha256(data).hexdigest()
            if operation == "programming":
                if data != bound.payload:
                    raise TransportUnknown("SPI_VERIFY_MISMATCH")
                result = {"operations": ["verify"], "steps": {"verify": {
                    "verify_address": address, "bytes_verified": length,
                    "readback_sha256": digest}}}
                if stage_event is not None:
                    stage_event("verify", "completed")
            else:
                result = {"read_address": address, "read_length": length,
                          "bytes_read": length, "sha256": digest,
                          "data_base64": base64.b64encode(data).decode("ascii")}
        except (TransportUnknown, ImageChangedBeforeHardware):
            raise
        except Exception as exc:
            raise TransportUnknown("SPI_SESSION_OUTCOME_UNPROVEN") from exc
        return {**result, "result": "PASS", "safe_off": session.release_verified,
                "safe_off_evidence": {"spi_session_release_verified": session.release_verified},
                "provider_settings": {"spi_clock_hz": hz},
                "spi_clock": {"requested_hz": hz, "divisor": divisor,
                              "nominal_sck_hz": session.nominal_sck_hz, "measured": False},
                "finalization": {"requested": "NO_RESET", "execution": "NOT_REQUESTED",
                                 "observed_target_state": "NOT_OBSERVED"}}
