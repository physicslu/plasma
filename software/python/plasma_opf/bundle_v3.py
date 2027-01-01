"""Canonical Bundle v3 construction from a Programming Route plus image.

This is the single host-side Bundle v3 writer for image programming
Bundles. It is shared by the Manager (Console-driven programming) and the
developer fixture builder (``scripts/bluepill_bundle_v3_image_build.py``).

A *Programming Route* is the declarative, data-only pair of Bundle Packages
that make a image image executable on one PPU platform:

* ``platform-provider`` Package: Provider options schema;
* ``programming-profile`` Package: Provider capabilities (target, Sites,
  operations, transport, Driver ABI, size limit) and the flash profile
  (target config, base, size, erase granularity).

The route is an input to Bundle construction, never an execution gate on the
PPU. The PPU still verifies the received Bundle bytes, owner authorization,
actual Target/FPGA/Driver ABI, Site ownership and SAFE_OFF at B2/B3/Job time.
Nothing in this module talks to a PPU, installs a Bundle, or touches hardware.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import stat
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable, Mapping

BUNDLE_SCHEMA = "plasma.ppu.bundle.v3"
ROUTE_SCHEMA = "plasma.opf.programming-route.v1"
CAPABILITIES_SCHEMA = "plasma.ppu.provider-capabilities.v2"
OPTIONS_SCHEMA = "plasma.ppu.provider-options.v1"
FLASH_PROFILE_SCHEMA = "plasma.ppu.openocd-flash-profile.v1"
# Target Completion Policy values a Route Profile may permit a Job to request
# explicitly (Programming Profile v2). NO_RESET is the fixed default and is
# always permitted; an omitted ``profile.completion`` permits only NO_RESET.
COMPLETION_POLICIES = ("NO_RESET", "RESET_HALT", "RESET_RUN")
# Provider-owned editable settings of the OpenOCD flash-profile family
# (Programming Profile v2 Phase 3). Each one maps onto an existing Route field
# the installed Provider already consumes, so a saved value always reaches
# execution: ``swd_clock_hz`` is ``flash_profile.transport_settings.clock_hz``
# -> Site Worker FlashProfile -> ``adapter speed`` (ABI-v5). Same bounds as the
# Route validator below and the Site Worker. Omitted: the Engine default.
PROVIDER_SETTINGS_SCHEMA: dict[str, dict[str, Any]] = {
    "swd_clock_hz": {"type": "integer", "unit": "Hz", "minimum": 1000,
                     "maximum": 12_500_000, "multiple_of": 1000,
                     "default": None, "route_field": "flash_profile.transport_settings.clock_hz"},
    # #2052, only for a Provider that names itself here: the least time between two
    # Flash writes, and whether the Flash must report "not busy" before the next
    # one. Omitted: 0 and true. A pacing of 0 always turns the check on.
    "programming_pacing_us": {
        "type": "integer", "unit": "us", "minimum": 0, "maximum": 1_000_000, "multiple_of": 1,
        "default": 0, "providers": ["plasma-native-stm32f1"],
        "write_bytes": 2,  # one Flash write of this Provider
        # Read-only reference, never a limit for the user's value.
        "manufacturer_reference": {
            "program_time_us": {"min": 40, "typical": 52.5, "max": 70},
            "conditions": "16-bit programming, TA -40 to +105 C",
            "source": "ST DS5319 Rev 20, Table 28"},
        "route_field": "flash_profile.programming_settings.pacing_us"},
    "busy_check_enable": {"type": "boolean", "default": True,
                          "providers": ["plasma-native-stm32f1"],
                          "route_field": "flash_profile.programming_settings.busy_check"},
    # The longest wait for one unit, and the time between two reads of the status
    # while the chip is busy (the first read never waits). Omitted: the defaults.
    "program_unit_timeout_ms": {
        "type": "integer", "unit": "ms", "minimum": 1, "maximum": 1000, "multiple_of": 1,
        "default": 100, "providers": ["plasma-native-stm32f1"],
        "manufacturer_reference": {
            "longest_ms": 0.07, "conditions": "16-bit programming, TA -40 to +105 C",
            "source": "ST DS5319 Rev 20, Table 28"},
        "route_field": "flash_profile.programming_settings.program_unit_timeout_ms"},
    "erase_unit_timeout_ms": {
        "type": "integer", "unit": "ms", "minimum": 1, "maximum": 2000, "multiple_of": 1,
        "default": 200, "providers": ["plasma-native-stm32f1"],
        "manufacturer_reference": {
            "longest_ms": 40, "conditions": "page (1 KB) erase, TA -40 to +105 C",
            "source": "ST DS5319 Rev 20, Table 28"},
        "route_field": "flash_profile.programming_settings.erase_unit_timeout_ms"},
    "busy_polling_interval_us": {
        "type": "integer", "unit": "us", "minimum": 0, "maximum": 1000, "multiple_of": 1,
        "default": 0, "providers": ["plasma-native-stm32f1"],
        "route_field": "flash_profile.programming_settings.busy_poll_us"},
}
#: Key in ``programming_settings`` -> its rule above.
FLASH_WAITS = {"program_unit_timeout_ms": "program_unit_timeout_ms",
               "erase_unit_timeout_ms": "erase_unit_timeout_ms",
               "busy_poll_us": "busy_polling_interval_us"}
MAX_PROGRAMMING_PROFILE_BYTES = 16384
# Controlled compatibility map: (Flash Profile schema, Driver ABI) -> the Site
# interface a Route requires (U10). The physical SWD Driver ABI keeps
# "openocd"; the Mock Driver ABI requires a "mock" Site, so a Mock Route can
# never qualify on a physical (openocd) Site and vice versa. Anything else is
# ROUTE_SITE_INTERFACE_UNSUPPORTED.
SITE_INTERFACE_BY_PROFILE_ABI: dict[tuple[str, str], str] = {
    (FLASH_PROFILE_SCHEMA, "plasma_swd:5"): "openocd",
    (FLASH_PROFILE_SCHEMA, "mock-simulated:1"): "mock",
}
# Same identifier/version grammar as the PPU Bundle v3 verifier.
SAFE_NAME = re.compile(r"[a-z][a-z0-9_.-]{0,63}\Z")
SAFE_VERSION = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\Z")
SAFE_FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}\.(?:bin|hex)\Z")
MAX_IMAGE_BYTES = 1024 * 1024
MAX_ROUTE_BYTES = 16 * 1024
#: Reserved for Routes a customer added to a Controller; no official Route has it.
CUSTOMER_ROUTE_PREFIX = "customer."


class BundleBuildError(ValueError):
    """Fixed reason code; never echoes untrusted input values."""


def _need(condition: bool, code: str) -> None:
    if not condition:
        raise BundleBuildError(code)


def canonical_json(value: object) -> bytes:
    return (json.dumps(value, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")


def sha256_hex(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def canonical_zip(contents: Mapping[str, bytes]) -> bytes:
    """Deterministic ZIP: sorted, STORED, fixed 1980 timestamp, regular 0644."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "x") as archive:
        for name, raw in sorted(contents.items()):
            entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = (stat.S_IFREG | 0o644) << 16
            entry.compress_type = zipfile.ZIP_STORED
            archive.writestr(entry, raw)
    return buffer.getvalue()


def _unique_pairs(pairs):
    result: dict[str, Any] = {}
    for key, value in pairs:
        _need(key not in result, "ROUTE_JSON_DUPLICATE_KEY")
        result[key] = value
    return result


