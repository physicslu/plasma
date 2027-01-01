"""Official Configs, Project files and Quick Programming (#2052, P3).

* A **Config** is a Programming Profile revision plus its Job settings: FPGA
  Image, operations, Completion Policy and Job Retry. It holds no firmware.
* An **Official Config** comes with the release (``official/`` beside the official
  Routes) and is read-only. It names one exact Route and one exact FPGA Image.
* A **Project** is a Config and one firmware, frozen in one file that the user
  keeps: the members of its Bundle v3 and ``project.json``. The Controller keeps
  no Project. A file can come from anywhere, so nothing it says is believed:
  every part is proven against this Controller, or derived again.
* **Quick Programming** is an Official Config and one firmware for one Batch.

All of them end in the one Batch request that exists: a Bundle v3 with its frozen
Route and Profile. Nothing here talks to a PPU, and nothing here is a second way
to run a Job.
"""
from __future__ import annotations

import base64
import io
import json
import re
import stat
import zipfile
import zlib
from pathlib import Path
from typing import Any, Callable, Mapping

from plasma_opf import bundle_v3, profile_v2

from . import fpga_images, programmer_identity, programmer_packages
from .customer_routes import QUALIFICATION, CustomerRouteError, is_customer, parse_frozen
from .fpga_images import FpgaImage, FpgaImageError, FpgaImages
from .programmer_packages import ProgrammerPackageError, ProgrammerPackages
from .programming import ProgrammingError, _strict_base64, check_job_timeout
from .registry import write_state

OFFICIAL_DIRECTORY = "official"
OFFICIAL_SCHEMA = "plasma.opf.official-config.v1"
PROJECT_SCHEMA = "plasma.opf.project.v1"
PROJECT_MEMBER = "project.json"
PROJECT_KEYS = {"schema", "icpn", "route", "profile", "job", "programmer", "bundle_sha256"}
JOB_DIRECTORY = "programming-config-jobs"
JOB_KEYS = {"fpga_package_sha256", "operations", "target_finalization", "retry_limit"}
#: Absent in a Config or Project from before #2052 V1.9: the default.
JOB_OPTIONAL = {"job_timeout_s"}
MAX_RETRY_LIMIT = 5
MAX_DOCUMENT_BYTES = 256 * 1024
#: The limit of one Bundle, plus the document. The number of files is the user's.
MAX_PROJECT_BYTES = bundle_v3.MAX_BUNDLE_ARCHIVE_BYTES + MAX_DOCUMENT_BYTES
NAME = re.compile(r"[^\x00-\x1f\x7f]{1,128}")
#: How a Batch names what it runs, instead of a Route, Profile and Bundle.
SELECT_KEYS = frozenset({"project_base64", "quick"})
#: What the request may still say beside it.
_START_KEYS = {"start_id", "targets", "repeat", "replace_ic_before_next_cycle", "stop_policy",
               "work_order", "truncation_approval"}


def _refuse(status: int, code: str, message: str) -> ProgrammingError:
    return ProgrammingError(status, code, message + "; nothing was started")


def _sha256(document: Any) -> str:
    return bundle_v3.sha256_hex(bundle_v3.canonical_json(document))


def write_project(document: Mapping[str, Any], archive: bytes) -> bytes:
    """One file: the members of the Bundle v3 and ``project.json``, compressed."""
    buffer = io.BytesIO()
    with (zipfile.ZipFile(io.BytesIO(archive)) as bundle,
          zipfile.ZipFile(buffer, "x", zipfile.ZIP_DEFLATED) as target):
        for name, raw in [(PROJECT_MEMBER, bundle_v3.canonical_json(document)),
                          *((name, bundle.read(name)) for name in bundle.namelist())]:
            entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.create_system, entry.compress_type = 3, zipfile.ZIP_DEFLATED
            entry.external_attr = (stat.S_IFREG | 0o644) << 16
            target.writestr(entry, raw)
    return buffer.getvalue()


