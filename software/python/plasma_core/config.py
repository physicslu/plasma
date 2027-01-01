from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Callable, Mapping

import yaml

from .errors import ErrorCode, PlasmaError


IDENTITY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

#: Deprecated (#2108): still accepted and checked, so an existing file stays valid,
#: but without an effect on any Job or Receipt of a Controller. The three Site fields
#: are only the defaults of the PPU's own TCP protocol, for a request that omits them.
DEPRECATED_FIELDS = frozenset({
    "server.receipt_pass_ttl_days", "sites[].operation_timeout_s", "sites[].max_retries",
    "sites[].retry_backoff_s"})


def _invalid(name: str, reason: str) -> PlasmaError:
    """The one form of a refused value: which field, and why."""
    return PlasmaError(ErrorCode.CONFIG_INVALID, f"{name} {reason}",
                       context={"field": name, "reason": reason})


def _whole(least: int, most: int | None = None) -> tuple[Callable[[Any], bool], str]:
    return (lambda value: type(value) is int and least <= value
            and (most is None or value <= most),
            f"must be an integer of at least {least}" if most is None
            else f"must be an integer from {least} to {most}")


def _number(positive: bool) -> tuple[Callable[[Any], bool], str]:
    return (lambda value: type(value) in (int, float) and math.isfinite(value)
            and (value > 0 if positive else value >= 0),
            "must be a positive and finite number" if positive
            else "must be a finite number of at least 0")


_TEXT = (lambda value: isinstance(value, str) and bool(value.strip()), "must be a non-empty text")
_MAPPING = (lambda value: isinstance(value, dict), "must be a mapping")
#: Field -> (rule, what it says). Port 0 is for tests that let the system choose.
_SERVER_RULES: dict[str, tuple[Callable[[Any], bool], str]] = {
    "host": _TEXT, "port": _whole(0, 65535), "max_supported_sites": _whole(1, 8),
    "max_concurrent_jobs": _whole(1), "max_queue_depth_per_site": _whole(1),
    "receipt_pass_ttl_days": _number(True), "receipt_abnormal_ttl_days": _number(True),
    "receipt_max_count": _whole(1), "receipt_max_storage_bytes": _whole(1),
    "receipt_maintenance_interval_s": _number(True), "server_log_max_days": _number(True),
    "server_log_max_bytes": _whole(1), "max_metadata_bytes": _whole(1),
    "max_map_bytes": _whole(1), "max_binary_bytes": _whole(1),
}
_SITE_RULES: dict[str, tuple[Callable[[Any], bool], str]] = {
    "enabled": (lambda value: type(value) is bool, "must be true or false"),
    "interface": (lambda value: value in ("mock", "openocd", "fpga"),
                  "must be mock, openocd or fpga"),
    "target": (lambda value: value is None or _TEXT[0](value), "must be a non-empty text or absent"),
    "operation_timeout_s": _number(True), "max_retries": _whole(0),
    "retry_backoff_s": _number(False),
    "register_base": (lambda value: value is None or type(value) is int and value >= 0,
                      "must be an address of at least 0 or absent"),
    "mock": _MAPPING, "openocd": _MAPPING,
}


def _check(prefix: str, section: Any, rules: Mapping[str, tuple[Callable[[Any], bool], str]]) -> None:
    for name, (valid, reason) in rules.items():
        value = getattr(section, name)
        try:
            accepted = valid(value)
        except TypeError:  # a value that cannot even be compared
            accepted = False
        if not accepted:
            raise _invalid(f"{prefix}.{name}", f"{reason}, not {str(value)[:80]!r}")


@dataclass(slots=True)
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 9900
    max_supported_sites: int = 8
    max_concurrent_jobs: int = 2
    max_queue_depth_per_site: int = 16
    output_root: Path = Path("output")
    log_root: Path = Path("logs")
    receipt_pass_ttl_days: float = 7  # DEPRECATED_FIELDS
    receipt_abnormal_ttl_days: float = 30
    receipt_max_count: int = 10000
    receipt_max_storage_bytes: int = 1024 * 1024 * 1024
    receipt_maintenance_interval_s: float = 60
    server_log_max_days: float = 30
    server_log_max_bytes: int = 1280 * 1024 * 1024
    max_metadata_bytes: int = 65_536
    max_map_bytes: int = 1_048_576
    max_binary_bytes: int = 67_108_864


@dataclass(slots=True)
class SiteConfig:
    """One independently controlled, one-based Programming Site inside a PPU."""

    id: int
    enabled: bool = False
    interface: str = "mock"
    # Legacy Mock simulation fixture only; never a real-hardware Job default.
    # A real Job must declare its exact ICPN independently of Site selection.
    target: str | None = None
    operation_timeout_s: float = 30.0  # DEPRECATED_FIELDS
    max_retries: int = 0  # DEPRECATED_FIELDS
    retry_backoff_s: float = 0.05  # DEPRECATED_FIELDS
    register_base: int | None = None
    mock: dict[str, Any] = field(default_factory=dict)
    openocd: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class PPUConfig:
    """Identity of one physical Plasma Programming Unit (PPU)."""

    id: str = "local-ppu"
    facility_id: str = "default-facility"
    model: str = "generic"
    display_name: str = "Plasma Programming Unit"