@dataclass(frozen=True)
class ProgrammingRoute:
    route_id: str
    target: dict[str, str]
    image_package_kind: str
    provider_id: str
    provider_version: str
    provider_options: dict[str, Any]
    profile_id: str
    profile_version: str
    capabilities: dict[str, Any]
    flash_profile: dict[str, Any] | None
    # Explicitly permitted Completion Policies; None: the Route declares none.
    completion_permitted: tuple[str, ...] | None = None
    # A user's Programming Profile v2 document applied to this Route (Phase 3).
    # None: the Profile is derived from the Route itself (built-in), and the
    # Resource identity is exactly that of the Route.
    programming_profile: dict[str, Any] | None = None

    @property
    def icpn(self) -> str:
        return str(self.capabilities["target"])

    @property
    def max_image_bytes(self) -> int:
        return int(self.capabilities["max_image_bytes"])

    @property
    def site_interface(self) -> str:
        """Site interface required by the validated Profile, not a Site allowlist.

        Derived only from the explicit (Flash Profile schema, Driver ABI)
        compatibility map below. An unknown or incompatible combination fails
        closed; there is no default. New Profile schema families or Driver
        ABIs require a separately qualified mapping.
        """
        _need(self.flash_profile is not None, "ROUTE_SITE_INTERFACE_UNSUPPORTED")
        key = (self.flash_profile["schema"], self.capabilities["driver_abi"])
        _need(key in SITE_INTERFACE_BY_PROFILE_ABI, "ROUTE_SITE_INTERFACE_UNSUPPORTED")
        return SITE_INTERFACE_BY_PROFILE_ABI[key]

    def summary(self) -> dict[str, Any]:
        return {
            "route_id": self.route_id,
            "target": dict(self.target),
            "icpn": self.icpn,
            # A neutral route is matched by an installed Provider capability,
            # not by the historical name of its C-3 carrier interface.
            "site_interface": None if self.flash_profile is None else self.site_interface,
            "provider": self.provider_id,
            "profile": self.profile_id,
            "operations": list(self.capabilities["operations"]),
            "driver_abi": self.capabilities["driver_abi"],
            "transport": self.capabilities["transport"],
            "max_image_bytes": self.max_image_bytes,
            **({"memory_base": self.programming_profile["memory"]["regions"][0]["address"],
                "memory_size": self.programming_profile["memory"]["regions"][0]["size"]}
               if self.flash_profile is None else {
                   "target_config": self.flash_profile["target_config"],
                   "flash_base": self.flash_profile["flash_base"],
                   "flash_size": self.flash_profile["flash_size"]}),
            "completion_permitted": list(self.completion_permitted or COMPLETION_POLICIES[:1]),
            "transport_clock_hz": (None if self.flash_profile is None else
                                   (self.flash_profile.get("transport_settings") or {}).get("clock_hz")),
            # The applied user Programming Profile (None: built-in, Route-derived).
            "programming_profile_sha256": (None if self.programming_profile is None
                                           else sha256_hex(canonical_json(self.programming_profile))),
        }


# Basic operations a Route Profile may declare (same set as OPERATIONS below).
ROUTE_OPERATIONS = frozenset({"erase", "program", "verify", "read"})


def check_programming_settings(value: object, provider_id: object) -> None:
    """Flash settings of a Route (#2052), as the user chose them."""
    rule = PROVIDER_SETTINGS_SCHEMA["programming_pacing_us"]
    _need(provider_id in rule["providers"], "PROGRAMMING_SETTINGS_UNSUPPORTED")
    _need(type(value) is dict and bool(value) and set(value) <= {"pacing_us", "busy_check", *FLASH_WAITS}
          and type(value.get("pacing_us", 0)) is int
          and rule["minimum"] <= value.get("pacing_us", 0) <= rule["maximum"]
          and type(value.get("busy_check", True)) is bool, "PROGRAMMING_SETTINGS_INVALID")
    for key, name in FLASH_WAITS.items():
        rule = PROVIDER_SETTINGS_SCHEMA[name]
        _need(type(value.get(key, 0)) is int
              and rule["minimum"] <= value.get(key, rule["default"]) <= rule["maximum"],
              "PROGRAMMING_SETTINGS_INVALID")
    waits = _flash_waits(value)
    _need(waits["busy_poll_us"] < 1000 * min(
        waits["program_unit_timeout_ms"], waits["erase_unit_timeout_ms"]),
        "BUSY_POLLING_NOT_SHORTER_THAN_TIMEOUT")


def _flash_waits(value: Mapping[str, Any]) -> dict[str, int]:
    return {key: value.get(key, PROVIDER_SETTINGS_SCHEMA[name]["default"])
            for key, name in FLASH_WAITS.items()}


def effective_programming_settings(value: Mapping[str, Any]) -> dict[str, Any]:
    """What a Job really runs with, and why that needs care (codes for the user)."""
    pacing = value.get("pacing_us", 0)
    check = value.get("busy_check", True) or pacing == 0
    longest = PROVIDER_SETTINGS_SCHEMA["programming_pacing_us"][
        "manufacturer_reference"]["program_time_us"]["max"]
    risks = [] if check else ["BUSY_CHECK_OFF"]
    if not check and pacing < longest:
        risks.append("PACING_BELOW_MANUFACTURER_PROGRAM_TIME")
    waits = _flash_waits(value)
    for key, risk in (("program_unit_timeout_ms", "PROGRAM_TIMEOUT_BELOW_MANUFACTURER_TIME"),
                      ("erase_unit_timeout_ms", "ERASE_TIMEOUT_BELOW_MANUFACTURER_TIME")):
        if waits[key] < PROVIDER_SETTINGS_SCHEMA[key]["manufacturer_reference"]["longest_ms"]:
            risks.append(risk)
    return {"pacing_us": pacing, "busy_check": check, **waits, "risks": risks}