def read_project(raw: bytes) -> tuple[dict[str, Any], bytes]:
    """(document, exact Bundle v3) of a Project file. Proves only that the two
    belong together; ``ProjectService`` proves everything they say."""
    def need(condition: object) -> None:
        if not condition:
            raise _refuse(422, "project_file_invalid", "this is not a complete Project file")
    if not 0 < len(raw) <= MAX_PROJECT_BYTES:
        raise _refuse(413, "project_too_large", "the Project file exceeds the limit of one Bundle")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as source:
            infos = source.infolist()
            names = {item.filename for item in infos}
            if programmer_packages.PACKAGE_MEMBER in names:
                raise _refuse(409, "project_is_an_export",
                              "this file is an exported Project; import it first")
            # Bounded before any member is read (a deflated member may expand).
            need(len(names) == len(infos) <= 65 and PROJECT_MEMBER in names
                 and source.getinfo(PROJECT_MEMBER).file_size <= MAX_DOCUMENT_BYTES
                 and sum(item.file_size for item in infos) <= MAX_PROJECT_BYTES
                 and {item.compress_type for item in infos} <= {
                     zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})
            members = {name: source.read(name) for name in names}
        written = members.pop(PROJECT_MEMBER)
        document = json.loads(written)
        need(isinstance(document, dict))
        if document.get("schema") != PROJECT_SCHEMA:
            raise _refuse(409, "project_schema_unsupported",
                          "the Project was saved by another version of PLASMA")
        need(set(document) == PROJECT_KEYS and bundle_v3.canonical_json(document) == written)
        archive = bundle_v3.canonical_zip(members)
    except ProgrammingError:
        raise
    except (zipfile.BadZipFile, zlib.error, EOFError, KeyError, TypeError, ValueError, OSError,
            RuntimeError, RecursionError, NotImplementedError) as exc:
        raise _refuse(422, "project_file_invalid", "this is not a complete Project file") from exc
    if bundle_v3.sha256_hex(archive) != document["bundle_sha256"]:
        raise _refuse(409, "project_changed", "the Bundle in the file is not the one that was saved")
    return document, archive


