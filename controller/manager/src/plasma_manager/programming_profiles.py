"""Controller-local Programming Profile v2 editor service (Phase 3).

The Manager is the validation and persistence authority. Profiles live in the
existing Manager-owned SQLite Catalog database (``PLASMA_CATALOG_SQLITE_DB``,
schema v4 tables ``programming_profiles`` / ``programming_profile_revisions``),
apart from, and never mixed with, the Official Catalog authority.

Nothing here submits a Job, activates a Resource, changes an FPGA or touches a
DUT. A saved Profile is executable configuration only through the existing
path: a Batch freezes one exact revision; ``profile_v2.apply_profile`` turns it
into the effective Route the Bundle writer, Resource identity, PPU admission
and Provider already consume.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, Mapping

from plasma_opf import bundle_v3, profile_v2

from .customer_routes import is_customer
from .programming import ProgrammingError, serves

ACTOR = "control-station-profile-editor"
#: Site hardware adapters this release does not have. The installed Provider
#: capability contract (``hardware_callback: false``) admits no hardware
#: action, so these are UNSUPPORTED, never UNKNOWN or "planned".
HARDWARE_FEATURES = ("programmable_vdd", "programmable_vpp", "current_limit",
                     "voltage_current_measurement", "hardware_nrst", "boot_control",
                     "pin_matrix")
_CLIENT_KEYS = {"display_name", "base_route_id", "profile"}


def _repository_path() -> Path | None:
    configured = os.environ.get("PLASMA_CATALOG_SQLITE_DB", "").strip()
    return Path(configured) if configured else None


def _default_electrical(icpn: str) -> dict[str, Any] | None:
    """Resolve the electrical binding from a product row, never source files in v5."""
    from plasma_web.catalog_sqlite_selector import qualifications_for_icpn
    path = _repository_path()
    if path is None:
        # The Product never falls back to source/evidence resolution.
        return None
    # The Selector's verified connection: the whole Catalog is validated once
    # per database change, not decoded again for every Profile shown.
    matches = qualifications_for_icpn(str(path), icpn)
    if len(matches) != 1:
        return None
    selected = matches[0]["product_display"]["selected_profile"]
    if selected is None:
        return None
    baseline = selected["manufacturer_baseline"]
    return {"manufacturer_baseline_id": baseline["baseline_id"], "sha256": baseline["sha256"],
            "icpn": selected["icpn"], "operating_vdd_v": selected["device"]["operating_electrical"].get("vdd_v"),
            "programming": selected["programming"]["electrical"]}


class ProgrammingProfileService:
    def __init__(self, workflow: Any, *,
                 repository_path: Callable[[], Path | None] = _repository_path,
                 electrical: Callable[[str], dict[str, Any] | None] = _default_electrical) -> None:
        self.workflow = workflow
        self._repository_path = repository_path
        self._electrical = electrical

    # ------------------------------------------------------------- plumbing
    def _repo(self):
        from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository

        path = self._repository_path()
        if path is None or not path.is_file():
            raise ProgrammingError(503, "programming_profiles_unavailable",
                                   "the Manager SQLite Catalog database is not configured")
        return CatalogSqliteShadowRepository(path)

    def _call(self, action):
        from plasma_web.catalog_sqlite_repository import (
            ProgrammingProfileConflict, ProgrammingProfileNotFound)
        from plasma_web.device_catalog import DeviceCatalogIntegrityError

        try:
            return action()
        except ProgrammingProfileConflict as exc:
            raise ProgrammingError(409, "profile_revision_conflict",
                                   "the Profile changed since it was read; reload it") from exc
        except ProgrammingProfileNotFound as exc:
            raise ProgrammingError(404, "profile_not_found", str(exc)) from exc
        except DeviceCatalogIntegrityError as exc:
            raise ProgrammingError(422, "profile_store_refused", str(exc)) from exc

    def _routes(self, alias: str | None = None) -> dict[str, bundle_v3.ProgrammingRoute]:
        """Every Route, or only those a Batch on this PPU's class may resolve
        (a Mock Route never serves a Physical PPU and vice versa)."""
        from .bootstrap import PPU_CLASS_MOCK
        ppu_class = None if alias is None else self.workflow.ppu_class(alias)
        if alias is not None:
            routes = self.workflow.routes_for(mock=ppu_class == PPU_CLASS_MOCK)
        else:
            routes = self.workflow.routes()
        return {route.route_id: route for route in (
            *routes, *(route for route in self.workflow.customer_routes.valid()
                       if alias is None or serves(route, ppu_class)))}

    def _official_icpns(self, records: list[Mapping[str, Any]]) -> frozenset[str] | None:
        """Which stored Profiles' exact ICPNs are Official (None: unreadable)."""
        from plasma_web.catalog_sqlite_selector import official_icpns
        try:
            return official_icpns(str(self._repository_path()),
                                  [record["exact_icpn"] for record in records])
        except Exception:  # noqa: BLE001 - reported as UNAVAILABLE, never guessed
            return None

    def _electrical_once(self) -> Callable[[str], dict[str, Any] | None]:
        """One response resolves each exact ICPN once, whatever it shows."""
        found: dict[str, Any] = {}

        def electrical(icpn: str) -> dict[str, Any] | None:
            if icpn not in found:
                try:
                    found[icpn] = self._electrical(icpn)
                except Exception as exc:  # noqa: BLE001 - raised to every reader below
                    found[icpn] = exc
            if isinstance(found[icpn], Exception):
                raise found[icpn]
            return found[icpn]

        return electrical

    def _electrical_view(self, icpn: str, document: Mapping[str, Any] | None,
                         electrical: Callable[[str], dict[str, Any] | None]) -> dict[str, Any]:
        try:
            baseline = electrical(icpn)
            state = "RESOLVED" if baseline is not None else "NO_BASELINE"
        except Exception:  # noqa: BLE001
            baseline, state = None, "UNAVAILABLE"
        reference = (document or {}).get("electrical_evidence")
        return {
            # Manufacturer electrical specification: read-only IC Support facts.
            "manufacturer": {"state": state, **({} if baseline is None else baseline)},
            "reference": reference,
            # What the user asked for; only an external supply exists today.
            "requested": {"power_source": ((document or {}).get("hardware") or {})
                          .get("power_source", "external")},
            "site_hardware": {name: {"state": "UNSUPPORTED",
                                     "reason": "no Site hardware adapter in this release"}
                              for name in HARDWARE_FEATURES},
            "electrical_compatibility": "NOT_EVALUATED",
            "measurement": "NOT_MEASURED",
        }

    # ----------------------------------------------------------- validation
    def validate(self, route: bundle_v3.ProgrammingRoute, document: object,
                 electrical: Callable[[str], dict[str, Any] | None] | None = None,
                 ) -> tuple[profile_v2.Snapshot, bundle_v3.ProgrammingRoute]:
        """Validate a Profile against its base Route; the Manager is the authority."""
        try:
            snapshot = profile_v2.parse_profile_v2(document)
            effective = profile_v2.apply_profile(route, snapshot)
        except profile_v2.ProfileV2Error as exc:
            raise ProgrammingError(422, "profile_invalid", exc.code) from exc
        reference = snapshot.data.get("electrical_evidence")
        if reference is not None:
            try:
                baseline = (electrical or self._electrical)(route.icpn)
            except Exception as exc:  # noqa: BLE001
                raise ProgrammingError(422, "profile_invalid",
                                       "ELECTRICAL_EVIDENCE_UNRESOLVABLE") from exc
            if baseline is None:
                raise ProgrammingError(422, "profile_invalid", "ELECTRICAL_EVIDENCE_UNRESOLVABLE")
            if baseline["icpn"] != route.icpn:
                raise ProgrammingError(422, "profile_invalid", "ELECTRICAL_EVIDENCE_ICPN_MISMATCH")
            if (reference["manufacturer_baseline_id"] != baseline["manufacturer_baseline_id"]
                    or reference["sha256"] != baseline["sha256"]):
                raise ProgrammingError(422, "profile_invalid", "ELECTRICAL_EVIDENCE_MISMATCH")
        return snapshot, effective

    def _status(self, record: Mapping[str, Any],
                routes: Mapping[str, bundle_v3.ProgrammingRoute],
                catalog: frozenset[str] | None,
                electrical: Callable[[str], dict[str, Any] | None] | None = None,
                ) -> tuple[list[str], Any]:
        """Re-validate a stored Profile against today's Routes and Catalog.

        Nothing is changed or deleted: an inapplicable Profile is reported
        with its reasons and refused at Batch start."""
        errors: list[str] = []
        route = routes.get(record["base_route_id"])
        if route is None:
            errors.append("BASE_ROUTE_UNAVAILABLE")
        elif route.icpn != record["exact_icpn"]:
            errors.append("ICPN_MISMATCH")
        else:
            try:
                self.validate(route, record["snapshot_json"], electrical)
            except ProgrammingError as exc:
                errors.append(exc.message)
        if (catalog is not None and not is_customer(record["base_route_id"])
                and record["exact_icpn"].casefold() not in catalog):
            errors.append("ICPN_NOT_IN_ACTIVE_CATALOG")
        return errors, route

    def _view(self, record: Mapping[str, Any], routes, catalog, electrical) -> dict[str, Any]:
        errors, route = self._status(record, routes, catalog, electrical)
        document = profile_v2.parse_profile_v2(record["snapshot_json"]).data
        return {
            "kind": "user", "profile_id": record["profile_id"],
            "display_name": record["display_name"], "exact_icpn": record["exact_icpn"],
            "base_route_id": record["base_route_id"], "revision": record["revision"],
            "current_revision": record["current_revision"],
            "snapshot_sha256": record["snapshot_sha256"], "profile": document,
            "created_at": record["created_at"], "updated_at": record["updated_at"],
            "deleted_at": record["deleted_at"],
            "status": "VALID" if not errors else "INVALID", "errors": errors,
            "catalog": ("UNAVAILABLE" if catalog is None else
                        "PRESENT" if record["exact_icpn"].casefold() in catalog else "ABSENT"),
            "constraints": None if route is None else profile_v2.profile_constraints(route),
            "effective_programming": profile_v2.effective_programming(document),
            "electrical": self._electrical_view(record["exact_icpn"], document, electrical),
            # What makes it a Config; None: saved without, no Project can use it yet.
            "job": self.workflow.projects.job(record["profile_id"], record["revision"]),
        }

    def _view_one(self, record: Mapping[str, Any]) -> dict[str, Any]:
        return self._view(record, self._routes(), self._official_icpns([record]),
                          self._electrical_once())

    def _builtin(self, route: bundle_v3.ProgrammingRoute, electrical) -> dict[str, Any]:
        snapshot = profile_v2.builtin_profile(route)
        official = self.workflow.projects.official_view(route)
        return {"kind": "builtin", "profile_id": None, "display_name": f"Built-in · {route.route_id}",
                "exact_icpn": route.icpn, "base_route_id": route.route_id, "revision": None,
                "snapshot_sha256": snapshot.sha256, "profile": snapshot.data,
                "status": "VALID", "errors": [],
                "constraints": profile_v2.profile_constraints(route),
                "effective_programming": profile_v2.effective_programming(snapshot.data),
                "electrical": self._electrical_view(route.icpn, snapshot.data, electrical),
                # An Official Config, read-only; None: only a built-in Profile.
                "official": official and {"evidence": official["evidence"]},
                "job": official and official["job"]}

    # ------------------------------------------------------------------ API
    def list(self, icpn: str | None, alias: str | None = None) -> dict[str, Any]:
        if icpn is not None and (not icpn.strip() or len(icpn) > 96):
            raise ProgrammingError(400, "invalid_request", "icpn is invalid")
        routes = self._routes(alias)
        repo = self._repo()
        records = self._call(lambda: repo.programming_profiles(icpn))
        catalog = self._official_icpns(records)
        electrical = self._electrical_once()
        return {"ok": True, "icpn": icpn,
                "builtin": [self._builtin(route, electrical) for route in routes.values()
                            if icpn is None or route.icpn == icpn],
                "profiles": [self._view(record, routes, catalog, electrical) for record in records]}

    def get(self, profile_id: str, revision: int | None = None) -> dict[str, Any]:
        repo = self._repo()
        record = self._call(lambda: repo.programming_profile(profile_id, revision))
        view = self._view_one(record)
        view["revisions"] = self._call(lambda: repo.programming_profile_revisions(profile_id)) \
            if record["deleted_at"] is None else []
        return {"ok": True, "profile": view}

    def _client_body(self, body: object, *, update: bool) -> tuple[dict, bundle_v3.ProgrammingRoute]:
        allowed = _CLIENT_KEYS | ({"revision"} if update else set())
        if not isinstance(body, Mapping) or set(body) - {"job"} != allowed:
            raise ProgrammingError(400, "invalid_request",
                                   "a Profile save carries exactly " + ", ".join(sorted(allowed))
                                   + " and optionally job")
        route = self._routes().get(body["base_route_id"]) \
            if isinstance(body["base_route_id"], str) else None
        if route is None:
            raise ProgrammingError(422, "profile_invalid", "BASE_ROUTE_UNAVAILABLE")
        return dict(body), route

    def _saved(self, record: Mapping[str, Any], job: Mapping[str, Any] | None) -> dict[str, Any]:
        """The answer of a save; the Job settings follow the revision they belong to."""
        if job is not None:
            try:
                self.workflow.projects.save_job(record["profile_id"], record["revision"], job)
            except OSError as exc:
                raise ProgrammingError(500, "config_job_not_saved",
                                       f"revision {record['revision']} was saved without its Job "
                                       "settings; save it again") from exc
        return {"ok": True, "profile": self._view_one(record)}

    def create(self, body: object) -> dict[str, Any]:
        data, route = self._client_body(body, update=False)
        snapshot, effective = self.validate(route, data["profile"])
        job = self.workflow.projects.check_job(data["job"], effective) if "job" in data else None
        repo = self._repo()
        record = self._call(lambda: repo.create_programming_profile(
            exact_icpn=route.icpn, display_name=data["display_name"],
            base_route_id=route.route_id, snapshot_json=snapshot.canonical_json.decode("utf-8"),
            snapshot_sha256=snapshot.sha256, actor=ACTOR))
        return self._saved(record, job)

    def update(self, profile_id: str, body: object) -> dict[str, Any]:
        data, route = self._client_body(body, update=True)
        repo = self._repo()
        current = self._call(lambda: repo.programming_profile(profile_id))
        if route.icpn != current["exact_icpn"]:
            raise ProgrammingError(422, "profile_invalid", "ICPN_MISMATCH")
        snapshot, effective = self.validate(route, data["profile"])
        job = self.workflow.projects.check_job(data["job"], effective) if "job" in data else None
        record = self._call(lambda: repo.update_programming_profile(
            profile_id, expected_revision=data["revision"], display_name=data["display_name"],
            base_route_id=route.route_id, snapshot_json=snapshot.canonical_json.decode("utf-8"),
            snapshot_sha256=snapshot.sha256, actor=ACTOR))
        return self._saved(record, job)

    def delete(self, profile_id: str, revision: object) -> dict[str, Any]:
        if type(revision) is not int:
            raise ProgrammingError(400, "invalid_request",
                                   "delete names the revision it was shown (?revision=N)")
        repo = self._repo()
        self._call(lambda: repo.delete_programming_profile(
            profile_id, expected_revision=revision, actor=ACTOR))
        return {"ok": True, "profile_id": profile_id, "deleted": True}

    # ------------------------------------------------------------- Batch use
    def freeze(self, reference: object, *, icpn: object,
               target_finalization: object) -> dict[str, Any]:
        """The exact Profile revision one Batch runs, resolved once at start.

        The request names the Profile and the revision it was shown; anything
        else (a stale revision, an inapplicable Profile, a Completion Policy
        the Profile does not permit) is refused before the Batch exists.
        """
        if (not isinstance(reference, Mapping)
                or not {"profile_id", "revision"} <= set(reference)
                or set(reference) - {"profile_id", "revision", "snapshot_sha256"}
                or type(reference["revision"]) is not int):
            raise ProgrammingError(400, "invalid_request",
                                   "profile names profile_id and revision (and optionally "
                                   "snapshot_sha256)")
        repo = self._repo()
        record = self._call(lambda: repo.programming_profile(reference["profile_id"]))
        if record["revision"] != reference["revision"] or (
                "snapshot_sha256" in reference
                and reference["snapshot_sha256"] != record["snapshot_sha256"]):
            raise ProgrammingError(409, "profile_revision_conflict",
                                   "the selected Profile revision is no longer current; "
                                   "reload it before starting")
        if record["exact_icpn"] != icpn:
            raise ProgrammingError(422, "profile_icpn_mismatch",
                                   "the Profile is for another exact ICPN")
        errors, _route = self._status(record, self._routes(), None)
        if errors:
            raise ProgrammingError(422, "profile_invalid", ",".join(errors))
        document = profile_v2.parse_profile_v2(record["snapshot_json"]).data
        if target_finalization not in document["completion"]["permitted"]:
            raise ProgrammingError(422, "finalization_not_permitted",
                                   "the Profile does not permit this Completion Policy")
        return {"profile_id": record["profile_id"], "revision": record["revision"],
                "display_name": record["display_name"],
                "base_route_id": record["base_route_id"],
                "snapshot_sha256": record["snapshot_sha256"], "snapshot": document}


def frozen_snapshot(frozen: object) -> profile_v2.Snapshot:
    """The Snapshot of a Batch-frozen Profile, re-verified (never trusted)."""
    if (not isinstance(frozen, Mapping) or set(frozen) != {
            "profile_id", "revision", "display_name", "base_route_id",
            "snapshot_sha256", "snapshot"}):
        raise ProgrammingError(400, "invalid_request", "profile is not a frozen Profile")
    try:
        snapshot = profile_v2.parse_profile_v2(frozen["snapshot"])
    except profile_v2.ProfileV2Error as exc:
        raise ProgrammingError(422, "profile_invalid", exc.code) from exc
    if snapshot.sha256 != frozen["snapshot_sha256"]:
        raise ProgrammingError(422, "profile_invalid", "PROFILE_SNAPSHOT_CHANGED")
    return snapshot
