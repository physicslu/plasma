"""FPGA Images this Controller can put into a Project (#2052).

An Image is named by the SHA-256 of its Package entry, which holds the SHA-256 of
every file. The approved Image of an Official Config comes with the PLASMA
release; others are added on this host (``plasmactl fpga-image``), one file each
in ``fpga-images/`` next to the registry state. No REST route writes here.

Being here grants nothing: the PPU admits and checks every Image itself.
"""
from __future__ import annotations

import io
import json
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from plasma_opf import bundle_v3

from .registry import write_state

DIRECTORY = "fpga-images"
#: The limits of the PPU's own Image admission.
MAX_FILE_BYTES = {".bin": 16_000_000, ".hwh": 4_000_000, ".json": 8192}
FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}")


class FpgaImageError(ValueError):
    """Fixed reason code; never echoes the content of a file."""


def _need(condition: object, code: str) -> None:
    if not condition:
        raise FpgaImageError(code)


@dataclass(frozen=True)
class FpgaImage:
    sha256: str
    target: dict[str, str]
    package: dict[str, Any]
    members: dict[str, bytes]
    image_id: str
    abi: int
    origin: str

    def summary(self) -> dict[str, Any]:
        return {"fpga_package_sha256": self.sha256, "image_id": self.image_id,
                "package_id": self.package["id"], "version": self.package["version"],
                "target": self.target, "abi_major": self.abi, "origin": self.origin,
                "size": sum(item["size"] for item in self.package["files"])}

    def fits(self, route: bundle_v3.ProgrammingRoute) -> bool:
        """Same board and SWD engine ABI; the Sites are decided by the PPU."""
        return (dict(route.target) == self.target
                and route.capabilities["driver_abi"].rpartition(":")[2] == str(self.abi))


def package_sha256(package: Mapping[str, Any]) -> str:
    return bundle_v3.sha256_hex(bundle_v3.canonical_json(package))


def read(raw: bytes, origin: str) -> FpgaImage:
    """The one FPGA Image of a Bundle v3, with every byte checked."""
    _need(0 < len(raw) <= bundle_v3.MAX_BUNDLE_ARCHIVE_BYTES, "FPGA_IMAGE_FILE_SIZE")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            infos = {item.filename: item for item in archive.infolist()}
            _need(len(infos) == len(archive.infolist()) <= 64
                  and infos["manifest.json"].file_size <= 65536, "FPGA_IMAGE_FILE_INVALID")
            manifest = json.loads(archive.read("manifest.json"))
            _need(manifest["schema"] == bundle_v3.BUNDLE_SCHEMA, "FPGA_IMAGE_FILE_INVALID")
            packages = [item for item in manifest["packages"] if item["kind"] == "fpga-image"]
            _need(len(packages) == 1, "FPGA_IMAGE_NOT_UNIQUE")
            package, target = packages[0], manifest["target"]
            prefix = f"payload/packages/{package['id']}/fpga/"
            files = package["files"]
            _need(set(package) == {"id", "kind", "version", "requires", "files"}
                  and not package["requires"]
                  and bundle_v3.SAFE_NAME.fullmatch(package["id"])
                  and bundle_v3.SAFE_VERSION.fullmatch(package["version"])
                  and set(target) == {"platform", "board", "fpga_part"}
                  and sorted(Path(item["path"]).suffix for item in files) == sorted(MAX_FILE_BYTES),
                  "FPGA_IMAGE_PACKAGE_INVALID")
            members = {}
            for item in files:
                path, size = item["path"], item["size"]
                _need(set(item) == {"path", "size", "sha256", "executable"}
                      and item["executable"] is False and path.startswith(prefix)
                      and FILE_NAME.fullmatch(path[len(prefix):])
                      and 0 < size <= MAX_FILE_BYTES[Path(path).suffix]
                      and infos[path].file_size == size, "FPGA_IMAGE_PACKAGE_INVALID")
                members[path] = archive.read(path)
                _need(bundle_v3.sha256_hex(members[path]) == item["sha256"],
                      "FPGA_IMAGE_FILE_MISMATCH")
        by_suffix = {Path(path).suffix: path for path in members}
        described = json.loads(members[by_suffix[".json"]])
        _need((described["board_id"], described["fpga_part"]) == (target["board"], target["fpga_part"])
              and described["firmware_sha256"] == bundle_v3.sha256_hex(members[by_suffix[".bin"]])
              and type(described["abi_version"]) is int and type(described["image_id"]) is str
              and re.fullmatch(r"[A-Za-z0-9._-]{1,128}", described["image_id"]),
              "FPGA_IMAGE_MANIFEST_MISMATCH")
    except FpgaImageError:
        raise
    except (zipfile.BadZipFile, KeyError, TypeError, AttributeError, ValueError, OSError,
            RuntimeError, NotImplementedError, EOFError) as exc:
        raise FpgaImageError("FPGA_IMAGE_FILE_INVALID") from exc
    return FpgaImage(package_sha256(package), dict(target), package, members,
                     described["image_id"], described["abi_version"] >> 16, origin)