class ProjectService:
    def __init__(self, workflow: Any, state_path: Path | None) -> None:
        self.workflow = workflow
        self._state = state_path
        self.images = FpgaImages(state_path, self._official_images)
        self.packages = ProgrammerPackages(state_path)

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
    def check_job(self, job: object, route: bundle_v3.ProgrammingRoute,
                  own: FpgaImage | None = None) -> dict[str, Any]:
        """The Job settings of a Config for its effective Route. ``own``: the
        Image inside a Project, which this Controller need not have."""
        def need(condition: object, message: str) -> None:
            if not condition:
                raise ProgrammingError(422, "config_job_invalid", message)
        need(isinstance(job, Mapping) and JOB_KEYS <= set(job) <= JOB_KEYS | JOB_OPTIONAL,
             "job carries " + ", ".join(sorted(JOB_KEYS)) + " and optionally job_timeout_s")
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
        timeout = check_job_timeout(job.get("job_timeout_s", profile_v2.JOB_TIMEOUT_S))
        if job["fpga_package_sha256"] is not None:
            self._image(job["fpga_package_sha256"], route, own)
        return {"fpga_package_sha256": job["fpga_package_sha256"], "operations": operations,
                "target_finalization": job["target_finalization"], "retry_limit": retry,
                "job_timeout_s": timeout}

    def _image(self, sha256: object, route: bundle_v3.ProgrammingRoute,
               own: FpgaImage | None = None) -> FpgaImage:
        try:
            image = own if own is not None and own.sha256 == sha256 else self.images.get(sha256)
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
        return job if isinstance(job, dict) and JOB_KEYS <= set(job) <= (
            JOB_KEYS | JOB_OPTIONAL) else None

    # ------------------------------------------------------------------ Projects
    def _build(self, route: bundle_v3.ProgrammingRoute, job: Mapping[str, Any], image: bytes,
               filename: object, own: FpgaImage | None = None) -> bundle_v3.ProgrammingBundle:
        """The Bundle of a Config and one firmware, with exactly its FPGA Image."""
        fpga = None
        if job["fpga_package_sha256"] is not None:
            fpga = self._image(job["fpga_package_sha256"], route, own)
        elif route.target["platform"] != "mock":
            raise _refuse(422, "fpga_image_required",
                          "this Config names no FPGA Image; choose one and save it")
        try:
            built = bundle_v3.build_user_image_bundle(
                route, image, filename=filename,
                fpga=fpga and fpga.package, fpga_members=fpga and fpga.members)
        except bundle_v3.BundleBuildError as exc:
            raise ProgrammingError(422, "bundle_incompatible", str(exc)) from exc
        return built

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
        """The file of a Config and one firmware, after every check a START makes
        offline. Nothing is kept here: the user saves the file."""
        kinds = ({"official"}, {"profile_id", "revision"}, {"project_base64"})
        if (not isinstance(body, Mapping)
                or set(body) != {"icpn", "config", "image_base64", "image_filename"}
                or type(body["icpn"]) is not str or type(body["image_filename"]) is not str
                or not isinstance(body["config"], Mapping) or set(body["config"]) not in kinds):
            raise ProgrammingError(400, "invalid_request",
                                   "a Project carries icpn, image_base64, image_filename and "
                                   'config: {"official": "physical" | "mock"}, '
                                   "{profile_id, revision} or {project_base64}")
        icpn, config, firmware, own = body["icpn"], body["config"], self._firmware(body), None
        if "official" in config:
            if config["official"] not in ("physical", "mock"):
                raise ProgrammingError(400, "invalid_request", "official is physical or mock")
            official = self.official(icpn, mock=config["official"] == "mock")
            profile, job, base = None, official["job"], official["route_id"]
        elif "project_base64" in config:
            # The same frozen Config with another firmware.
            document, archive = read_project(_strict_base64(config["project_base64"], "project"))
            self._prove(document, archive)
            if document["icpn"] != icpn:
                raise ProgrammingError(422, "project_ic_mismatch", "the Project is for another IC")
            profile, job, base = document["profile"], document["job"], document["route"]["route_id"]
            own = self._image_of(document, archive)
        else:
            profile = self.workflow.profiles.freeze(
                config, icpn=icpn, target_finalization=profile_v2.DEFAULT_FINALIZATION)
            job, base = self.job(profile["profile_id"], profile["revision"]), profile["base_route_id"]
            if job is None:
                raise ProgrammingError(422, "config_incomplete",
                                       "this Config has no Job settings (FPGA Image, operations, "
                                       "Completion Policy, Job Retry); save it with them first")
        route, route_sha, _keys = self._route(base)
        effective = self._effective(route, profile)
        built = self._build(effective, self.check_job(job, effective, own), firmware,
                            body["image_filename"], own)
        document = self._document(route, route_sha, profile, job, built)
        _request, view = self._prove(document, built.archive)
        return {"ok": True, "project": view, "project_base64": base64.b64encode(
            write_project(document, built.archive)).decode()}

    def open(self, body: object) -> dict[str, Any]:
        """What this file is, proven as for a START. Touches no PPU, keeps nothing."""
        if not isinstance(body, Mapping) or set(body) != {"project_base64"}:
            raise ProgrammingError(400, "invalid_request", "open carries exactly project_base64")
        return {"ok": True, "project": self._prove(*read_project(
            _strict_base64(body["project_base64"], "project")))[1]}

    def export(self, body: object) -> dict[str, Any]:
        """A Project, unchanged, with what another Controller may lack: the Package
        of its Programmer and its customer Route."""
        if not isinstance(body, Mapping) or set(body) != {"project_base64"}:
            raise ProgrammingError(400, "invalid_request", "export carries exactly project_base64")
        raw = _strict_base64(body["project_base64"], "project")
        request, view = self._prove(*read_project(raw))
        if view["programmer"] is None:
            raise _refuse(422, "project_export_not_needed",
                          "a Mock Project needs no Programmer; pass on the Project file itself")
        component = view["programmer"]["component"]
        try:
            package = self.packages.get(programmer_packages.pin_of(view["programmer"]))
        except ProgrammerPackageError as exc:
            raise _refuse(409, "programmer_package_unavailable",
                          f"the Programmer Package of {component} is not usable on this Controller "
                          f"({exc}); add it with plasmactl programmer-package add") from exc
        exported = programmer_packages.write_export(
            raw, package, request.get("customer_route", {}).get("document"))
        if len(exported) > programmer_packages.MAX_EXPORT_BYTES:
            raise _refuse(413, "project_export_too_large",
                          f"the export would have {len(exported)} bytes; at most "
                          f"{programmer_packages.MAX_EXPORT_BYTES} can be imported again")
        return {"ok": True, "project": view, "export_base64": base64.b64encode(exported).decode()}

    def import_(self, body: object) -> dict[str, Any]:
        """The Project file inside an export, after every check. Keeps the Programmer
        Package; installs no Route and no Programmer."""
        if not isinstance(body, Mapping) or set(body) != {"export_base64"}:
            raise ProgrammingError(400, "invalid_request", "import carries exactly export_base64")
        try:
            raw, package, route = programmer_packages.read_export(
                _strict_base64(body["export_base64"], "export"), MAX_PROJECT_BYTES)
            component = programmer_packages.component_of(package)
        except ProgrammerPackageError as exc:
            raise _refuse(422, "project_export_invalid", f"the export was refused: {exc}") from exc
        document, archive = read_project(raw)
        named = document["route"]
        customer = isinstance(named, Mapping) and is_customer(named.get("route_id"))
        if (route is not None) is not customer or customer and _sha256(route) != named.get("route_sha256"):
            raise _refuse(422, "project_export_invalid",
                          "the Programming Route in the export is not the one of its Project")
        try:
            view = self._prove(document, archive)[1]
        except ProgrammingError as exc:
            if customer and exc.code == "project_route_unavailable":
                raise _refuse(409, exc.code,
                              f"the customer Programming Route {named['route_id']} is not usable on "
                              "this Controller; an administrator can take route.json out of the "
                              "export and add it with plasmactl route add") from exc
            raise
        if view["programmer"] is None or view["programmer"]["component"] != component:
            raise _refuse(422, "project_export_invalid",
                          "the Programmer Package in the export is not the one of its Project")
        try:
            programmer_packages.pin_of(view["programmer"])
            self.packages.keep(package)
        except (ProgrammerPackageError, OSError) as exc:
            raise ProgrammingError(503, "programmer_package_unavailable",
                                   f"the Programmer Package cannot be kept: {exc}") from exc
        return {"ok": True, "project": view, "project_base64": base64.b64encode(raw).decode()}

    def _document(self, route: bundle_v3.ProgrammingRoute, route_sha: str,
                  profile: Mapping[str, Any] | None, job: Mapping[str, Any],
                  built: bundle_v3.ProgrammingBundle) -> dict[str, Any]:
        """Only what the Bundle does not hold; so no value can have two answers."""
        return {"schema": PROJECT_SCHEMA, "icpn": route.icpn,
                "route": {"route_id": route.route_id, "route_sha256": route_sha},
                "profile": profile, "job": dict(job), "programmer": self._programmer(route),
                "bundle_sha256": built.archive_sha256}

    def _effective(self, route: bundle_v3.ProgrammingRoute,
                   profile: object) -> bundle_v3.ProgrammingRoute:
        """The Route with a frozen Profile, by the rules for saving one here."""
        if profile is None:
            return route
        from .programming_profiles import frozen_snapshot
        snapshot = frozen_snapshot(profile)
        if (profile["base_route_id"] != route.route_id
                or type(profile["profile_id"]) is not str
                or re.fullmatch(r"[0-9a-f]{32}", profile["profile_id"]) is None
                or type(profile["revision"]) is not int or profile["revision"] < 1
                or type(profile["display_name"]) is not str
                or NAME.fullmatch(profile["display_name"]) is None):
            raise _refuse(422, "project_file_invalid", "the Config in the Project is not valid")
        return self.workflow.profiles.validate(route, snapshot.data)[1]

    @staticmethod
    def _image_of(document: Mapping[str, Any], archive: bytes) -> FpgaImage | None:
        """The FPGA Image inside the Bundle; it must be the one the Config names."""
        named = document["job"].get("fpga_package_sha256") if isinstance(
            document["job"], Mapping) else None
        try:
            found = fpga_images.read(archive, "project")
        except FpgaImageError as exc:
            if named is None and str(exc) == "FPGA_IMAGE_NOT_UNIQUE":
                return None  # a Mock Project holds none
            raise _refuse(422, "fpga_image_unavailable", str(exc)) from exc
        if found.sha256 != named:
            raise _refuse(409, "project_changed",
                          "the FPGA Image in the Project is not the one its Config names")
        return found

    # -------------------------------------------------------------------- START
    def _prove(self, document: Mapping[str, Any], archive: bytes, approval: object = None,
               ) -> tuple[dict[str, Any], dict[str, Any]]:
        """(the Batch request this Project is, what it is). Refuses what this
        Controller cannot prove; the PPU then proves its own part."""
        named = document["route"]
        if (not isinstance(named, Mapping) or set(named) != {"route_id", "route_sha256"}
                or any(type(value) is not str for value in named.values())):
            raise _refuse(422, "project_file_invalid", "the Project names no Programming Route")
        route, route_sha, keys = self._route(named["route_id"], named["route_sha256"])
        if document["icpn"] != route.icpn:
            raise _refuse(422, "project_ic_mismatch", "the Programming Route is for another IC")
        profile, mock = document["profile"], route.target["platform"] == "mock"
        fpga = self._image_of(document, archive)
        if fpga is None and not mock:
            raise _refuse(422, "fpga_image_required", "the Project holds no FPGA Image")
        job = self.check_job(document["job"], self._effective(route, profile), fpga)
        programmer, component = document["programmer"], programmer_identity.component_of(route)
        if component is None:
            if programmer is not None:
                raise _refuse(422, "project_file_invalid", "this Route has no programming engine")
        elif programmer not in [{"component": component, **identity}
                                for identity in programmer_identity.TRUSTED.get(component, ())]:
            raise _refuse(409, "project_programmer_not_released",
                          "this Project was saved with another release of its Programmer "
                          f"({component}); it was not changed. To use the Programmer of this "
                          "Controller, open the Config, choose the firmware and save a new Project")
        request = {"icpn": route.icpn, "operations": job["operations"],
                   "target_finalization": job["target_finalization"],
                   "retry_limit": job["retry_limit"], "job_timeout_s": job["job_timeout_s"],
                   "bundle_base64": base64.b64encode(archive).decode(), **keys,
                   **({} if profile is None else {"profile": profile}),
                   **({} if programmer is None else {"programmer": programmer})}
        # What a START refuses without a PPU, by the same code. It writes the Bundle
        # again from Route, Config and firmware and compares every byte.
        built = self.workflow._prepare_parsed({}, self.workflow._parse_request({
            **{key: value for key, value in request.items() if key != "retry_limit"},
            **({} if approval is None else {"truncation_approval": approval}),
            "site_id": 1}), None, mock=mock).resources[2]
        official = None
        if profile is None and not is_customer(route.route_id):
            official = self.official_view(route)
            if official is not None and official["job"] != job:
                official = None
        return request, {
            "project_id": _sha256(document), "icpn": route.icpn,
            # Derived here. A file never says that it is official.
            "config": ({"kind": "official", "route_id": route.route_id,
                        "evidence": official and official["evidence"]} if profile is None else
                       {"kind": "customer", **{key: profile[key] for key in (
                           "profile_id", "revision", "display_name")}}),
            "qualification": QUALIFICATION if official is None else "OFFICIAL",
            "route": dict(named), "profile": profile, "job": job,
            "effective_programming": profile_v2.effective_programming(
                profile_v2.builtin_profile(route).data if profile is None
                else profile["snapshot"]),
            "fpga_image": fpga and fpga.summary(), "programmer": programmer,
            "programming_image": {"filename": built.image_filename, "sha256": built.image_sha256,
                         "size": built.image_size},
            "bundle": {"sha256": built.archive_sha256, "size": len(built.archive),
                       "resource_set_sha256": built.resource_set_sha256}}

    def select(self, body: Mapping[str, Any], mock: Callable[[], bool],
               ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """(request without the selection, what it stands for, what is recorded).

        The request may not repeat anything the Project or the Official Config
        decides: there is one authority for each value. The Batch keeps what it
        read here; the user's file is never needed again.
        """
        quick = {"quick", "icpn", "image_base64", "image_filename"}
        project = "project_base64" in body
        extra = sorted(set(body) - _START_KEYS - (
            {"project_base64", "project_filename"} if project else quick))
        if extra or not project and (body["quick"] is not True or not quick <= set(body)
                                     or type(body["icpn"]) is not str
                                     or type(body["image_filename"]) is not str):
            raise ProgrammingError(400, "invalid_request",
                                   "a Project start names only project_base64 (and "
                                   "project_filename), Quick Programming only quick: true, icpn, "
                                   "image_base64 and image_filename, each with targets, start_id "
                                   "and the repeat and stop policy"
                                   + (f"; not allowed: {', '.join(extra)}" if extra else ""))
        rest = {key: body[key] for key in body if key in _START_KEYS}
        if project:
            filename = body.get("project_filename")
            if "project_filename" in body and (type(filename) is not str
                                               or NAME.fullmatch(filename) is None):
                raise ProgrammingError(400, "invalid_request", "project_filename is invalid")
            document, archive = read_project(_strict_base64(body["project_base64"], "project"))
        else:
            firmware = self._firmware(body)
            config = self.official(body["icpn"], mock=mock())
            route, route_sha, _keys = self._route(config["route_id"], config["route_sha256"])
            built = self._build(route, config["job"], firmware, body["image_filename"])
            document = self._document(route, route_sha, None, config["job"], built)
            archive = built.archive
        request, view = self._prove(document, archive, body.get("truncation_approval"))
        record = {key: view[key] for key in (
            "config", "qualification", "route", "fpga_image", "programmer",
            "programming_image", "bundle")}
        if not project:
            return rest, request, {"quick_programming": record}
        return rest, request, {"project": {"project_id": view["project_id"],
                                           "filename": filename, **record}}
