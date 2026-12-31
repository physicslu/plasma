"""Programmer Packages of this Controller, and Project files that carry one (#2052, P5).

A Programmer Package is one released Programmer with its licence texts and source.
The release names each one by SHA-256 and size (``programmer_identity.PACKAGES``).
The whole file is compared before anything in it is read, so an unknown Package is
never opened, kept or handed on. Kept in ``programmer-packages/`` next to the
registry state. Nothing here installs or runs a Programmer.

An export is one file with a Project, unchanged, the Programmer Package it needs
and, for a customer Route, its Route file. It carries; it is never started itself.
"""
from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any, Mapping

from plasma_opf import bundle_v3

from . import programmer_identity
from .registry import write_state

DIRECTORY = "programmer-packages"
PROJECT_MEMBER = "project.plasma"
PACKAGE_MEMBER = "programmer-package.zip"
ROUTE_MEMBER = "route.json"
MAX_ROUTE_BYTES = 256 * 1024
#: What one request to the Manager (29 MiB, server.py) can carry as base64, so an
#: export that cannot be imported is never made.
MAX_EXPORT_BYTES = (29 * 1024 * 1024 - 64 * 1024) // 4 * 3


class ProgrammerPackageError(ValueError):
    """Fixed reason code; never echoes the content of a file."""


def component_of(raw: bytes) -> str:
    """Which released Package these bytes are."""
    digest = bundle_v3.sha256_hex(raw)
    for component, pin in programmer_identity.PACKAGES.items():
        if (digest, len(raw)) == (pin["sha256"], pin["size"]):
            return component
    raise ProgrammerPackageError("PROGRAMMER_PACKAGE_NOT_RELEASED")


def pin_of(programmer: Mapping[str, Any]) -> dict[str, Any]:
    """The Package of exactly this Programmer. Only the first one of a component
    has a Package; an older one that is still trusted has none."""
    component = programmer["component"]
    if programmer != {"component": component, **programmer_identity.TRUSTED[component][0]}:
        raise ProgrammerPackageError("PROGRAMMER_PACKAGE_NOT_RELEASED")
    return programmer_identity.PACKAGES[component]


class ProgrammerPackages:
    def __init__(self, state_path: Path | None) -> None:
        """``state_path``: any file of the Manager state directory."""
        self.root = state_path.with_name(DIRECTORY) if state_path else None

    def _path(self, sha256: str) -> Path:
        if self.root is None:
            raise ProgrammerPackageError("PROGRAMMER_PACKAGES_NOT_PERSISTENT")
        return self.root / f"{sha256}.zip"

    def get(self, pin: Mapping[str, Any]) -> bytes:
        path = self._path(pin["sha256"])
        try:
            raw = path.read_bytes() if path.stat().st_size == pin["size"] else b""
        except FileNotFoundError as exc:
            raise ProgrammerPackageError("PROGRAMMER_PACKAGE_NOT_FOUND") from exc
        except OSError as exc:
            raise ProgrammerPackageError("PROGRAMMER_PACKAGE_UNREADABLE") from exc
        if bundle_v3.sha256_hex(raw) != pin["sha256"]:
            raise ProgrammerPackageError("PROGRAMMER_PACKAGE_CHANGED")
        return raw

    def list(self) -> list[dict[str, Any]]:
        """Every released Package and whether this Controller holds it."""
        found = []
        for component, pin in sorted(programmer_identity.PACKAGES.items()):
            try:
                self.get(pin)
                status = {"status": "VALID"}
            except ProgrammerPackageError as exc:
                status = {"status": "INVALID", "reason": str(exc)}
            found.append({"component": component, **pin, **status})
        return found

    def keep(self, raw: bytes) -> str:
        """The same Package twice is one file; a damaged copy is replaced."""
        component = component_of(raw)
        pin = programmer_identity.PACKAGES[component]
        try:
            self.get(pin)
        except ProgrammerPackageError:
            path = self._path(pin["sha256"])
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_state(path, raw, private=True)
        return component

    # ------------------------------------------------- administration on the host
    def add(self, source: Path) -> str:
        try:
            if source.stat().st_size not in {
                    pin["size"] for pin in programmer_identity.PACKAGES.values()}:
                raise ProgrammerPackageError("PROGRAMMER_PACKAGE_NOT_RELEASED")
            return self.keep(source.read_bytes())
        except OSError as exc:
            raise ProgrammerPackageError("PROGRAMMER_PACKAGE_UNREADABLE") from exc

    def remove(self, component: str) -> None:
        """No Project and no Batch needs it here; only the next Export does."""
        pin = programmer_identity.PACKAGES.get(component)
        if pin is None:
            raise ProgrammerPackageError("PROGRAMMER_PACKAGE_NOT_RELEASED")
        try:
            self._path(pin["sha256"]).unlink()
        except FileNotFoundError as exc:
            raise ProgrammerPackageError("PROGRAMMER_PACKAGE_NOT_FOUND") from exc


def write_export(project: bytes, package: bytes, route: Mapping[str, Any] | None) -> bytes:
    members = {PROJECT_MEMBER: project, PACKAGE_MEMBER: package}
    if route is not None:
        members[ROUTE_MEMBER] = bundle_v3.canonical_json(route)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "x", zipfile.ZIP_STORED) as archive:  # both are packed already
        for name, raw in members.items():
            entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.create_system, entry.external_attr = 3, 0o100644 << 16
            archive.writestr(entry, raw)
    return buffer.getvalue()


def read_export(raw: bytes, max_project: int) -> tuple[bytes, bytes, dict[str, Any] | None]:
    """(Project file, Programmer Package, Route document). Proves nothing yet, but
    reads no member beyond its own limit."""
    limits = {PROJECT_MEMBER: max_project, ROUTE_MEMBER: MAX_ROUTE_BYTES, PACKAGE_MEMBER: max(
        pin["size"] for pin in programmer_identity.PACKAGES.values())}
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            infos = archive.infolist()
            names = {item.filename for item in infos}
            if (len(names) != len(infos) or not {PROJECT_MEMBER, PACKAGE_MEMBER} <= names <= set(limits)
                    or any(item.compress_type != zipfile.ZIP_STORED
                           or item.file_size > limits[item.filename] for item in infos)):
                raise ValueError("members")
            members = {name: archive.read(name) for name in names}
        route = json.loads(members[ROUTE_MEMBER]) if ROUTE_MEMBER in members else None
        if route is not None and not isinstance(route, dict):
            raise ValueError("route")
    except (zipfile.BadZipFile, ValueError, KeyError, OSError, EOFError, RuntimeError,
            RecursionError, NotImplementedError) as exc:
        raise ProgrammerPackageError("PROJECT_EXPORT_FILE_INVALID") from exc
    return members[PROJECT_MEMBER], members[PACKAGE_MEMBER], route
