"""Official Configs, Project files and Quick Programming (#2052, P3).

* A **Config** is a Programming Profile revision plus its Job settings: FPGA
  Image, operations, Completion Policy and Job Retry. It holds no firmware.
* An **Official Config** comes with the release (``official/`` beside the official
  Routes) and is read-only. It names one exact Route and one exact FPGA Image.
* A **Project** is a Config and one firmware, frozen. Its ID is the SHA-256 of
  its own document, which names the SHA-256 of its Bundle, so a changed file is
  never the same Project.
* **Quick Programming** is an Official Config and one firmware for one Batch.

All of them end in the one Batch request that exists: a Bundle v3 with its frozen
Route and Profile. Nothing here talks to a PPU, and nothing here is a second way
to run a Job.
"""
from __future__ import annotations

import base64
import json
import re
import threading
import zlib
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from plasma_opf import bundle_v3, profile_v2

from . import programmer_identity
from .customer_routes import QUALIFICATION, CustomerRouteError, is_customer, parse_frozen
from .fpga_images import FpgaImage, FpgaImageError, FpgaImages
from .programming import ProgrammingError, _strict_base64
from .registry import write_state

OFFICIAL_DIRECTORY = "official"
OFFICIAL_SCHEMA = "plasma.opf.official-config.v1"
PROJECT_SCHEMA = "plasma.manager.programming-project.v1"
JOB_DIRECTORY, PROJECT_DIRECTORY = "programming-config-jobs", "programming-projects"
JOB_KEYS = {"fpga_package_sha256", "operations", "target_finalization", "retry_limit"}
MAX_RETRY_LIMIT = 5
MAX_PROJECTS = 500
MAX_PROJECT_BYTES = 256 * 1024
NAME = re.compile(r"[^\x00-\x1f\x7f]{1,128}")
#: How a Batch names what it runs, instead of a Route, Profile and Bundle.
SELECT_KEYS = frozenset({"project_id", "quick"})
#: What the request may still say beside it.
_START_KEYS = {"start_id", "targets", "repeat", "replace_ic_before_next_cycle", "stop_policy",
               "work_order", "truncation_approval"}


def _refuse(status: int, code: str, message: str) -> ProgrammingError:
    return ProgrammingError(status, code, message + "; nothing was started")


def _sha256(document: Any) -> str:
    return bundle_v3.sha256_hex(bundle_v3.canonical_json(document))


