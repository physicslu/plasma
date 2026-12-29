"""Programming Routes a customer added to this Controller (#2012, phase A).

One file per Route in ``customer-routes/`` next to the registry state, so an
update of PLASMA keeps it. A file is read only when its ``route_id`` is named:
a damaged one disables itself and nothing else. The prefix ``customer.`` is
reserved for these Routes; without a ``route_id`` only official Routes are
considered. No REST route writes here: ``plasmactl route`` runs on this host.

A customer Route is never qualified by being here, and it runs only on a PPU
proven to be of its class (``BundleProgrammingWorkflow.refuse_customer_route``).
"""
from __future__ import annotations

from contextlib import suppress
from pathlib import Path
from typing import Any, Mapping

from plasma_opf import bundle_v3

from .bootstrap import persist_private_json

DIRECTORY = "customer-routes"
QUALIFICATION = "CUSTOMER / NOT QUALIFIED"


class CustomerRouteError(ValueError):
    """Fixed reason code; never echoes the content of a file."""


def is_customer(route_id: object) -> bool:
    return type(route_id) is str and route_id.startswith(bundle_v3.CUSTOMER_ROUTE_PREFIX)


def _document(path: Path) -> tuple[dict[str, Any], bundle_v3.ProgrammingRoute]:
    try:
        document = bundle_v3.read_route_document(path)
        route = bundle_v3.parse_route(document)
        _sha256(document)
    except bundle_v3.BundleBuildError as exc:
        raise CustomerRouteError(str(exc)) from exc
    except (ValueError, OSError) as exc:
        raise CustomerRouteError("ROUTE_FILE_UNREADABLE") from exc
    if not is_customer(route.route_id):
        raise CustomerRouteError("CUSTOMER_ROUTE_PREFIX_REQUIRED")
    return document, route


def _sha256(document: Mapping[str, Any]) -> str:
    return bundle_v3.sha256_hex(bundle_v3.canonical_json(document))


def parse_frozen(frozen: object) -> bundle_v3.ProgrammingRoute:
    """The Route of a Batch-frozen document, verified again (never trusted)."""
    if (not isinstance(frozen, Mapping) or set(frozen) != {"route_id", "route_sha256", "document"}
            or not isinstance(frozen["document"], Mapping)
            or _sha256(frozen["document"]) != frozen["route_sha256"]):
        raise CustomerRouteError("CUSTOMER_ROUTE_NOT_FROZEN")
    route = bundle_v3.parse_route(frozen["document"])
    if route.route_id != frozen["route_id"] or not is_customer(route.route_id):
        raise CustomerRouteError("CUSTOMER_ROUTE_NOT_FROZEN")
    return route


class CustomerRoutes:
    def __init__(self, state_path: Path | None) -> None:
        """``state_path``: any file of the Manager state directory."""
        self.root = state_path.with_name(DIRECTORY) if state_path else None

    def _path(self, route_id: object) -> Path:
        if self.root is None:
            raise CustomerRouteError("CUSTOMER_ROUTES_NOT_PERSISTENT")
        if not is_customer(route_id) or bundle_v3.SAFE_NAME.fullmatch(route_id) is None:
            raise CustomerRouteError("ROUTE_ID_INVALID")
        return self.root / f"{route_id}.json"

    def freeze(self, route_id: object) -> dict[str, Any]:
        """The exact Route one Batch runs, read once at its start."""
        path = self._path(route_id)
        try:
            path.lstat()
        except FileNotFoundError as exc:
            raise CustomerRouteError("CUSTOMER_ROUTE_NOT_FOUND") from exc
        except OSError:
            pass  # reported as unreadable below
        document, route = _document(path)
        if route.route_id != route_id:
            raise CustomerRouteError("CUSTOMER_ROUTE_FILE_NAME_MISMATCH")
        return {"route_id": route_id, "route_sha256": _sha256(document), "document": document}

    def valid(self) -> list[bundle_v3.ProgrammingRoute]:
        """Every usable Route; a damaged file leaves out only itself."""
        found = []
        for path in sorted(self.root.glob("*.json")) if self.root else ():
            with suppress(CustomerRouteError):
                found.append(parse_frozen(self.freeze(path.stem)))
        return found

    # ------------------------------------------------- administration on the host
    def list(self) -> list[dict[str, Any]]:
        found = []
        for path in sorted(self.root.glob("*.json")) if self.root else ():
            entry = {"route_id": path.stem, "qualification": QUALIFICATION}
            try:
                frozen = self.freeze(path.stem)
                route = parse_frozen(frozen)
                entry.update(route.summary(), status="VALID", route_sha256=frozen["route_sha256"])
            except CustomerRouteError as exc:
                entry.update(status="INVALID", reason=str(exc))
            found.append(entry)
        return found

    def add(self, source: Path) -> str:
        """Check and keep one Route file. An existing ``route_id`` is never replaced."""
        document, route = _document(source)
        path = self._path(route.route_id)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            path.touch(mode=0o600, exist_ok=False)  # only one of two adds gets the name
        except FileExistsError as exc:
            raise CustomerRouteError("CUSTOMER_ROUTE_EXISTS") from exc
        try:
            persist_private_json(path, document)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return route.route_id

    def remove(self, route_id: str) -> None:
        """Past Batches keep their own copy of the Route."""
        try:
            self._path(route_id).unlink()
        except FileNotFoundError as exc:
            raise CustomerRouteError("CUSTOMER_ROUTE_NOT_FOUND") from exc