def least_programming_time_s(resource: Mapping[str, Any], image_bytes: int) -> float:
    """The time the pacing alone needs for a BIN Image; 0 without a pacing."""
    pacing = resource["constraints"].get("programming_settings", {}).get("pacing_us", 0)
    write = PROVIDER_SETTINGS_SCHEMA["programming_pacing_us"]["write_bytes"]
    return -(-image_bytes // write) * pacing / 1e6


def parse_route(payload: object) -> ProgrammingRoute:
    """Validate one route with the same rules the Bundle builders enforce."""
    _need(type(payload) is dict and set(payload) <= {
        "schema", "route_id", "description", "target", "image_package", "provider", "profile"}
        and {"schema", "route_id", "target", "image_package", "provider", "profile"} <= set(payload),
        "ROUTE_FIELDS_INVALID")
    _need(payload["schema"] == ROUTE_SCHEMA, "ROUTE_SCHEMA_UNSUPPORTED")
    route_id = payload["route_id"]
    _need(type(route_id) is str and SAFE_NAME.fullmatch(route_id) is not None, "ROUTE_ID_INVALID")
    target = payload["target"]
    _need(type(target) is dict and set(target) == {"platform", "board", "fpga_part"}
          and all(type(v) is str and SAFE_VERSION.fullmatch(v) for v in target.values()),
          "ROUTE_TARGET_INVALID")
    image_package = payload["image_package"]
    # The PPU Bundle v3 wire kind of the programming image Package, declared by
    # the route (data) so product code carries no retired vocabulary.
    _need(type(image_package) is dict and set(image_package) == {"kind"}
          and type(image_package["kind"]) is str
          and SAFE_NAME.fullmatch(image_package["kind"]) is not None
          and image_package["kind"] not in {"platform-provider", "programming-profile", "fpga-image"},
          "ROUTE_IMAGE_PACKAGE_INVALID")
    provider, profile = payload["provider"], payload["profile"]
    _need(type(provider) is dict and set(provider) == {"id", "version", "options"},
          "ROUTE_PROVIDER_INVALID")
    _need(type(profile) is dict and {"id", "version", "capabilities"} <= set(profile)
          and set(profile) <= {"id", "version", "capabilities", "flash_profile",
                               "completion", "programming_profile"}
          and ("flash_profile" in profile or "programming_profile" in profile),
          "ROUTE_PROFILE_INVALID")
    document = profile.get("programming_profile")
    # Structure only here; plasma_opf.profile_v2 validates the document and
    # its agreement with this Route wherever it is used.
    _need(document is None or (type(document) is dict and len(
        canonical_json(document)) <= MAX_PROGRAMMING_PROFILE_BYTES),
        "ROUTE_PROGRAMMING_PROFILE_INVALID")
    completion = None
    if "completion" in profile:
        raw = profile["completion"]
        permitted = raw.get("permitted") if type(raw) is dict else None
        _need(type(raw) is dict and set(raw) == {"permitted"} and type(permitted) is list
              and all(type(x) is str for x in permitted)
              and permitted == [x for x in COMPLETION_POLICIES if x in permitted]
              and COMPLETION_POLICIES[0] in permitted, "ROUTE_COMPLETION_INVALID")
        completion = tuple(permitted)
    for package in (provider, profile):
        _need(type(package["id"]) is str and SAFE_NAME.fullmatch(package["id"]) is not None
              and type(package["version"]) is str
              and SAFE_VERSION.fullmatch(package["version"]) is not None,
              "ROUTE_PACKAGE_ID_INVALID")
    _need(provider["id"] != profile["id"], "ROUTE_PACKAGE_ID_INVALID")
    options = provider["options"]
    _need(type(options) is dict and options.get("schema") == OPTIONS_SCHEMA
          and set(options) == {"schema", "options"} and type(options["options"]) is dict,
          "ROUTE_PROVIDER_OPTIONS_INVALID")
    caps = profile["capabilities"]
    _need(type(caps) is dict and set(caps) == {
        "schema", "target", "provider_package", "operations",
        "transport", "driver_abi", "fpga_package", "max_image_bytes"},
        "ROUTE_CAPABILITIES_INVALID")
    _need(caps["schema"] == CAPABILITIES_SCHEMA
          and caps["provider_package"] == provider["id"]
          and type(caps["target"]) is str and bool(caps["target"])
          and caps["transport"] == "fpga"
          and (caps["fpga_package"] is None or
               (type(caps["fpga_package"]) is str and SAFE_NAME.fullmatch(caps["fpga_package"])))
          and type(caps["driver_abi"]) is str and bool(caps["driver_abi"])
          and type(caps["operations"]) is list and bool(caps["operations"])
          and all(type(op) is str and op in ROUTE_OPERATIONS for op in caps["operations"])
          and len(set(caps["operations"])) == len(caps["operations"])
          and type(caps["max_image_bytes"]) is int
          and 0 < caps["max_image_bytes"] <= MAX_IMAGE_BYTES,
          "ROUTE_CAPABILITIES_INVALID")
    flash = profile.get("flash_profile")
    if "flash_profile" not in profile:
        # Profile v2 is the only source of geometry/settings for this route.
        # No installed Site adapter is implied by a valid offline Bundle.
        _need(completion is None, "ROUTE_PROFILE_COMPLETION_DUPLICATE")
        _neutral_constraints(document, provider["id"], profile["id"], caps["target"],
                             caps["operations"], caps["max_image_bytes"])
    else:
        required_flash = {"schema", "icpn", "target_config", "flash_base",
                          "flash_size", "erase_granularity"}
        _need(type(flash) is dict and required_flash <= set(flash)
              and set(flash) <= required_flash | {"transport_settings", "programming_settings"},
              "ROUTE_FLASH_PROFILE_INVALID")
        _need(flash["schema"] == FLASH_PROFILE_SCHEMA and flash["icpn"] == caps["target"]
              and type(flash["target_config"]) is str and bool(flash["target_config"])
              and all(type(flash[k]) is int for k in ("flash_base", "flash_size", "erase_granularity"))
              and flash["flash_base"] >= 0 and flash["flash_size"] > 0
              and flash["erase_granularity"] > 0
              and flash["flash_size"] % flash["erase_granularity"] == 0
              and caps["max_image_bytes"] <= flash["flash_size"],
              "ROUTE_FLASH_PROFILE_INVALID")
        if "transport_settings" in flash:
            settings = flash["transport_settings"]
            _need(type(settings) is dict and set(settings) == {"protocol", "clock_hz"}
                  and settings["protocol"] == "swd"
                  and type(settings["clock_hz"]) is int
                  and 1000 <= settings["clock_hz"] <= 12_500_000
                  and settings["clock_hz"] % 1000 == 0,
                  "ROUTE_TRANSPORT_CLOCK_INVALID")
        if "programming_settings" in flash:
            check_programming_settings(flash["programming_settings"], provider["id"])
    return ProgrammingRoute(
        route_id=route_id, target=dict(target), image_package_kind=image_package["kind"],
        provider_id=provider["id"], provider_version=provider["version"],
        provider_options=options,
        profile_id=profile["id"], profile_version=profile["version"],
        capabilities=caps, flash_profile=flash, completion_permitted=completion,
        programming_profile=None if document is None else json.loads(canonical_json(document)),
    )


def admit_route(payload: object) -> ProgrammingRoute:
    """``parse_route`` for a Route file of the Controller. The PPU derives the
    identity of an installed Bundle with ``parse_route`` and has no such rule."""
    route = parse_route(payload)
    flash = route.flash_profile
    # One bank, 512 KiB from 0x08000000. A larger F1 names the XL config, whose guard
    # reads the real size.
    _need(flash is None or flash["target_config"] != "target/stm32f1x.cfg"
          or 0x08000000 <= flash["flash_base"]
          and flash["flash_base"] + flash["flash_size"] <= 0x08080000,
          "ROUTE_FLASH_PROFILE_INVALID")
    return route


def read_route_document(path: Path) -> dict[str, Any]:
    _need(isinstance(path, Path) and not path.is_symlink() and path.is_file()
          and 0 < path.stat().st_size <= MAX_ROUTE_BYTES, "ROUTE_FILE_UNTRUSTED")
    try:
        return json.loads(path.read_bytes(), object_pairs_hook=_unique_pairs)
    except BundleBuildError:
        raise
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise BundleBuildError("ROUTE_JSON_INVALID") from exc


def load_route(path: Path) -> ProgrammingRoute:
    return admit_route(read_route_document(path))


def load_routes(root: Path) -> tuple[ProgrammingRoute, ...]:
    """Load every ``*.json`` route in one directory; any invalid file fails closed."""
    _need(isinstance(root, Path) and root.is_dir() and not root.is_symlink(),
          "ROUTE_ROOT_UNAVAILABLE")
    routes = tuple(load_route(path) for path in sorted(root.glob("*.json")))
    _need(len({r.route_id for r in routes}) == len(routes), "ROUTE_ID_DUPLICATE")
    _need(not any(r.route_id.startswith(CUSTOMER_ROUTE_PREFIX) for r in routes),
          "ROUTE_ID_RESERVED")
    return routes


def resolve_routes(routes: tuple[ProgrammingRoute, ...], *, icpn: str,
                   operations: tuple[str, ...] | list[str] | None = None,
                   ) -> tuple[ProgrammingRoute, ...]:
    """Routes compatible with the selected IC and operations, independent of Site.

    The PPU is authoritative for actual Site presence and interface capability;
    the immutable Job Binding still pins the owner's chosen Site.
    """
    return tuple(r for r in routes if r.icpn == icpn
                 and (operations is None
                      or all(op in r.capabilities["operations"] for op in operations)))


def user_image_identity(image_sha256: str, profile_id: str) -> tuple[str, str]:
    """Deterministic (asset_package_id, bundle_name) for a user image image."""
    _need(type(image_sha256) is str and re.fullmatch(r"[0-9a-f]{64}", image_sha256)
          is not None, "IMAGE_SHA256_INVALID")
    asset = f"img-{image_sha256[:16]}"
    name = f"{profile_id}-img-{image_sha256[:12]}"[:64]
    return asset, name


def safe_image_filename(filename: object) -> str:
    """Keep a user's plain safe name, else a name that declares the same format."""
    if type(filename) is str and SAFE_FILENAME.fullmatch(filename):
        return filename
    return "image.hex" if named_image_format(filename) == "intel_hex" else "image.bin"


def named_image_format(filename: object) -> str:
    suffix = Path(filename).suffix.lower() if type(filename) is str else ""
    return NAMED_IMAGE_FORMATS.get(suffix, "binary")


# --------------------------------------------------------------------------
# OFE-1A identity contract (docs/architecture/opf-resource-image-identity-v1.md)
#
# Programming Resource Set: every Bundle v3 Package except the Job Image,
# plus Target platform, Driver ABI and hardware constraints, each Package
# pinned by exact per-file content SHA256. Job Image Asset: image
# content SHA256/size/format/load address and target applicability. Job
# Binding: exact (Resource, Operation, range, Image, PPU, Site, ICPN, Profile).
#
# These identities are NOT an execution authority yet. Until OFE-1B adds
# PPU-side verification, the Bundle archive SHA256 remains the only Active
# Asset Set, B1/B2/B3 and Job identity, and nothing here may skip B1/B2/B3.
# --------------------------------------------------------------------------
RESOURCE_SET_SCHEMA = "plasma.opf.programming-resource-set.v2"
IMAGE_ASSET_SCHEMA = "plasma.opf.job-image-asset.v1"
JOB_BINDING_SCHEMA = "plasma.opf.job-image-binding.v1"
IMAGE_PLAN_SCHEMA = "plasma.opf.image-plan.v1"
# Same vocabulary as plasma_core.assets.ProgrammingAssetFormat. Intel HEX is
# parsed by the Site Worker (OpenOCD) and never by the Controller.
IMAGE_FORMATS = frozenset({"binary", "intel_hex"})
MAX_IMAGE_SECTIONS = 64
# The format a file name declares. Any other name is raw binary; the content is
# not inspected, so a renamed file is not recognized.
NAMED_IMAGE_FORMATS = {
    ".hex": "intel_hex", ".ihex": "intel_hex", ".ihx": "intel_hex",
    ".s19": "srec", ".s28": "srec", ".s37": "srec", ".srec": "srec", ".mot": "srec",
    ".elf": "elf", ".axf": "elf",
}
# User-selectable programming Operations: exactly the programming members of
# plasma_core.enums.Operation (status/cancel are control operations). A Profile
# declares the subset it supports; declaring one here grants NO execution: the
# PPU Runtime route admission (execution_router) stays the execution authority.
OPERATIONS = ("erase", "program", "verify", "read")
IMAGE_OPERATIONS = frozenset({"program", "verify"})
# The formal execution model: ONE ``programming`` Job runs an ordered
# ``operations`` list drawn from erase -> program -> verify. Every legal E/P/V
# selection (all three included) is this one Job kind with one Job Binding and
# one receipt; a Profile declares the basic operations, never ``programming``.
# ``read`` is an independent Job.
PROGRAMMING = "programming"
SEQUENCE_OPERATIONS = ("erase", "program", "verify")


def normalize_operations(operations: object) -> list[str]:
    """A legal ``programming`` list: non-empty, unique, in the fixed order.

    ``erase`` + ``verify`` without ``program`` is refused: Verify compares the
    IC with the Programming Image, which a just-erased IC can never equal.
    """
    _need(type(operations) in (list, tuple) and bool(operations)
          and all(type(op) is str for op in operations)
          and list(operations) == [op for op in SEQUENCE_OPERATIONS if op in operations],
          "JOB_OPERATIONS_INVALID")
    _need(list(operations) != ["erase", "verify"], "JOB_OPERATIONS_ERASE_VERIFY_UNSUPPORTED")
    return list(operations)


def operations_take_image(operations: object) -> bool:
    return "program" in operations or "verify" in operations
RESOURCE_KINDS = frozenset({"platform-provider", "programming-profile", "fpga-image"})
MAX_RESOURCE_PACKAGES = 31  # Bundle v3 verifier allows 32 Packages incl. Image.
HEX64 = re.compile(r"[0-9a-f]{64}\Z")
SAFE_PPU_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
PROVIDER_OPTIONS_FILE = "plasma-provider-options.json"
CAPABILITIES_FILE = "plasma-provider.json"
FLASH_PROFILE_FILE = "plasma-flash-profile.json"
COMPLETION_FILE = "plasma-completion.json"
PROGRAMMING_PROFILE_FILE = "plasma-programming-profile.json"


def _resource_members(route: ProgrammingRoute) -> dict[str, bytes]:
    """Canonical Provider + Profile member bytes, shared by writer and identity."""
    provider_dir = f"payload/packages/{route.provider_id}/data"
    profile_dir = f"payload/packages/{route.profile_id}/data"
    return {
        f"{provider_dir}/{PROVIDER_OPTIONS_FILE}": canonical_json(route.provider_options),
        f"{profile_dir}/{CAPABILITIES_FILE}": canonical_json(route.capabilities),
        **({} if route.flash_profile is None else {
            f"{profile_dir}/{FLASH_PROFILE_FILE}": canonical_json(route.flash_profile)}),
        **({} if route.completion_permitted is None else {
            f"{profile_dir}/{COMPLETION_FILE}":
                canonical_json({"permitted": list(route.completion_permitted)})}),
        **({} if route.programming_profile is None else {
            f"{profile_dir}/{PROGRAMMING_PROFILE_FILE}": canonical_json(route.programming_profile)}),
    }


def _package_entry(members: Mapping[str, bytes], pid: str, kind: str, version: str,
                   requires: list[str]) -> dict[str, Any]:
    paths = sorted(p for p in members if p.startswith(f"payload/packages/{pid}/"))
    return {"id": pid, "kind": kind, "version": version, "requires": requires,
            "files": [{"path": p, "size": len(members[p]),
                       "sha256": sha256_hex(members[p]), "executable": False}
                      for p in paths]}


def _resource_packages(route: ProgrammingRoute, members: Mapping[str, bytes],
                       fpga: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [
        _package_entry(members, route.provider_id, "platform-provider",
                       route.provider_version, []),
        *([] if fpga is None else [fpga]),
        _package_entry(members, route.profile_id, "programming-profile",
                       route.profile_version, [route.provider_id] +
                       ([] if fpga is None else [fpga["id"]])),
    ]


def _neutral_constraints(document: object, provider: str, profile: str, icpn: str,
                         operations: list[str], max_image: int) -> dict[str, Any]:
    """Use Profile v2 itself for a byte-addressable, no-erase memory route.

    The existing Profile v2 schema requires positive erase_unit even if erase
    is not an eligible operation; 1 is a range quantum, not erase capability.
    This bounded first case deliberately grants no installed Site interface.
    """
    from .profile_v2 import ProfileV2Error, parse_profile_v2
    try:
        normalized = parse_profile_v2(document).data
    except ProfileV2Error as exc:
        raise BundleBuildError("RESOURCE_NEUTRAL_PROFILE_INVALID") from exc
    _need(normalized == document, "RESOURCE_NEUTRAL_PROFILE_NOT_CANONICAL")
    identity = normalized["identity"]
    regions = normalized["memory"]["regions"]
    _need(identity["profile_id"] == profile and identity["manufacturer_icpn"] == icpn
          and normalized["provider"]["id"] == provider and len(regions) == 1
          and normalized["completion"]["permitted"] == ["NO_RESET"]
          and normalized["hardware"]["power_source"] == "external",
          "RESOURCE_NEUTRAL_PROFILE_MISMATCH")
    region = regions[0]
    _need(region["operations"] == operations and "erase" not in operations
          and bool(set(operations) & {"program", "verify"})
          and region["program_unit"] == region["erase_unit"] == 1
          and _is_int(max_image) and 0 < max_image <= min(region["size"], MAX_IMAGE_BYTES),
          "RESOURCE_NEUTRAL_PROFILE_MISMATCH")
    return {"icpn": icpn, "operations": list(operations), "max_image_bytes": max_image,
            "memory_base": region["address"], "memory_size": region["size"],
            "program_unit": region["program_unit"]}


def resource_set_descriptor(route: ProgrammingRoute, *,
                            fpga: dict[str, Any] | None = None) -> dict[str, Any]:
    """Canonical Resource descriptor; Image bytes and filename never enter it."""
    _need(isinstance(route, ProgrammingRoute), "ROUTE_REQUIRED")
    caps, flash = route.capabilities, route.flash_profile
    clock = None if flash is None else (flash.get("transport_settings") or {}).get("clock_hz")
    return parse_resource_set({
        "schema": RESOURCE_SET_SCHEMA,
        "target": dict(route.target),
        "abi": {"driver_abi": caps["driver_abi"], "transport": caps["transport"]},
        "constraints": (_neutral_constraints(route.programming_profile, route.provider_id,
                         route.profile_id, caps["target"], caps["operations"], caps["max_image_bytes"])
                        if flash is None else {
            "icpn": caps["target"],
            "operations": list(caps["operations"]),
            "max_image_bytes": caps["max_image_bytes"],
            "target_config": flash["target_config"], "flash_base": flash["flash_base"],
            "flash_size": flash["flash_size"],
            "erase_granularity": flash["erase_granularity"],
            **({} if route.completion_permitted is None
               else {"completion_permitted": list(route.completion_permitted)}),
            # The SWD clock the Provider applies (absent: Engine default).
            **({} if clock is None else {"transport_clock_hz": clock}),
            **({} if "programming_settings" not in flash
               else {"programming_settings": dict(flash["programming_settings"])}),
        }),
        "fpga_package": caps["fpga_package"],
        "image_package_kind": route.image_package_kind,
        "packages": _resource_packages(route, _resource_members(route), fpga),
        **({} if route.programming_profile is None
           else {"programming_profile": route.programming_profile}),
    })


def _is_int(value: object) -> bool:
    return type(value) is int


def parse_resource_set(payload: object) -> dict[str, Any]:
    """Strict structural validation; returns a normalized deep copy.

    A descriptor proves nothing about stored bytes by itself: a descriptor that
    did not come from :func:`resource_set_descriptor` or
    :func:`identity_from_manifest` must be compared with one derived from
    verified bytes (:func:`verify_resource_set`) before any use.
    """
    _need(type(payload) is dict and set(payload) - {"programming_profile"} == {
        "schema", "target", "abi", "constraints", "fpga_package",
        "image_package_kind", "packages"}, "RESOURCE_SET_FIELDS_INVALID")
    _need("programming_profile" not in payload or (
        type(payload["programming_profile"]) is dict
        and len(canonical_json(payload["programming_profile"])) <= MAX_PROGRAMMING_PROFILE_BYTES),
        "RESOURCE_PROGRAMMING_PROFILE_INVALID")
    _need(payload["schema"] == RESOURCE_SET_SCHEMA, "RESOURCE_SET_SCHEMA_UNSUPPORTED")
    target = payload["target"]
    _need(type(target) is dict and set(target) == {"platform", "board", "fpga_part"}
          and all(type(v) is str and SAFE_VERSION.fullmatch(v) for v in target.values()),
          "RESOURCE_TARGET_INVALID")
    abi = payload["abi"]
    _need(type(abi) is dict and set(abi) == {"driver_abi", "transport"}
          and type(abi["driver_abi"]) is str and 0 < len(abi["driver_abi"]) <= 64
          and abi["transport"] == "fpga", "RESOURCE_ABI_INVALID")
    c = payload["constraints"]
    neutral = type(c) is dict and "memory_base" in c
    if neutral:
        _need(set(c) == {"icpn", "operations", "max_image_bytes",
                         "memory_base", "memory_size", "program_unit"}
              and "programming_profile" in payload, "RESOURCE_CONSTRAINTS_INVALID")
    else:
        _need(type(c) is dict and set(c) - {"completion_permitted", "transport_clock_hz",
                                            "programming_settings"} == {
            "icpn", "operations", "max_image_bytes", "target_config",
            "flash_base", "flash_size", "erase_granularity"}
            and type(c["icpn"]) is str and 0 < len(c["icpn"]) <= 96
            and type(c["operations"]) is list and bool(c["operations"])
            and all(type(o) is str and o in OPERATIONS for o in c["operations"])
            and len(set(c["operations"])) == len(c["operations"])
            and type(c["target_config"]) is str and bool(c["target_config"])
            and all(_is_int(c[k]) for k in (
                "max_image_bytes", "flash_base", "flash_size", "erase_granularity"))
            and 0 < c["max_image_bytes"] <= MAX_IMAGE_BYTES
            and c["flash_base"] >= 0 and c["flash_size"] > 0 and c["erase_granularity"] > 0
            and c["flash_size"] % c["erase_granularity"] == 0
            and c["max_image_bytes"] <= c["flash_size"], "RESOURCE_CONSTRAINTS_INVALID")
        permitted = c.get("completion_permitted", list(COMPLETION_POLICIES[:1]))
        _need(type(permitted) is list and all(type(x) is str for x in permitted)
              and permitted == [x for x in COMPLETION_POLICIES if x in permitted]
              and COMPLETION_POLICIES[0] in permitted, "RESOURCE_CONSTRAINTS_INVALID")
        clock = c.get("transport_clock_hz", 1000)
        _need(_is_int(clock) and 1000 <= clock <= 12_500_000 and clock % 1000 == 0,
              "RESOURCE_CONSTRAINTS_INVALID")
        if "programming_settings" in c:
            check_programming_settings(
                c["programming_settings"],
                next((p.get("id") for p in payload["packages"] if type(p) is dict
                      and p.get("kind") == "platform-provider"), None)
                if type(payload["packages"]) is list else None)
    fw_kind = payload["image_package_kind"]
    _need(type(fw_kind) is str and SAFE_NAME.fullmatch(fw_kind) is not None
          and fw_kind not in RESOURCE_KINDS, "RESOURCE_IMAGE_KIND_INVALID")
    packages = payload["packages"]
    _need(type(packages) is list and 2 <= len(packages) <= MAX_RESOURCE_PACKAGES,
          "RESOURCE_PACKAGES_INVALID")
    seen: dict[str, str] = {}
    paths: set[str] = set()
    for package in packages:
        _need(type(package) is dict and set(package) == {
            "id", "kind", "version", "requires", "files"}, "RESOURCE_PACKAGE_INVALID")
        pid, kind = package["id"], package["kind"]
        _need(type(pid) is str and SAFE_NAME.fullmatch(pid) is not None
              and type(kind) is str and kind in RESOURCE_KINDS
              and type(package["version"]) is str
              and SAFE_VERSION.fullmatch(package["version"]) is not None,
              "RESOURCE_PACKAGE_INVALID")
        _need(pid not in seen, "RESOURCE_PACKAGE_CONFLICT")
        requires = package["requires"]
        _need(type(requires) is list and all(type(r) is str for r in requires)
              and len(set(requires)) == len(requires), "RESOURCE_PACKAGE_INVALID")
        # Dependencies must already be present: no missing Package, no cycle.
        _need(all(r in seen for r in requires), "RESOURCE_DEPENDENCY_MISSING")
        files = package["files"]
        _need(type(files) is list and bool(files), "RESOURCE_PACKAGE_FILES_INVALID")
        for entry in files:
            _need(type(entry) is dict and set(entry) == {"path", "size", "sha256", "executable"}
                  and type(entry["path"]) is str
                  and entry["path"].startswith(f"payload/packages/{pid}/")
                  and ".." not in entry["path"].split("/")
                  and _is_int(entry["size"]) and entry["size"] >= 0
                  and type(entry["sha256"]) is str and HEX64.fullmatch(entry["sha256"])
                  and type(entry["executable"]) is bool, "RESOURCE_FILE_DESCRIPTOR_INVALID")
            _need(entry["path"] not in paths, "RESOURCE_PACKAGE_CONFLICT")
            paths.add(entry["path"])
        seen[pid] = kind
    kinds = list(seen.values())
    _need(kinds.count("platform-provider") == 1 and kinds.count("programming-profile") == 1
          and kinds.count("fpga-image") <= 1, "RESOURCE_PACKAGE_SET_INVALID")
    provider = next(p for p in packages if p["kind"] == "platform-provider")
    profile = next(p for p in packages if p["kind"] == "programming-profile")
    _need(provider["id"] in profile["requires"], "RESOURCE_DEPENDENCY_MISSING")
    if neutral:
        expected = _neutral_constraints(payload["programming_profile"], provider["id"],
                                        profile["id"], c["icpn"], c["operations"],
                                        c["max_image_bytes"])
        _need(c == expected, "RESOURCE_NEUTRAL_PROFILE_MISMATCH")
    fpga = payload["fpga_package"]
    _need(fpga is None and "fpga-image" not in kinds
          or type(fpga) is str and seen.get(fpga) == "fpga-image",
          "RESOURCE_FPGA_PACKAGE_INVALID")
    return json.loads(canonical_json(payload))


def resource_set_sha256(descriptor: object) -> str:
    return sha256_hex(canonical_json(parse_resource_set(descriptor)))


def parse_image_asset(payload: object) -> dict[str, Any]:
    _need(type(payload) is dict and set(payload) == {
        "schema", "format", "sha256", "size", "load_address", "icpn"}
        and payload["schema"] == IMAGE_ASSET_SCHEMA, "IMAGE_ASSET_FIELDS_INVALID")
    _need(payload["format"] in IMAGE_FORMATS, "IMAGE_ASSET_FORMAT_UNSUPPORTED")
    _need(type(payload["sha256"]) is str and HEX64.fullmatch(payload["sha256"]) is not None
          and _is_int(payload["size"]) and 0 < payload["size"] <= MAX_IMAGE_BYTES
          and _is_int(payload["load_address"]) and payload["load_address"] >= 0
          and type(payload["icpn"]) is str and 0 < len(payload["icpn"]) <= 96,
          "IMAGE_ASSET_FIELDS_INVALID")
    return dict(payload)


def _check_applicable(asset: Mapping[str, Any], resource: Mapping[str, Any]) -> None:
    c = resource["constraints"]
    _need(asset["icpn"] == c["icpn"], "IMAGE_ASSET_TARGET_MISMATCH")
    if asset["format"] == "intel_hex":
        # The file names its own addresses: the Asset states only where the
        # allowed window starts. Only a real Flash back end parses it.
        _need("flash_base" in c and resource["target"]["platform"] != "mock",
              "IMAGE_ASSET_FORMAT_UNSUPPORTED")
        _need(asset["load_address"] == c["flash_base"], "IMAGE_ASSET_ADDRESS_INVALID")
        return
    _need(asset["size"] <= c["max_image_bytes"], "IMAGE_ASSET_EXCEEDS_PROFILE_MAX_IMAGE")
    if "memory_base" in c:
        offset = asset["load_address"] - c["memory_base"]
        _need(offset >= 0 and offset % c["program_unit"] == 0
              and offset + asset["size"] <= c["memory_size"], "IMAGE_ASSET_ADDRESS_INVALID")
        return
    # flash_base is the physical bank start; load_address is where this Image
    # is written. The whole erase window (size rounded up to erase units),
    # not only the Image bytes, must stay inside the bank.
    unit = c["erase_granularity"]
    offset = asset["load_address"] - c["flash_base"]
    erase_length = -(-asset["size"] // unit) * unit
    _need(offset >= 0 and offset % unit == 0
          and offset + asset["size"] <= c["flash_size"]
          and offset + erase_length <= c["flash_size"], "IMAGE_ASSET_ADDRESS_INVALID")


def image_asset_descriptor(resource: object, image: bytes, *,
                           load_address: int | None = None,
                           image_format: str = "binary") -> dict[str, Any]:
    """Image identity from actual bytes; the filename never enters it."""
    parsed = parse_resource_set(resource)
    _need(type(image) is bytes and len(image) > 0, "IMAGE_ASSET_EMPTY")
    descriptor = {
        "schema": IMAGE_ASSET_SCHEMA, "format": image_format,
        "sha256": sha256_hex(image), "size": len(image),
        "load_address": (parsed["constraints"].get("memory_base", parsed["constraints"].get("flash_base"))
                         if load_address is None else load_address),
        "icpn": parsed["constraints"]["icpn"],
    }
    return verify_image_asset(descriptor, image, parsed)


def verify_image_asset(descriptor: object, image: bytes,
                       resource: object) -> dict[str, Any]:
    """Fail closed unless declared SHA/size/format/address match bytes and Profile."""
    asset = parse_image_asset(descriptor)
    _need(type(image) is bytes and len(image) == asset["size"], "IMAGE_ASSET_SIZE_MISMATCH")
    _need(sha256_hex(image) == asset["sha256"], "IMAGE_ASSET_SHA256_MISMATCH")
    _check_applicable(asset, parse_resource_set(resource))
    return asset


def image_asset_sha256(descriptor: object) -> str:
    return sha256_hex(canonical_json(parse_image_asset(descriptor)))


def _job_range(parsed: Mapping[str, Any], operation: str, asset: Mapping[str, Any] | None,
               address: object, length: object,
               operations: list[str] | None = None) -> dict[str, int]:
    """The exact memory range an Operation acts on; part of the Binding identity."""
    c = parsed["constraints"]
    if operation in IMAGE_OPERATIONS or (
            operations is not None and operations_take_image(operations)):
        _need(asset is not None, "JOB_IMAGE_ASSET_REQUIRED")
        # Intel HEX: the window the Profile allows, not the written range.
        derived = {"address": asset["load_address"],
                   "length": (c["max_image_bytes"] if asset["format"] == "intel_hex"
                              else asset["size"])}
        _need(address is None and length is None
              or address == derived["address"] and length == derived["length"]
              and _is_int(address) and _is_int(length), "JOB_RANGE_MISMATCH")
        return derived
    # erase / read act on an explicit range and carry no Image Asset.
    _need(asset is None, "JOB_IMAGE_ASSET_NOT_ALLOWED")
    _need(_is_int(address) and _is_int(length), "JOB_RANGE_REQUIRED")
    base = c["memory_base"] if "memory_base" in c else c["flash_base"]
    size = c["memory_size"] if "memory_base" in c else c["flash_size"]
    offset = address - base
    _need(offset >= 0 and length > 0 and offset + length <= size,
          "JOB_RANGE_INVALID")
    if operation == "erase" or operations is not None:
        _need(offset % c["erase_granularity"] == 0
              and length % c["erase_granularity"] == 0, "JOB_RANGE_INVALID")
    return {"address": address, "length": length}


def job_image_binding(resource: object, asset: object | None = None, *,
                      ppu_id: str, site_id: int, operation: str,
                      address: int | None = None,
                      length: int | None = None,
                      operations: object | None = None,
                      truncation_approval: object | None = None) -> dict[str, Any]:
    """Exact Resource + Operation + range + Image + PPU + Site + Profile binding.

    ``operation == "programming"`` binds the ordered ``operations`` list (each
    declared by the Profile): with program or verify it requires the Image
    Asset and acts on exactly its range (an erase covers that Image's erase
    window); erase-only takes an explicit erase-aligned range and no Image.

    ``operation`` is user-selected and must be declared by the Resource Profile.
    ``program``/``verify`` require an applicable Image Asset and
    act on exactly its range; ``erase``/``read`` take an explicit range and no
    Image Asset. No I/O; a valid Binding authorizes nothing by itself.

    ``truncation_approval``: the SHA256 of the one Image plan (``image_plan``)
    whose dropped bytes the operator accepted; Intel HEX only.
    """
    parsed = parse_resource_set(resource)
    steps = None
    if operation == PROGRAMMING:
        steps = normalize_operations(operations)
        _need(all(op in parsed["constraints"]["operations"] for op in steps),
              "JOB_OPERATION_NOT_IN_PROFILE")
    else:
        _need(operations is None, "JOB_OPERATIONS_INVALID")
        _need(type(operation) is str and operation in OPERATIONS, "JOB_OPERATION_UNSUPPORTED")
        _need(operation in parsed["constraints"]["operations"], "JOB_OPERATION_NOT_IN_PROFILE")
    image = None if asset is None else parse_image_asset(asset)
    if image is not None:
        _check_applicable(image, parsed)
    _need(truncation_approval is None or image is not None
          and image["format"] == "intel_hex" and type(truncation_approval) is str
          and HEX64.fullmatch(truncation_approval) is not None, "TRUNCATION_APPROVAL_INVALID")
    job_range = _job_range(parsed, operation, image, address, length, steps)
    _need(type(ppu_id) is str and SAFE_PPU_ID.fullmatch(ppu_id) is not None,
          "JOB_BINDING_PPU_INVALID")
    _need(_is_int(site_id) and site_id >= 1, "JOB_BINDING_SITE_INVALID")
    profile = next(p for p in parsed["packages"] if p["kind"] == "programming-profile")
    return {
        "schema": JOB_BINDING_SCHEMA,
        "resource_set_sha256": resource_set_sha256(parsed),
        "operation": operation, "range": job_range,
        "image_asset_sha256": None if image is None else image_asset_sha256(image),
        "ppu_id": ppu_id, "site_id": site_id,
        "icpn": parsed["constraints"]["icpn"], "profile": profile["id"],
        # Only a ``programming`` Binding carries the list.
        **({} if steps is None else {"operations": steps}),
        **({} if truncation_approval is None else {"truncation_approval": truncation_approval}),
    }


def verify_job_binding(binding: object, resource: object, asset: object | None = None, *,
                       ppu_id: str, site_id: int, operation: str,
                       address: int | None = None, length: int | None = None,
                       operations: object | None = None,
                       truncation_approval: object | None = None) -> str:
    """Return the binding SHA256 only for the exact expected tuple."""
    expected = job_image_binding(resource, asset, ppu_id=ppu_id, site_id=site_id,
                                 operation=operation, address=address, length=length,
                                 operations=operations,
                                 truncation_approval=truncation_approval)
    _need(type(binding) is dict and canonical_json(binding) == canonical_json(expected),
          "JOB_BINDING_MISMATCH")
    return sha256_hex(canonical_json(expected))


# What one Intel HEX file does to one IC: computed by the Site Worker before any
# hardware access, checked by the Runtime and the Controller, and named by its
# SHA256 when an operator accepts its dropped bytes.
def image_plan(sections: Iterable[tuple[int, bytes]], *, image_sha256: str,
               icpn: str, resource_set_sha256: str, window: tuple[int, int],
               erase_unit: int) -> tuple[dict[str, Any], list[tuple[int, bytes]]]:
    """(plan, retained sections) of sorted, disjoint decoded ``sections``."""
    start, end = window[0], window[0] + window[1]
    kept, dropped = [], []
    for address, data in sections:
        last = address + len(data)
        low, high = min(max(address, start), last), max(min(last, end), address)
        if low < high:
            kept.append((low, data[low - address:high - address]))
            parts = [(address, low), (high, last)]
        else:
            parts = [(address, last)]
        dropped += [{"address": a, "length": z - a} for a, z in parts if a < z]
    return {
        "schema": IMAGE_PLAN_SCHEMA, "format": "intel_hex", "image_sha256": image_sha256,
        "icpn": icpn, "resource_set_sha256": resource_set_sha256,
        "window": {"address": start, "length": window[1]}, "erase_unit": erase_unit,
        "sections": [{"address": a, "length": len(d), "sha256": sha256_hex(d)} for a, d in kept],
        "dropped": dropped,
    }, kept


def check_image_plan(plan: object, *, image_sha256: str, icpn: str, resource_set_sha256: str,
                     window: tuple[int, int], erase_unit: int) -> str:
    """The SHA256 of a well-formed plan for exactly this Job, else an error."""
    fixed = image_plan((), image_sha256=image_sha256, icpn=icpn,
                       resource_set_sha256=resource_set_sha256, window=window,
                       erase_unit=erase_unit)[0]
    _need(type(plan) is dict and set(plan) == set(fixed)
          and all(plan[k] == v for k, v in fixed.items() if k not in ("sections", "dropped"))
          and type(plan["sections"]) is list and type(plan["dropped"]) is list
          and 0 < len(plan["sections"]) <= MAX_IMAGE_SECTIONS
          and len(plan["dropped"]) <= MAX_IMAGE_SECTIONS + 1, "IMAGE_PLAN_INVALID")
    start, end = window[0], window[0] + window[1]
    for name, keys in (("sections", {"address", "length", "sha256"}),
                       ("dropped", {"address", "length"})):
        last = 0
        for item in plan[name]:
            _need(type(item) is dict and set(item) == keys and _is_int(item["address"])
                  and _is_int(item["length"]) and item["length"] > 0
                  and item["address"] >= last, "IMAGE_PLAN_INVALID")
            last = item["address"] + item["length"]
            _need(start <= item["address"] and last <= end
                  and type(item["sha256"]) is str and HEX64.fullmatch(item["sha256"]) is not None
                  if name == "sections" else last <= start or item["address"] >= end,
                  "IMAGE_PLAN_INVALID")
    return sha256_hex(canonical_json(plan))


def image_plan_steps(plan: Mapping[str, Any], operations: Iterable[str]) -> dict[str, Any]:
    """Exactly what each step of a proven Job reports for this plan."""
    base, unit = plan["window"]["address"], plan["erase_unit"]
    pages: list[list[int]] = []
    for item in plan["sections"]:
        offset = item["address"] - base
        first = base + offset // unit * unit
        last = base - (-(offset + item["length"]) // unit) * unit
        if pages and first <= pages[-1][0] + pages[-1][1]:
            pages[-1][1] = last - pages[-1][0]
        else:
            pages.append([first, last - first])
    ranges = [[item["address"], item["length"]] for item in plan["sections"]]
    total = sum(length for _, length in ranges)
    steps = {
        "erase": {"erase_ranges": pages},
        "program": {"write_ranges": ranges, "bytes_written": total,
                    "image_sha256": plan["image_sha256"]},
        "verify": {"verify_ranges": ranges, "bytes_verified": total,
                   "readback_sha256s": [item["sha256"] for item in plan["sections"]]},
    }
    return {name: steps[name] for name in operations}


def identity_from_manifest(manifest: object, read_file) -> tuple[dict[str, Any], dict[str, Any]]:
    """Derive (Resource, Image) descriptors from one programming Bundle v3.

    ``read_file(path)`` returns stored member bytes (ZIP member or B3 staged
    file). Every byte read is checked against the manifest SHA256/size; the
    Resource Packages must be byte-identical to the canonical writer output, so
    a hand-edited or non-canonical Resource Package fails closed. This proves
    identity only; it does NOT replace B3 whole-archive verification.
    """
    _need(type(manifest) is dict and manifest.get("schema") == BUNDLE_SCHEMA
          and manifest.get("purpose") == "programming"
          and manifest.get("actions") == ["install", "verify"]
          and type(manifest.get("packages")) is list, "BUNDLE_MANIFEST_UNSUPPORTED")
    packages = manifest["packages"]
    _need(all(type(p) is dict and type(p.get("kind")) is str for p in packages),
          "BUNDLE_MANIFEST_UNSUPPORTED")
    image_pkgs = [p for p in packages if p["kind"] not in RESOURCE_KINDS]
    providers = [p for p in packages if p["kind"] == "platform-provider"]
    profiles = [p for p in packages if p["kind"] == "programming-profile"]
    images = [p for p in packages if p["kind"] == "fpga-image"]
    _need(len(image_pkgs) == len(providers) == len(profiles) == 1 and len(images) <= 1,
          "BUNDLE_PACKAGE_SET_UNSUPPORTED")
    provider, profile, fw_pkg = providers[0], profiles[0], image_pkgs[0]
    fpga = images[0] if images else None

    def read(entry: object) -> bytes:
        _need(type(entry) is dict and type(entry.get("path")) is str
              and _is_int(entry.get("size")) and type(entry.get("sha256")) is str,
              "BUNDLE_FILE_DESCRIPTOR_INVALID")
        raw = read_file(entry["path"])
        _need(type(raw) is bytes and len(raw) == entry["size"]
              and sha256_hex(raw) == entry["sha256"], "BUNDLE_FILE_MISMATCH")
        return raw

    def member(package: Mapping[str, Any], name: str, *, optional: bool = False) -> object:
        path = f"payload/packages/{package.get('id')}/data/{name}"
        entries = [e for e in package.get("files") or [] if type(e) is dict
                   and e.get("path") == path]
        if optional and not entries:
            return None
        _need(len(entries) == 1, "BUNDLE_RESOURCE_FILE_MISSING")
        try:
            return json.loads(read(entries[0]), object_pairs_hook=_unique_pairs)
        except BundleBuildError:
            raise
        except (ValueError, UnicodeError) as exc:
            raise BundleBuildError("BUNDLE_RESOURCE_JSON_INVALID") from exc

    # Reuse the Route validator: the stored Packages must form a valid Route.
    route = parse_route({
        "schema": ROUTE_SCHEMA, "route_id": profile.get("id"),
        "target": manifest.get("target"), "image_package": {"kind": fw_pkg["kind"]},
        "provider": {"id": provider.get("id"), "version": provider.get("version"),
                     "options": member(provider, PROVIDER_OPTIONS_FILE)},
        "profile": {"id": profile.get("id"), "version": profile.get("version"),
                    "capabilities": member(profile, CAPABILITIES_FILE),
                    **({} if (flash := member(profile, FLASH_PROFILE_FILE, optional=True))
                       is None else {"flash_profile": flash}),
                    **({} if (completion := member(profile, COMPLETION_FILE, optional=True))
                       is None else {"completion": completion}),
                    **({} if (document := member(profile, PROGRAMMING_PROFILE_FILE, optional=True))
                       is None else {"programming_profile": document})},
    })
    resource = resource_set_descriptor(route, fpga=fpga)
    _need(canonical_json(resource["packages"]) ==
          canonical_json([p for p in packages if p is not fw_pkg]), "BUNDLE_RESOURCE_NOT_CANONICAL")
    if fpga is not None:
        prefix = f'payload/packages/{fpga["id"]}/fpga/'
        _need(len(fpga["files"]) == 3 and not fpga["requires"] and
              all(f["path"].startswith(prefix) and not f["executable"] for f in fpga["files"])
              and {Path(f["path"]).suffix for f in fpga["files"]} == {".bin", ".hwh", ".json"},
              "BUNDLE_FPGA_IMAGE_TRIPLE_REQUIRED")
        for entry in fpga["files"]:
            read(entry)
    files = fw_pkg.get("files")
    _need(fw_pkg.get("requires") == [profile["id"]] and type(files) is list
          and len(files) == 1 and type(files[0]) is dict
          and files[0].get("executable") is False
          and type(files[0].get("path")) is str
          and files[0]["path"].startswith(f"payload/packages/{fw_pkg.get('id')}/data/")
          and files[0]["path"].endswith((".bin", ".hex")), "BUNDLE_IMAGE_PACKAGE_INVALID")
    return resource, image_asset_descriptor(
        resource, read(files[0]), image_format=named_image_format(files[0]["path"]))


def identity_from_archive(archive: bytes) -> tuple[dict[str, Any], dict[str, Any]]:
    """:func:`identity_from_manifest` over canonical Bundle v3 ZIP bytes."""
    _need(type(archive) is bytes and bool(archive), "BUNDLE_ARCHIVE_INVALID")
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            names = set(bundle.namelist())
            manifest = json.loads(bundle.read("manifest.json"), object_pairs_hook=_unique_pairs)

            def read_file(path: str) -> bytes:
                _need(path in names, "BUNDLE_FILE_MISSING")
                return bundle.read(path)

            return identity_from_manifest(manifest, read_file)
    except BundleBuildError:
        raise
    except (zipfile.BadZipFile, KeyError, ValueError, UnicodeError) as exc:
        raise BundleBuildError("BUNDLE_ARCHIVE_INVALID") from exc


def verify_resource_set(expected: object, manifest: object, read_file) -> str:
    """Fail closed unless stored Bundle bytes reproduce the expected Resource Set."""
    want = parse_resource_set(expected)
    actual, _image = identity_from_manifest(manifest, read_file)
    _need(canonical_json(actual) == canonical_json(want), "RESOURCE_SET_MISMATCH")
    return resource_set_sha256(actual)


@dataclass(frozen=True)
class ProgrammingBundle:
    archive: bytes
    archive_sha256: str
    bundle_name: str
    version: str
    target: dict[str, str]
    provider_id: str
    profile_id: str
    asset_package_id: str
    image_filename: str
    image_sha256: str
    image_size: int
    icpn: str
    # OFE-1A identity contract (informational). ``archive_sha256`` stays the
    # ONLY Active Asset Set / B1-B3 / Job authority; see module docstring.
    resource_set_sha256: str
    image_asset_sha256: str
    resource_set: dict[str, Any]

    def summary(self) -> dict[str, Any]:
        return {
            "bundle_schema": BUNDLE_SCHEMA,
            "archive_sha256": self.archive_sha256,
            "archive_size": len(self.archive),
            "bundle_name": self.bundle_name,
            "version": self.version,
            "target": dict(self.target),
            "provider": self.provider_id,
            "profile": self.profile_id,
            "asset_package_id": self.asset_package_id,
            "image_filename": self.image_filename,
            "image_sha256": self.image_sha256,
            "image_size": self.image_size,
            "icpn": self.icpn,
            "resource_set_sha256": self.resource_set_sha256,
            "image_asset_sha256": self.image_asset_sha256,
            "identity_authority": "archive_sha256",
        }


def with_fpga_package(route: ProgrammingRoute, package: Mapping[str, Any]) -> ProgrammingRoute:
    """The same Route, bound to this FPGA Package. Nothing else may change."""
    _need(route.site_interface == "openocd", "FPGA_PROVIDER_NOT_SUPPORTED")
    return replace(route, capabilities={**route.capabilities, "fpga_package": package["id"]})


def build_image_bundle(
    route: ProgrammingRoute,
    image: bytes,
    *,
    image_filename: str,
    asset_package_id: str,
    bundle_name: str,
    version: str = "1.0.0",
    fpga: dict[str, Any] | None = None,
    fpga_members: Mapping[str, bytes] | None = None,
    image_format: str = "binary",
) -> ProgrammingBundle:
    """Build Provider -> Profile -> Image Bundle v3 bytes; no I/O, no deployment."""
    _need(isinstance(route, ProgrammingRoute), "ROUTE_REQUIRED")
    _need(type(image) is bytes and len(image) > 0, "IMAGE_EMPTY")
    # Before the size: an encoded file is larger than its decoded Image.
    _need(image_format in IMAGE_FORMATS, "IMAGE_ASSET_FORMAT_UNSUPPORTED")
    # parse_route: max_image_bytes never exceeds the Flash size. The Site Worker
    # judges the decoded length of an encoded file.
    _need(image_format != "binary" or len(image) <= route.max_image_bytes,
          "IMAGE_EXCEEDS_PROFILE_MAX_IMAGE")
    _need(type(image_filename) is str and SAFE_FILENAME.fullmatch(image_filename)
          is not None and named_image_format(image_filename) == image_format,
          "IMAGE_FILENAME_INVALID")
    for value in (asset_package_id, bundle_name):
        _need(type(value) is str and SAFE_NAME.fullmatch(value) is not None,
              "PACKAGE_OR_BUNDLE_ID_INVALID")
    _need(asset_package_id not in {route.provider_id, route.profile_id,
                                  route.capabilities["fpga_package"]},
          "PACKAGE_OR_BUNDLE_ID_INVALID")
    _need(type(version) is str and SAFE_VERSION.fullmatch(version) is not None,
          "BUNDLE_VERSION_INVALID")

    resource = resource_set_descriptor(route, fpga=fpga)
    members = {
        **_resource_members(route),
        **(fpga_members or {}),
        f"payload/packages/{asset_package_id}/data/{image_filename}": image,
    }
    manifest = {
        "schema": BUNDLE_SCHEMA,
        "name": bundle_name, "version": version,
        "purpose": "programming", "target": dict(route.target),
        # The existing B3 verified-set reader requires this exact action set.
        "actions": ["install", "verify"],
        "packages": [
            *resource["packages"],
            _package_entry(members, asset_package_id, route.image_package_kind, version,
                           [route.profile_id]),
        ],
    }
    archive = canonical_zip({"manifest.json": canonical_json(manifest), **members})
    asset = image_asset_descriptor(resource, image, image_format=image_format)
    return ProgrammingBundle(
        archive=archive, archive_sha256=sha256_hex(archive),
        bundle_name=bundle_name, version=version, target=dict(route.target),
        provider_id=route.provider_id, profile_id=route.profile_id,
        asset_package_id=asset_package_id, image_filename=image_filename,
        image_sha256=sha256_hex(image), image_size=len(image),
        icpn=route.icpn,
        resource_set_sha256=resource_set_sha256(resource),
        image_asset_sha256=image_asset_sha256(asset), resource_set=resource,
    )


# The same envelope used by the Console's existing Bundle source.
MAX_BUNDLE_ARCHIVE_BYTES = 21 * 1024 * 1024


def route_bundle_from_archive(route: ProgrammingRoute,
                              archive: bytes) -> tuple[ProgrammingBundle, bytes]:
    """Bind an explicit Bundle to its selected Profile and Provider.

    A supplied FPGA Package may change the Profile's FPGA dependency only.
    Reproduce the archive with the shared writer to bind every supplied byte.
    """
    _need(isinstance(route, ProgrammingRoute), "ROUTE_REQUIRED")
    _need(type(archive) is bytes and 0 < len(archive) <= MAX_BUNDLE_ARCHIVE_BYTES,
          "BUNDLE_ARCHIVE_INVALID")
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            infos = bundle.infolist()
            # Bounded before any member is read (a deflated member may expand).
            _need(len(infos) <= 64 and sum(i.file_size for i in infos)
                  <= MAX_BUNDLE_ARCHIVE_BYTES, "BUNDLE_ARCHIVE_INVALID")
            manifest = json.loads(bundle.read("manifest.json"), object_pairs_hook=_unique_pairs)
            members: dict[str, bytes] = {}

            def read_member(path: str) -> bytes:
                members[path] = bundle.read(path)
                return members[path]

            resource, _asset = identity_from_manifest(manifest, read_member)
            fpga = next((p for p in resource["packages"] if p["kind"] == "fpga-image"), None)
            fpga_members = {}
            if fpga is not None:
                fpga_members = {f["path"]: members[f["path"]] for f in fpga["files"]}
                route = with_fpga_package(route, fpga)
            expected = resource_set_descriptor(route, fpga=fpga)
            _need(resource["constraints"]["icpn"] == expected["constraints"]["icpn"],
                  "BUNDLE_IC_MISMATCH")
            _need(resource["target"] == expected["target"], "BUNDLE_TARGET_MISMATCH")
            _need(canonical_json(resource) == canonical_json(expected),
                  "BUNDLE_RESOURCE_NOT_ROUTE")
            image_pkg = next(p for p in manifest["packages"]
                             if p["kind"] not in RESOURCE_KINDS)
            path = image_pkg["files"][0]["path"]
            image = members[path]
            rebuilt = build_image_bundle(
                route, image, image_filename=path.rsplit("/", 1)[1],
                asset_package_id=image_pkg["id"], bundle_name=manifest["name"],
                version=manifest["version"], fpga=fpga, fpga_members=fpga_members,
                image_format=named_image_format(path))
    except BundleBuildError:
        raise
    except (zipfile.BadZipFile, KeyError, IndexError, StopIteration, TypeError,
            ValueError, UnicodeError) as exc:
        raise BundleBuildError("BUNDLE_ARCHIVE_INVALID") from exc
    _need(rebuilt.archive == archive, "BUNDLE_NOT_CANONICAL")
    return rebuilt, image


def build_user_image_bundle(route: ProgrammingRoute, image: bytes, *,
                               filename: object = None, fpga: dict[str, Any] | None = None,
                               fpga_members: Mapping[str, bytes] | None = None,
                               ) -> ProgrammingBundle:
    """Console path: deterministic identities derived from the image digest."""
    _need(type(image) is bytes and 0 < len(image) <= MAX_IMAGE_BYTES,
          "IMAGE_SIZE_INVALID")
    asset, name = user_image_identity(sha256_hex(image), route.profile_id)
    return build_image_bundle(
        route if fpga is None else with_fpga_package(route, fpga),
        image, image_filename=safe_image_filename(filename),
        asset_package_id=asset, bundle_name=name, fpga=fpga, fpga_members=fpga_members,
        image_format=named_image_format(filename))