class ProjectService:
    def __init__(self, workflow: Any, state_path: Path | None) -> None:
        self.workflow = workflow
        self._state = state_path
        self._lock = threading.Lock()
        self.images = FpgaImages(state_path, self._official_images)

    def _routes_root(self) -> Path:
        try:
            return self.workflow._routes_dir()
        except bundle_v3.BundleBuildError as exc:
            raise ProgrammingError(503, "programming_routes_unavailable",
                                   f"Programming Routes are unavailable: {exc}") from exc

    # ------------------------------------------------------------ official Configs
    def _official_documents(self) -> list[tuple[dict[str, Any], Path | None]]:
        """Every Official Config of the release with the file of its Image."""
        root = self._routes_root() / OFFICIAL_DIRECTORY
        found = []
        for path in sorted(root.glob("*.json")):
            try:
                document = bundle_v3.read_route_document(path)
                image = document["fpga_image"]
                if (set(document) != {"schema", "icpn", "route_id", "route_sha256", "fpga_image",
                                      "job", "evidence"} or document["schema"] != OFFICIAL_SCHEMA
                        or image is not None and (set(image) != {"file", "fpga_package_sha256"}
                                                  or Path(image["file"]).name != image["file"])):
                    raise ValueError("fields")
            except (bundle_v3.BundleBuildError, KeyError, TypeError, ValueError) as exc:
                raise ProgrammingError(503, "official_config_damaged",
                                       f"the Official Config {path.stem} of this release is "
                                       "damaged") from exc
            found.append((document, None if image is None else root / image["file"]))
        return found

    def _official_images(self) -> dict[str, Path]:
        try:
            documents = self._official_documents()
        except ProgrammingError:
            return {}  # reported by whoever asks for the Config itself
        return {doc["fpga_image"]["fpga_package_sha256"]: path
                for doc, path in documents if path is not None}

    def _official_route(self, route_id: str) -> tuple[bundle_v3.ProgrammingRoute, str]:
        """An official Route and the SHA-256 of its document."""
        for path in sorted(self._routes_root().glob("*.json")):
            try:
                document = bundle_v3.read_route_document(path)
                if document.get("route_id") == route_id:
                    return bundle_v3.admit_route(document), _sha256(document)
            except (bundle_v3.BundleBuildError, AttributeError):
                continue
        raise _refuse(409, "project_route_unavailable",
                      f"the official Programming Route {route_id} is not in this release")

    def official(self, icpn: str, *, mock: bool) -> dict[str, Any]:
        """The one Official Config of this exact IC for this class of PPU."""
        found = []
        for document, _path in self._official_documents():
            if document["icpn"] != icpn:
                continue
            route, route_sha = self._official_route(document["route_id"])
            if (route.target["platform"] == "mock") != mock:
                continue
            if route.icpn != icpn or route_sha != document["route_sha256"]:
                raise _refuse(409, "official_config_changed",
                              "the Official Config does not name the installed Programming Route")
            image = document["fpga_image"]
            found.append({"route_id": route.route_id, "route_sha256": route_sha,
                          "evidence": document["evidence"], "job": self.check_job({
                              **document["job"], "fpga_package_sha256":
                                  image and image["fpga_package_sha256"]}, route)})
        if len(found) != 1:
            raise _refuse(422, "official_config_not_found" if not found
                          else "official_config_ambiguous",
                          f"{'no' if not found else 'more than one'} Official Config for {icpn}")
        return found[0]

    def official_view(self, route: bundle_v3.ProgrammingRoute) -> dict[str, Any] | None:
        """The Official Config that is this very Route, or None."""
        try:
            config = self.official(route.icpn, mock=route.target["platform"] == "mock")
        except ProgrammingError:
            return None
        return config if config["route_id"] == route.route_id else None

    # ------------------------------------------------------ Job settings of a Config
    def check_job(self, job: object, route: bundle_v3.ProgrammingRoute) -> dict[str, Any]:
        """The Job settings of a Config for its effective Route."""
        def need(condition: object, message: str) -> None:
            if not condition:
                raise ProgrammingError(422, "config_job_invalid", message)
        need(isinstance(job, Mapping) and set(job) == JOB_KEYS,
             "job carries exactly " + ", ".join(sorted(JOB_KEYS)))
        try:
            operations = bundle_v3.normalize_operations(job["operations"])
        except bundle_v3.BundleBuildError as exc:
            raise ProgrammingError(422, "config_job_invalid", str(exc)) from exc
        need(set(operations) <= set(route.capabilities["operations"])
             and bundle_v3.operations_take_image(operations),
             "the operations are not in the Profile, or use no firmware")
        need(job["target_finalization"] in (route.completion_permitted
                                            or (profile_v2.DEFAULT_FINALIZATION,)),
             "the Profile does not permit this Completion Policy")
        retry = job["retry_limit"]
        need(type(retry) is int and 0 <= retry <= MAX_RETRY_LIMIT,
             f"retry_limit must be an integer from 0 to {MAX_RETRY_LIMIT}")
        if job["fpga_package_sha256"] is not None:
            self._image(job["fpga_package_sha256"], route)
        return {"fpga_package_sha256": job["fpga_package_sha256"], "operations": operations,
                "target_finalization": job["target_finalization"], "retry_limit": retry}

    def _image(self, sha256: object, route: bundle_v3.ProgrammingRoute) -> FpgaImage:
        try:
            image = self.images.get(sha256)
        except FpgaImageError as exc:
            raise ProgrammingError(422, "fpga_image_unavailable", str(exc)) from exc
        if route.target["platform"] == "mock" or not image.fits(route):
            raise ProgrammingError(422, "fpga_image_incompatible",
                                   "the FPGA Image is for another board or SWD engine ABI than "
                                   "the Programming Route")
        return image

    def _directory(self, name: str) -> Path:
        if self._state is None:
            raise ProgrammingError(503, "projects_unavailable",
                                   "this Manager keeps no state on disk")
        return self._state.with_name(name)

    def save_job(self, profile_id: str, revision: int, job: Mapping[str, Any]) -> None:
        """One file for one Profile revision; a revision never changes."""
        path = self._directory(JOB_DIRECTORY) / f"{profile_id}-{revision}.json"
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_state(path, bundle_v3.canonical_json(dict(job)), private=True, replace=False)

    def job(self, profile_id: str, revision: int) -> dict[str, Any] | None:
        """None: saved without Job settings (an older Profile), or not readable."""
        if self._state is None:
            return None
        try:
            job = json.loads((self._directory(JOB_DIRECTORY)
                              / f"{profile_id}-{revision}.json").read_bytes())
        except (OSError, ValueError, RecursionError):
            return None
        return job if isinstance(job, dict) and set(job) == JOB_KEYS else None

    # ------------------------------------------------------------------ Projects
    def _build(self, route: bundle_v3.ProgrammingRoute, job: Mapping[str, Any], image: bytes,
               filename: object) -> tuple[bundle_v3.ProgrammingBundle, FpgaImage | None]:
        """The Bundle of a Config and one firmware, with exactly its FPGA Image."""
        fpga = None
        if job["fpga_package_sha256"] is not None:
            fpga = self._image(job["fpga_package_sha256"], route)
        elif route.target["platform"] != "mock":
            raise _refuse(422, "fpga_image_required",
                          "this Config names no FPGA Image; choose one and save it")
        try:
            built = bundle_v3.build_user_image_bundle(
                route, image, filename=filename,
                fpga=fpga and fpga.package, fpga_members=fpga and fpga.members)
        except bundle_v3.BundleBuildError as exc:
            raise ProgrammingError(422, "bundle_incompatible", str(exc)) from exc
        return built, fpga

    @staticmethod
    def _programmer(route: bundle_v3.ProgrammingRoute) -> dict[str, Any] | None:
        component = programmer_identity.component_of(route)
        return None if component is None else {
            "component": component, **programmer_identity.TRUSTED[component][0]}

    @staticmethod
    def _firmware(body: Mapping[str, Any]) -> bytes:
        image = _strict_base64(body["image_base64"])
        if not 0 < len(image) <= bundle_v3.MAX_IMAGE_BYTES:
            raise ProgrammingError(413, "image_too_large",
                                   "the firmware exceeds the Console upload limit")
        return image

    def _route(self, route_id: str, expected: str | None = None,
               ) -> tuple[bundle_v3.ProgrammingRoute, str, dict[str, Any]]:
        """(Route, SHA-256, request keys). ``expected``: no other content will do."""
        if is_customer(route_id):
            try:
                frozen = self.workflow.customer_routes.freeze(route_id)
                route, sha256 = parse_frozen(frozen), frozen["route_sha256"]
            except (CustomerRouteError, bundle_v3.BundleBuildError) as exc:
                raise _refuse(409, "project_route_unavailable",
                              f"the customer Programming Route {route_id}: {exc}") from exc
            keys = {"customer_route": frozen}
        else:
            route, sha256 = self._official_route(route_id)
            keys = {"route_id": route_id}
        if expected not in (None, sha256):
            raise _refuse(409, "project_route_changed",
                          f"the Programming Route {route_id} is not the one of this Project")
        return route, sha256, keys

    def save(self, body: object) -> dict[str, Any]:
        """Freeze a Config and one firmware, after every check a START makes offline."""
        if (not isinstance(body, Mapping)
                or set(body) != {"name", "icpn", "config", "image_base64", "image_filename"}
                or type(body["name"]) is not str or NAME.fullmatch(body["name"].strip()) is None
                or type(body["icpn"]) is not str or type(body["image_filename"]) is not str
                or not isinstance(body["config"], Mapping)
                or set(body["config"]) not in ({"official"}, {"profile_id", "revision"})):
            raise ProgrammingError(400, "invalid_request",
                                   "a Project carries name, icpn, image_base64, image_filename and "
                                   'config: {"official": "physical" | "mock"} or '
                                   "{profile_id, revision}")
        icpn, config, firmware = body["icpn"], body["config"], self._firmware(body)
        if "official" in config:
            if config["official"] not in ("physical", "mock"):
                raise ProgrammingError(400, "invalid_request", "official is physical or mock")
            official = self.official(icpn, mock=config["official"] == "mock")
            profile, job, base = None, official["job"], official["route_id"]
            named = {"kind": "official", "route_id": base, "evidence": official["evidence"]}
        else:
            profile = self.workflow.profiles.freeze(
                config, icpn=icpn, target_finalization=profile_v2.DEFAULT_FINALIZATION)
            job, base = self.job(profile["profile_id"], profile["revision"]), profile["base_route_id"]
            named = {"kind": "customer", **{key: profile[key] for key in (
                "profile_id", "revision", "display_name")}}
            if job is None:
                raise ProgrammingError(422, "config_incomplete",
                                       "this Config has no Job settings (FPGA Image, operations, "
                                       "Completion Policy, Job Retry); save it with them first")
        route, route_sha, _keys = self._route(base)
        effective = route
        if profile is not None:
            from .programming_profiles import frozen_snapshot
            effective = profile_v2.apply_profile(route, frozen_snapshot(profile))
        job = self.check_job(job, effective)
        built, fpga = self._build(effective, job, firmware, body["image_filename"])
        document = {
            "schema": PROJECT_SCHEMA, "name": body["name"].strip(),
            "created_at": datetime.now(timezone.utc).isoformat(), "icpn": icpn,
            "config": named,
            # An unchanged Official Config keeps its evidence; a customer's never has one.
            "qualification": (QUALIFICATION if profile is not None or is_customer(base)
                              else "OFFICIAL"),
            "route": {"route_id": base, "route_sha256": route_sha}, "profile": profile,
            "job": job, "fpga_image": fpga and fpga.summary(),
            "programmer": self._programmer(route),
            "firmware": {"filename": built.image_filename, "sha256": built.image_sha256,
                         "size": built.image_size},
            "bundle": {"sha256": built.archive_sha256, "size": len(built.archive),
                       "resource_set_sha256": built.resource_set_sha256}}
        request, _provenance = self._request(document, built.archive)
        # What a START would refuse without a PPU is refused here, by the same code.
        self.workflow._prepare_parsed({}, self.workflow._parse_request({
            **{key: value for key, value in request.items() if key != "retry_limit"},
            "site_id": 1}), None, mock=route.target["platform"] == "mock")
        raw = bundle_v3.canonical_json(document)
        project_id = bundle_v3.sha256_hex(raw)
        refusal = self.workflow.storage_refusal()
        if refusal is not None:
            raise ProgrammingError(507, "production_log_storage_unavailable", refusal)
        try:
            self._write(project_id, raw, built.archive)
        except OSError as exc:
            raise ProgrammingError(500, "project_not_saved",
                                   f"the Project was not saved: {type(exc).__name__}") from exc
        return {"ok": True, "project": self._view(project_id, document)}

    def _write(self, project_id: str, raw: bytes, archive: bytes) -> None:
        root = self._directory(PROJECT_DIRECTORY)
        with self._lock:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            kept = {path.stem for path in root.glob("*.json")}
            if len(kept) >= MAX_PROJECTS:
                raise ProgrammingError(409, "project_limit",
                                       f"this Controller keeps at most {MAX_PROJECTS} Projects; "
                                       "delete one first")
            for path in root.glob("*.bundle"):  # left by a power cut: no document names it
                if path.stem not in kept:
                    with suppress(OSError):
                        path.unlink()
            # The document comes last: a Project exists only when it is complete.
            write_state(root / f"{project_id}.bundle", zlib.compress(archive), private=True)
            write_state(root / f"{project_id}.json", raw, private=True)

    @staticmethod
    def _view(project_id: str, document: Mapping[str, Any]) -> dict[str, Any]:
        return {"project_id": project_id, "status": "SAVED",
                **{key: value for key, value in document.items() if key != "schema"}}

    def _load(self, project_id: object) -> dict[str, Any]:
        if type(project_id) is not str or bundle_v3.HEX64.fullmatch(project_id) is None:
            raise ProgrammingError(400, "invalid_request", "project_id is invalid")
        path = self._directory(PROJECT_DIRECTORY) / f"{project_id}.json"
        try:
            with path.open("rb") as stream:
                raw = stream.read(MAX_PROJECT_BYTES + 1)
        except FileNotFoundError as exc:
            raise _refuse(404, "project_not_found", "no such Project") from exc
        except OSError as exc:
            raise _refuse(503, "project_unreadable", "the Project cannot be read") from exc
        if bundle_v3.sha256_hex(raw) != project_id:
            raise _refuse(409, "project_changed", "the Project file is not the one that was saved")
        document = json.loads(raw)
        if document.get("schema") != PROJECT_SCHEMA:
            raise _refuse(409, "project_schema_unsupported",
                          "the Project was saved by another version of PLASMA")
        return document

    def get(self, project_id: object) -> dict[str, Any]:
        return {"ok": True, "project": self._view(project_id, self._load(project_id))}

    def list(self) -> dict[str, Any]:
        """Newest first. A damaged one is named and disables only itself."""
        found = []
        for path in self._directory(PROJECT_DIRECTORY).glob("*.json"):
            try:
                found.append(self._view(path.stem, self._load(path.stem)))
            except ProgrammingError as exc:
                found.append({"project_id": path.stem, "status": "INVALID", "reason": exc.code})
        found.sort(key=lambda item: item.get("created_at", ""), reverse=True)
        return {"ok": True, "projects": found}

    def delete(self, project_id: object) -> dict[str, Any]:
        """A Batch that runs it, and every record of it, keep what they need."""
        if type(project_id) is not str or bundle_v3.HEX64.fullmatch(project_id) is None:
            raise ProgrammingError(400, "invalid_request", "project_id is invalid")
        root = self._directory(PROJECT_DIRECTORY)
        with self._lock:
            try:
                (root / f"{project_id}.json").unlink()
            except FileNotFoundError as exc:
                raise ProgrammingError(404, "project_not_found", "no such Project") from exc
            except OSError as exc:
                raise ProgrammingError(500, "project_not_deleted",
                                       "the Project could not be deleted") from exc
            with suppress(OSError):
                (root / f"{project_id}.bundle").unlink()
        return {"ok": True, "project_id": project_id, "deleted": True}

    def _archive(self, project_id: str, document: Mapping[str, Any]) -> bytes:
        path = self._directory(PROJECT_DIRECTORY) / f"{project_id}.bundle"
        size = document["bundle"]["size"]
        try:
            unpack = zlib.decompressobj()
            archive = unpack.decompress(path.read_bytes(), size + 1)
        except (OSError, zlib.error) as exc:
            raise _refuse(409, "project_bundle_unreadable",
                          "the Bundle of this Project cannot be read") from exc
        if bundle_v3.sha256_hex(archive) != document["bundle"]["sha256"]:
            raise _refuse(409, "project_changed", "the Bundle is not the one that was saved")
        return archive

    # -------------------------------------------------------------------- START
    def _request(self, document: Mapping[str, Any],
                 archive: bytes) -> tuple[dict[str, Any], dict[str, Any]]:
        """(the Batch request this Project is, what the record of the Batch keeps)."""
        route, _sha, keys = self._route(document["route"]["route_id"],
                                        document["route"]["route_sha256"])
        programmer = document["programmer"]
        if programmer is not None and {k: v for k, v in programmer.items() if k != "component"} \
                not in programmer_identity.TRUSTED.get(programmer["component"], ()):
            raise _refuse(409, "project_programmer_not_released",
                          "the programming engine of this Project is not one that this "
                          "Controller release trusts")
        job = document["job"]
        request = {"icpn": document["icpn"], "operations": job["operations"],
                   "target_finalization": job["target_finalization"],
                   "retry_limit": job["retry_limit"],
                   "bundle_base64": base64.b64encode(archive).decode(), **keys,
                   **({} if document["profile"] is None else {"profile": document["profile"]}),
                   **({} if programmer is None else {"programmer": programmer})}
        return request, {key: document[key] for key in (
            "config", "qualification", "route", "fpga_image", "programmer", "firmware", "bundle")}

    def select(self, body: Mapping[str, Any], mock: Callable[[], bool],
               ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """(request without the selection, what it stands for, what is recorded).

        The request may not repeat anything the Project or the Official Config
        decides: there is one authority for each value.
        """
        if "project_id" in body:
            allowed = _START_KEYS | {"project_id"}
        else:
            allowed = _START_KEYS | {"quick", "icpn", "image_base64", "image_filename"}
        extra = sorted(set(body) - allowed)
        if extra or "quick" in body and (body["quick"] is not True or not {
                "icpn", "image_base64", "image_filename"} <= set(body)
                or type(body["icpn"]) is not str or type(body["image_filename"]) is not str):
            raise ProgrammingError(400, "invalid_request",
                                   "a Project start names only project_id, Quick Programming only "
                                   "quick: true, icpn, image_base64 and image_filename, each with "
                                   "targets, start_id and the repeat and stop policy"
                                   + (f"; not allowed: {', '.join(extra)}" if extra else ""))
        rest = {key: body[key] for key in body if key in _START_KEYS}
        if "project_id" in body:
            document = self._load(body["project_id"])
            request, record = self._request(document, self._archive(body["project_id"], document))
            return rest, request, {"project": {
                "project_id": body["project_id"], "name": document["name"], **record}}
        firmware = self._firmware(body)
        config = self.official(body["icpn"], mock=mock())
        route, route_sha, _keys = self._route(config["route_id"], config["route_sha256"])
        built, fpga = self._build(route, config["job"], firmware, body["image_filename"])
        document = {
            "icpn": body["icpn"], "config": {"kind": "official", "route_id": route.route_id,
                                             "evidence": config["evidence"]},
            "qualification": "OFFICIAL", "profile": None, "job": config["job"],
            "route": {"route_id": route.route_id, "route_sha256": route_sha},
            "fpga_image": fpga and fpga.summary(), "programmer": self._programmer(route),
            "firmware": {"filename": built.image_filename, "sha256": built.image_sha256,
                         "size": built.image_size},
            "bundle": {"sha256": built.archive_sha256, "size": len(built.archive),
                       "resource_set_sha256": built.resource_set_sha256}}
        request, record = self._request(document, built.archive)
        return rest, request, {"quick_programming": record}