@dataclass(slots=True)
class PlasmaConfig:
    server: ServerConfig
    sites: list[SiteConfig] = field(default_factory=list)
    ppu: PPUConfig = field(default_factory=PPUConfig)

    @property
    def site_count(self) -> int:
        return len(self.sites)

    @property
    def enabled_site_count(self) -> int:
        return sum(site.enabled for site in self.sites)

    def validate(self) -> None:
        for field_name, value in (
            ("ppu.id", self.ppu.id),
            ("ppu.facility_id", self.ppu.facility_id),
        ):
            if not isinstance(value, str) or IDENTITY_PATTERN.fullmatch(value) is None:
                raise _invalid(field_name, "must be 1-128 ASCII letters, digits, '.', '_' or '-', "
                                           "starting with a letter or digit")
        for field_name, value in (
            ("ppu.model", self.ppu.model),
            ("ppu.display_name", self.ppu.display_name),
        ):
            if not isinstance(value, str) or not value.strip() or len(value) > 256:
                raise _invalid(field_name, "must be 1-256 characters")

        _check("server", self.server, _SERVER_RULES)
        maximum = self.server.max_supported_sites
        if self.server.max_concurrent_jobs > maximum:
            raise _invalid("server.max_concurrent_jobs",
                           f"must not be larger than max_supported_sites ({maximum})")
        for index, site in enumerate(self.sites):
            if type(site.id) is not int or not 1 <= site.id <= maximum:
                raise _invalid(f"sites[{index}].id", f"must be an integer from 1 to {maximum}")
            if any(other.id == site.id for other in self.sites[:index]):
                raise _invalid(f"sites[{index}].id", f"must be unique; {site.id} is used twice")
            _check(f"sites[{index}]", site, _SITE_RULES)


def _section(name: str, raw: Any, kind: type) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise _invalid(name, "must be a mapping")
    unknown = sorted(str(key) for key in set(raw) - {item.name for item in fields(kind)})
    if unknown:
        raise _invalid(f"{name}.{unknown[0]}", "is not a known field")
    return dict(raw)


def _server_from_dict(raw: Any, base_dir: Path) -> ServerConfig:
    values = _section("server", raw, ServerConfig)
    for key in ("output_root", "log_root"):
        given = values.get(key, key.removesuffix("_root"))
        if not _TEXT[0](given):
            raise _invalid(f"server.{key}", "must be a folder name")
        path = Path(given)
        values[key] = path if path.is_absolute() else (base_dir / path).resolve()
    if type(values.get("port")) is int and values["port"] == 0:
        raise _invalid("server.port", "must be an integer from 1 to 65535, not '0'")
    return ServerConfig(**values)


def _site_from_dict(name: str, raw: Any) -> SiteConfig:
    values = _section(name, raw, SiteConfig)
    if "id" not in values:
        raise _invalid(f"{name}.id", "is missing")
    register_base = values.get("register_base")
    if isinstance(register_base, str):
        try:
            values["register_base"] = int(register_base, 0)
        except ValueError as exc:
            raise _invalid(f"{name}.register_base", "must be an address such as 0x43C00000") from exc
    return SiteConfig(**values)


def _ppu_from_dict(raw: Any) -> PPUConfig:
    return PPUConfig(**_section("ppu", raw, PPUConfig))


def load_config(path: str | Path) -> PlasmaConfig:
    config_path = Path(path).resolve()
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise PlasmaError(
            ErrorCode.CONFIG_INVALID,
            f"cannot load configuration: {config_path}",
            original_exception=exc,
        ) from exc
    if not isinstance(raw, dict):
        raise PlasmaError(ErrorCode.CONFIG_INVALID, "configuration root must be a mapping")
    declared_root_fields = {"ppu", "server", "sites"}
    unknown_root_fields = set(raw) - declared_root_fields
    if unknown_root_fields:
        raise PlasmaError(
            ErrorCode.CONFIG_INVALID,
            "configuration contains unknown root fields",
            context={"unknown_fields": sorted(str(field) for field in unknown_root_fields)},
        )
    server = _server_from_dict(raw.get("server", {}), config_path.parent.parent)
    ppu = _ppu_from_dict(raw.get("ppu", {}))
    listed = raw.get("sites", [])
    if not isinstance(listed, list):
        raise _invalid("sites", "must be a list")
    sites = [_site_from_dict(f"sites[{index}]", item) for index, item in enumerate(listed)]
    config = PlasmaConfig(server=server, sites=sites, ppu=ppu)
    config.validate()
    return config