def _write(image: FpgaImage) -> bytes:
    """Only the Image, compressed (about 4.2 MB becomes 0.15 MB)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "x", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", bundle_v3.canonical_json({
            "schema": bundle_v3.BUNDLE_SCHEMA, "name": image.package["id"],
            "version": image.package["version"], "purpose": "programming",
            "target": image.target, "actions": ["install", "verify"],
            "packages": [image.package]}))
        for path, data in sorted(image.members.items()):
            archive.writestr(path, data)
    return buffer.getvalue()


class FpgaImages:
    def __init__(self, state_path: Path | None,
                 official: Callable[[], Mapping[str, Path]] = dict) -> None:
        """``state_path``: any file of the Manager state directory. ``official``:
        the Images of the release, by their SHA-256."""
        self.root = state_path.with_name(DIRECTORY) if state_path else None
        self._official = official

    def _path(self, sha256: object) -> Path:
        _need(self.root is not None, "FPGA_IMAGES_NOT_PERSISTENT")
        _need(type(sha256) is str and bundle_v3.HEX64.fullmatch(sha256), "FPGA_IMAGE_ID_INVALID")
        return self.root / f"{sha256}.zip"

    def get(self, sha256: object) -> FpgaImage:
        official = self._official().get(sha256) if type(sha256) is str else None
        path = official or self._path(sha256)
        try:
            _need(path.stat().st_size <= bundle_v3.MAX_BUNDLE_ARCHIVE_BYTES, "FPGA_IMAGE_FILE_SIZE")
            raw = path.read_bytes()
        except FileNotFoundError as exc:
            raise FpgaImageError("FPGA_IMAGE_NOT_FOUND") from exc
        except OSError as exc:
            raise FpgaImageError("FPGA_IMAGE_FILE_UNREADABLE") from exc
        image = read(raw, "official" if official else "customer")
        _need(image.sha256 == sha256, "FPGA_IMAGE_CHANGED")
        return image

    def list(self) -> list[dict[str, Any]]:
        """Every Image; a damaged file is named with its reason and disables only itself."""
        official = set(self._official())
        kept = {path.stem for path in self.root.glob("*.zip")} if self.root else set()
        found = []
        for sha256 in [*sorted(official), *sorted(kept - official)]:
            try:
                found.append({**self.get(sha256).summary(), "status": "VALID"})
            except FpgaImageError as exc:
                found.append({"fpga_package_sha256": sha256, "status": "INVALID",
                              "reason": str(exc)})
        return found

    # ------------------------------------------------- administration on the host
    def add(self, source: Path) -> str:
        """Keep the FPGA Image of a Bundle v3 file. The same Image twice is one file."""
        try:
            _need(source.stat().st_size <= bundle_v3.MAX_BUNDLE_ARCHIVE_BYTES, "FPGA_IMAGE_FILE_SIZE")
            image = read(source.read_bytes(), "customer")
        except OSError as exc:
            raise FpgaImageError("FPGA_IMAGE_FILE_UNREADABLE") from exc
        path = self._path(image.sha256)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            write_state(path, _write(image), private=True, replace=False)
        except FileExistsError:
            self.get(image.sha256)  # a damaged file is reported, never taken for this Image
        return image.sha256

    def remove(self, sha256: str) -> None:
        """Saved Projects keep their own copy of the Image."""
        try:
            self._path(sha256).unlink()
        except FileNotFoundError as exc:
            raise FpgaImageError("FPGA_IMAGE_NOT_FOUND") from exc
