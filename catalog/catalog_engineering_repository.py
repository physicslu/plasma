"""Git-owned Exact Catalog qualification and Product SQLite publication.

Source-only: never shipped in the Controller wheel or PPU zipapp.
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
import subprocess
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from plasma_web.catalog_sqlite_repository import (
    CatalogSqliteShadowRepository, _digest, _encoded, _identity, _SHA256,
)
from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError, DeviceCatalogRecord


def _accepted_identity_digest(record: DeviceCatalogRecord) -> str:
    # The manifest revision covers every family and changes on any admission.
    return _digest(asdict(replace(record, catalog_revision_sha256=None)))


def accepted_result_shard(manifest: Path, manufacturer: str, family: str) -> Path:
    """Canonical Git accepted-result owner; a manufacturer and family form the key."""
    for segment in (manufacturer, family):
        if not segment or segment in {".", ".."} or "/" in segment or "\\" in segment:
            raise DeviceCatalogIntegrityError("invalid accepted result owner")
    return manifest.parent / "accepted" / manufacturer.casefold() / (family.casefold() + ".json")


_ENGINE_PIN_PATH = "release/plasma-openocd-engine-artifacts.json"
_ENGINE_EVIDENCE_PATH = "release/openocd-qualification/engine-evidence-v1.json"


_L3_PATH = "release/physical-compatibility/l3-configurations-v2.json"
# Accepted results may name an earlier version of these files, proved by Git.
HISTORICAL_PATHS = (_ENGINE_PIN_PATH, _L3_PATH)


def _historical_engine_pin(root, expected, relative=_ENGINE_PIN_PATH):
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{40}", expected):
        raise DeviceCatalogIntegrityError("invalid historical Engine pin identity")
    history = root / ".catalog-engine-pin-history" / expected
    if history.is_file():
        if history.is_symlink() or not history.resolve().is_relative_to(root.resolve()):
            raise DeviceCatalogIntegrityError("unsafe historical Engine pin evidence")
        return history.read_bytes()
    if (root / ".git").exists():
        def git(*args):
            return subprocess.check_output(
                ["git", "--no-replace-objects", "-C", str(root), *args],
                stderr=subprocess.DEVNULL, timeout=30)
        try:
            if Path(git("rev-parse", "--show-toplevel").decode().strip()).resolve() != root.resolve():
                raise DeviceCatalogIntegrityError("unproved historical Engine pin source root")
            reachable = git("rev-list", "--objects", "--full-history", "HEAD", "--", relative)
            if any(line.partition(b" ") == (expected.encode(), b" ", relative.encode())
                   for line in reachable.splitlines()):
                return git("cat-file", "blob", expected)
        except (OSError, subprocess.SubprocessError) as exc:
            raise DeviceCatalogIntegrityError("cannot authenticate historical Engine pin evidence") from exc
    raise DeviceCatalogIntegrityError("missing historical Engine pin evidence")


def _equivalent_historical_engine_pin(root: Path, current: bytes, expected: str) -> bytes:
    """Return the authentic pin that the evidence was made with (ADR-0002).

    It is never compared with the current pin, which has its own checks."""
    from plasma_web.device_catalog import _git_blob_sha

    original = _historical_engine_pin(root, expected)
    if _git_blob_sha(original) != expected:
        raise DeviceCatalogIntegrityError("accepted result source lock drift: " + _ENGINE_PIN_PATH)
    return original


def _appended_l3(old: bytes, new: bytes) -> list[dict[str, Any]]:
    """L3 records are append only (ADR-0002): return the added ones or refuse."""
    from catalog.qualification.data_qualification import _strict_json

    before, after = _strict_json(old), _strict_json(new)
    kept, now = before.pop("configurations"), after.pop("configurations")
    if before != after or now[:len(kept)] != kept:
        raise DeviceCatalogIntegrityError("accepted L3 records are append only")
    return now[len(kept):]


def _verified_l3_additions(old_root, new_root, before, results, current):
    """Exact keys whose only change is a newly proved physical record."""
    from catalog.qualification.physical_compatibility import PhysicalCompatibilityRegistry
    from plasma_web.catalog_product_projection import project_product_qualification
    from plasma_web.device_catalog import _git_blob_sha

    raw = (new_root / _L3_PATH).read_bytes()
    added = _appended_l3((old_root / _L3_PATH).read_bytes(), raw)
    registry = PhysicalCompatibilityRegistry(json.loads(raw)["configurations"], root=new_root)
    keys = {(r["identity"]["manufacturer"].casefold(), r["identity"]["icpn"].casefold()) for r in added}
    for key in keys:
        # A first physical record of an IC is a level change, not an addition.
        if key not in results or before.get(key, ({},))[-1].get("ppu_readiness_source") != "DIRECT_HIL":
            raise DeviceCatalogIntegrityError("an L3 addition needs an accepted direct L3 result")
        *identity, proof, q = results[key]
        *prior_identity, prior_proof, prior_q = before[key]
        if (identity != prior_identity
                or proof != {**prior_proof, "data": {**prior_proof["data"], _L3_PATH: _git_blob_sha(raw)}}
                or q["verified_configurations"][:len(prior_q["verified_configurations"])]
                != prior_q["verified_configurations"]
                or {k: v for k, v in q.items() if k != "verified_configurations"}
                != {k: v for k, v in prior_q.items() if k != "verified_configurations"}
                or q["verified_configurations"] != project_product_qualification(
                    current[key], {**q, "verified_configurations": registry.verified_for(*key)})["verified_configurations"]):
            raise DeviceCatalogIntegrityError(f"L3 addition changes more than its new record: {key}")
    paths = {e["path"] for r in added for e in r["evidence"]}
    for record in added:
        source = json.loads((new_root / record["provenance"]["engine_selection"]).read_bytes())
        paths |= {record["provenance"][k] for k in ("engine_selection", "batch", "fpga_state")}
        paths.add(source["extracted_from"]["path"])
    return keys, paths


def _read_accepted_results(path: Path, catalog: DeviceCatalog):
    from catalog.qualification.data_qualification import _strict_json
    from plasma_web.device_catalog import _git_blob_sha

    root = path.parents[3]
    accepted = {}
    verified = {}
    proved = set()
    expected = {
        (row.vendor.casefold(), row.family.casefold()): accepted_result_shard(path, row.vendor, row.family)
        for row in catalog.records
    }
    actual = set((path.parent / "accepted").glob("*/*.json"))
    if actual != set(expected.values()):
        raise DeviceCatalogIntegrityError("missing or unexpected accepted result file")
    for (vendor, family), file in sorted(expected.items()):
        grouped = _strict_json(file.read_bytes())
        if not isinstance(grouped, list) or not grouped:
            raise DeviceCatalogIntegrityError(f"invalid accepted result file: {file.name}")
        for result, proof, exact_rows in grouped:
            if (not exact_rows or "product_display" in result
                    or not isinstance(proof, dict) or set(proof) != {"data", "binding", "source_revision_sha256"}
                    or not isinstance(proof["data"], dict) or not isinstance(proof["binding"], str)
                    or (proof["source_revision_sha256"] is not None
                        and (not isinstance(proof["source_revision_sha256"], str)
                             or not _SHA256.fullmatch(proof["source_revision_sha256"])))):
                raise DeviceCatalogIntegrityError("missing stored qualification binding")
            for relative, sha in proof["data"].items():
                evidence = Path(relative)
                if (evidence.is_absolute() or ".." in evidence.parts or not evidence.parts
                        or evidence.parts[0] not in {"data", "release", "docs"}):
                    raise DeviceCatalogIntegrityError("invalid accepted result source path")
                if relative not in verified:
                    locked = (root / evidence).resolve()
                    if not locked.is_relative_to(root.resolve()):
                        raise DeviceCatalogIntegrityError("accepted result evidence outside Catalog source root")
                    verified[relative] = _git_blob_sha(locked.read_bytes())
                if verified[relative] != sha:
                    # Historical pin bytes are materialized from the same
                    # path in the committed Git ancestry by the Publisher.
                    # The stored proof itself is never rewritten.
                    if relative not in HISTORICAL_PATHS or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
                        raise DeviceCatalogIntegrityError("accepted result source lock drift: " + relative)
                    if sha not in proved:
                        original = _historical_engine_pin(root, sha, relative)
                        if _git_blob_sha(original) != sha:
                            raise DeviceCatalogIntegrityError("accepted result source lock drift: " + relative)
                        if relative == _L3_PATH:
                            _appended_l3(original, (root / relative).read_bytes())
                        proved.add(sha)
            for exact, identity_digest, display in exact_rows:
                key = (vendor, exact.casefold())
                if key in accepted:
                    raise DeviceCatalogIntegrityError(f"duplicate accepted result: {key}")
                accepted[key] = (exact, family, identity_digest, proof,
                                 {**result, "product_display": display})
    return accepted


def _canonical_input_delta(base_manifest, manifest, old, current, changed):
    """Find changed Exact inputs in the authenticated canonical sources."""
    from catalog.qualification.data_qualification import _strict_json

    before_root, after_root = base_manifest.parents[3], manifest.parents[3]
    base, candidate = (_strict_json(p.read_bytes()) for p in (base_manifest, manifest))
    before, after = (m.pop("sources") for m in (base, candidate))
    if base != candidate:
        raise DeviceCatalogIntegrityError("unproved Catalog metadata change")

    def source_rows(entries, root, parent):
        inputs, rows = {}, {}
        for entry in entries:
            path = (parent / entry["path"]).resolve().relative_to(root).as_posix()
            scope = (entry["manufacturer"].casefold(), entry["family"].casefold())
            if (scope in inputs or not path.startswith("data/device-catalog/research/")
                    or entry.keys() != {"manufacturer", "family", "path", "row_count",
                                        "git_blob_sha", "sha256"}
                    or any(path == x[0] for x in inputs.values())):
                raise DeviceCatalogIntegrityError("ambiguous canonical source ownership")
            inputs[scope] = (path, entry)
            with (root / path).open(encoding="utf-8", newline="") as stream:
                for fields in csv.DictReader(stream, strict=True):
                    if None in fields or None in fields.values():
                        raise DeviceCatalogIntegrityError("ill-formed canonical source row")
                    key = (scope[0], fields["icpn"].strip().casefold())
                    rows[key] = fields
        return inputs, rows

    before_inputs, before_rows = source_rows(before, before_root, base_manifest.parent)
    after_inputs, after_rows = source_rows(after, after_root, manifest.parent)
    if old.keys() != before_rows.keys() or current.keys() != after_rows.keys():
        raise DeviceCatalogIntegrityError("canonical source identity set drift")
    changed_exact = {k for k in current if after_rows[k] != before_rows.get(k)
                     or k not in old or _accepted_identity_digest(old[k]) != _accepted_identity_digest(current[k])}
    withdrawn = old.keys() - current.keys()
    if not (changed_exact or withdrawn):
        if before != after:
            raise DeviceCatalogIntegrityError("canonical source changed without an Exact delta")
        return set(), set(), set()

    scopes = {(current[k].vendor.casefold(), current[k].family.casefold()) for k in changed_exact}
    scopes |= {(old[k].vendor.casefold(), old[k].family.casefold())
               for k in (changed_exact & old.keys()) | withdrawn}
    altered = {key for key in before_inputs.keys() | after_inputs.keys()
               if before_inputs.get(key) != after_inputs.get(key)}
    if altered != scopes:
        raise DeviceCatalogIntegrityError("collateral canonical source change")
    owned = {manifest.relative_to(after_root).as_posix()}
    for scope in altered:
        for path, _ in (table[scope] for table in (before_inputs, after_inputs) if scope in table):
            if path in changed:
                owned.add(path)
    if not owned <= changed:
        raise DeviceCatalogIntegrityError("unauthenticated Catalog manifest delta")
    return owned, changed_exact, withdrawn


# These existing CI consumers read Catalog evidence; they do not own it.
# A path that is claimed as an input on either side is still verified.
_CATALOG_CI_CONSUMERS = frozenset({
    # Evidence of the current Engine build; no Exact result is locked to it.
    "release/openocd-qualification/engine-evidence/armv7l.json",
    "data/device-catalog/research/adr0002_st_phase1_information_v1.py",
    "data/device-catalog/research/test_adr0002_st_phase1_information_v1.py",
    "data/device-catalog/research/test_validate_st_c5_exact_loader_matrix_v1.py",
    "data/ic-support/coverage_inventory.py",
    "data/ic-support/test_coverage_inventory.py",
})


def _candidate_binding_matches_source(binding, owner, changed_sources, root):
    return owner in changed_sources and _candidate_binding_has_locked_owner(binding, owner, root)


def _candidate_binding_has_locked_owner(binding, owner, root):
    from plasma_web.device_catalog import _git_blob_sha

    path, sep, digest = binding.partition("@")
    if not sep or path != owner:
        return False
    source = root / path
    if not source.is_file() and Path(path).parent == Path("catalog/qualification") and Path(path).suffix == ".py":
        # Engineering modules are not copied into the exported Catalog tree.
        from importlib.resources import files
        source = files("catalog.qualification").joinpath(Path(path).name)
    return source.is_file() and _git_blob_sha(source.read_bytes()) == digest


_MICROCHIP_ORIGINAL_IDENTITIES = {
    "PIC32MX": ("catalog/qualification/microchip_pic32mx_route_evidence.py",
                "data/device-catalog/research/microchip-phase1-remaining2441-exact-identity-v1.csv"),
    "SAML1X": ("catalog/qualification/microchip_saml1x_route_evidence.py",
               "data/device-catalog/research/microchip-saml1x-122-original-mcp-identity-v1.csv"),
}
_SAML1X_ORIGINAL_BLOB = "78aed7469e0edea4bcd0aa13d77aea3631796ede"


def _retained_microchip_exact_route(row, previous, binding, accepted_binding, changed_sources, root):
    """Retain a verified route only after independently checking unchanged Exact identity."""
    owner, original = _MICROCHIP_ORIGINAL_IDENTITIES.get(row.family, (None, None))
    if (row.vendor != "Microchip" or not owner or binding != accepted_binding
            or not previous.source_reference or not row.source_reference):
        return False
    prefix = previous.source_reference + "; "
    return (row.source_reference.startswith(prefix)
            and re.fullmatch(r"https://(?:www[.]microchip[.]com|ww1[.]microchip[.]com)/[^;|\s]+",
                             row.source_reference[len(prefix):]) is not None
            and replace(row, source_reference=previous.source_reference,
                        catalog_revision_sha256=previous.catalog_revision_sha256) == previous
            and not changed_sources.intersection({
                owner, "catalog/qualification/microchip_phase1_admission_guard.py",
                "catalog/qualification/route_evidence_admission.py", original,
            })
            and _candidate_binding_has_locked_owner(accepted_binding["binding"], owner, root))


def _original_mcp_identity(root, family, exact, cache):
    """Read independent frozen manufacturer identity; a catalog candidate cannot supply it."""
    from catalog.qualification.data_qualification import locked_csv
    from catalog.qualification.microchip_phase1_admission_guard import PIC32_SOURCE_INDEX_BLOB
    def read(source, digest):
        if source not in cache:
            _, path = _MICROCHIP_ORIGINAL_IDENTITIES[source]
            cache[source] = locked_csv(root, path, digest)
        return cache[source]

    original = read("PIC32MX", PIC32_SOURCE_INDEX_BLOB)
    if family == "SAML1X":
        reviewed = read("SAML1X", _SAML1X_ORIGINAL_BLOB)
        if exact in reviewed:
            if exact in original:
                raise DeviceCatalogIntegrityError("ambiguous original Microchip Exact identity")
            return reviewed[exact]
    return original.get(exact, {})

# Reviewed manufacturer identity hosts that may vouch for each other, as
# exact hostnames only. A hostname's last two labels are NOT a generic
# registrable domain and must never be derived as trust (public suffixes
# such as co.uk make that rule both over- and under-inclusive). Additions
# require the same review as a new manufacturer identity authority.
_REVIEWED_MANUFACTURER_HOST_ALIASES = {
    "ww1.microchip.com": frozenset({"www.microchip.com"}),
    "microchip.com": frozenset({"www.microchip.com", "ww1.microchip.com"}),
}


def _validate_exact_identity_source(row, previous, authority_hosts, known_routes, engine,
                                    *, mcp_identity=None):
    """Reuse reviewed canonical identity provenance; it cannot grant L2."""
    def url(value):
        try:
            item = urlsplit(value)
            if item.scheme == "https" and item.hostname and item.username is None and item.password is None:
                return item
        except ValueError:
            pass
        return None

    authority = url(row.source_authority or "")
    # Trust is exact-hostname only, plus explicitly reviewed manufacturer
    # host aliases. Never derive a registrable domain from the last two
    # hostname labels.
    trusted_hosts = set(authority_hosts or
                        ({authority.hostname} if authority else set()))
    for host in tuple(trusted_hosts):
        trusted_hosts |= _REVIEWED_MANUFACTURER_HOST_ALIASES.get(host, frozenset())
    links = [item for value in re.findall(r"https://[^;|\s]+", row.source_reference or "")
             if (item := url(value)) is not None]
    if authority:
        links.append(authority)
    exact = re.compile(r"(?<![a-z0-9])" + re.escape(row.identifier.casefold()) + r"(?![a-z0-9])")
    def trusted(hostname):
        # Exact reviewed host, its www form, or a subdomain of an already
        # specific (3+ label) trusted host. A bare two-label host never
        # vouches for arbitrary subdomains; never derive a registrable
        # domain from the last two hostname labels.
        return any(hostname == host or hostname == "www." + host
                   or (host.count(".") >= 2 and hostname.endswith("." + host))
                   for host in trusted_hosts)

    direct = any(trusted(link.hostname)
                 and exact.search(unquote(link.path + "?" + link.query).casefold()) for link in links)
    if mcp_identity is not None:
        # A valid route binding is not proof of manufacturer identity. The
        # original MCP index, not the candidate CSV, owns the complete tuple.
        reference = row.source_reference or ""
        part, base_part, digest = (
            re.findall(r"(?:^|[;\s])" + field + r"=([^;\s]+)", reference)
            for field in ("partNumber", "basePartNumber", "original_response_sha256"))
        if not (
            row.vendor == mcp_identity.get("manufacturer") == "Microchip"
            and part == [row.identifier] == [mcp_identity.get("icpn")]
            and row.base_device and base_part == [row.base_device] == [mcp_identity.get("base_device")]
            and mcp_identity.get("phase1_identity_status") == "IDENTIFIED"
            and mcp_identity.get("source_scope") == "official_mcp_search_products_exact_partNumber_row"
            and mcp_identity.get("official_material_source_uri") == "https://api.microchip.com/mcp/resources"
            and len(digest) == 1 and digest[0] in mcp_identity["original_mcp_response_sha256_refs"].split("|")
        ):
            raise DeviceCatalogIntegrityError("MCP candidate identity differs from the original locked Exact record")
        # The trusted product URL can identify the base instead of each packing suffix.
        base = re.compile(r"(?<![a-z0-9])" + re.escape(row.base_device.casefold()) + r"(?![a-z0-9])")
        direct = direct or any(link.hostname in {"www.microchip.com", "ww1.microchip.com"}
                               and base.search(unquote(link.path + "?" + link.query).casefold()) for link in links)
    # An existing verified identity can keep its locked origin when correcting
    # URL-independent metadata; a changed identity/route still needs its own source.
    retained = previous is not None and all(
        getattr(previous, k) == getattr(row, k) for k in (
            "vendor", "identifier", "family", "subfamily", "base_device", "package",
            "pin_count", "flash_size", "temperature_grade", "source_reference", "source_authority"))
    if not (direct or retained):
        raise DeviceCatalogIntegrityError("new or corrected Exact lacks independently attributable manufacturer identity")
    if row.mapping_status != "mapped":
        return
    if (not re.fullmatch(r"tcl/target/(?:[a-zA-Z0-9_.+-]+/)*[a-zA-Z0-9_.+-]+[.]cfg", row.target_config)
            or ".." in Path(row.target_config).parts):
        raise DeviceCatalogIntegrityError("Exact lacks a valid source-backed programming route")
    if (row.vendor, row.family, row.subfamily, row.base_device, row.target_config) in known_routes:
        return  # A reviewed base route is applicable; no Exact peer or level requirement.
    source = f"{engine['source_repository'].removesuffix('.git')}/blob/{engine['source_commit']}/{row.target_config}"
    if source not in [link.geturl().split("#", 1)[0] for link in links]:
        raise DeviceCatalogIntegrityError("new or corrected Exact lacks version-pinned route evidence")


def _canonical_display_delta(before_root, after_root, old, current, exact, removed, touched):
    """Use existing Device Basic validation without loading a catalog-wide Provider."""
    from catalog.qualification.data_qualification import _strict_json
    from catalog.research.manufacturer_device_basic import DEVICE_BASIC_GLOB, ManufacturerDeviceBasicResolver

    known, changed = set(), {}
    for path in sorted(touched):
        profile = Path(path)
        if profile.parent != Path("data/ic-support/device-basic") or not profile.match(DEVICE_BASIC_GLOB):
            continue
        old_profile, new_profile = (root / profile for root in (before_root, after_root))
        before, after = (_strict_json(p.read_bytes()) if p.is_file() else None
                         for p in (old_profile, new_profile))
        scope = {(doc["manufacturer"], doc["family"]) for doc in (before, after) if doc is not None}
        if len(scope) != 1:
            raise DeviceCatalogIntegrityError("changed manufacturer display ownership")
        vendor, family = next(iter(scope))
        keys = {k for k in exact if (current[k].vendor, current[k].family) == (vendor, family)}
        keys |= {k for k in removed if (old[k].vendor, old[k].family) == (vendor, family)}
        mutable = {k[1] for k in keys}
        old_bindings = before["bindings"] if before else {}
        new_bindings = after["bindings"] if after else {}
        for document, bindings in ((before, old_bindings), (after, new_bindings)):
            if document is not None and document["binding_count"] != len(bindings):
                raise DeviceCatalogIntegrityError("manufacturer display binding count mismatch")
        retained = {name: group for name, group in old_bindings.items() if name.casefold() not in mutable}
        if (not keys or retained != {name: group for name, group in new_bindings.items()
                                    if name.casefold() not in mutable}
                or any(name.casefold() in {k[1] for k in removed} for name in new_bindings)
                or (before and after and retained and
                    ({k: v for k, v in before.items() if k not in ("bindings", "binding_count", "groups")} !=
                     {k: v for k, v in after.items() if k not in ("bindings", "binding_count", "groups")}
                     or any(before["groups"].get(group) != after["groups"].get(group)
                            for group in retained.values())))):
            raise DeviceCatalogIntegrityError("collateral manufacturer display changes")
        resolver = ManufacturerDeviceBasicResolver.from_file(new_profile) if after else None
        for key in keys:
            if key in changed:
                raise DeviceCatalogIntegrityError("ambiguous changed manufacturer display")
            changed[key] = resolver
        known.add(path)
    return known, changed


def validate_accepted_catalog_delta(base_manifest: Path, manifest: Path, changed_sources: set[str]) -> dict[str, Any]:
    """Verify accepted data against the independently selected Git predecessor.

    The caller determines changed source paths from the actual Git trees, never
    from the candidate's qualification data. Publication remains read-only.
    """
    from plasma_web.catalog_product_projection import project_product_qualification

    base_manifest, manifest = Path(base_manifest), Path(manifest)
    previous = DeviceCatalog.from_manifest(base_manifest)
    catalog = DeviceCatalog.from_manifest(manifest)
    old = {_identity(row): row for row in previous.records}
    current = {_identity(row): row for row in catalog.records}
    before_results = _read_accepted_results(base_manifest, previous)
    if old.keys() != before_results.keys():
        raise DeviceCatalogIntegrityError("accepted base does not cover the canonical exact catalog")
    removed = old.keys() - current.keys()
    if any(before_results[key][4]["catalog_level"] == 3 for key in removed):
        raise DeviceCatalogIntegrityError("L3 revision requires separately authorized revocation")
    results = _read_accepted_results(manifest, catalog)
    if current.keys() != results.keys():
        raise DeviceCatalogIntegrityError("accepted data does not cover the canonical exact catalog")
    for identity, entries in ((old, before_results), (current, results)):
        for key, row in identity.items():
            if entries[key][:3] != (row.identifier, row.family.casefold(), _accepted_identity_digest(row)):
                raise DeviceCatalogIntegrityError(f"accepted exact identity lock drift: {key}")

    added = current.keys() - old.keys()
    changed = {key for key in current.keys() & old.keys() if results[key] != before_results[key]}
    for key in sorted(added | changed):
        expected_stamp = None if key in added else before_results[key][3]["source_revision_sha256"]
        if results[key][3]["source_revision_sha256"] != expected_stamp:
            raise DeviceCatalogIntegrityError("Exact source revision stamp mismatch")
    touched = set(changed_sources)
    old_root, new_root = base_manifest.parents[3], manifest.parents[3]
    changed_exact = set()
    display_sources = {}
    canonical = manifest.relative_to(new_root).as_posix()
    if canonical in touched or added or removed:
        owned, changed_exact, withdrawn = _canonical_input_delta(base_manifest, manifest, old, current, touched)
        if withdrawn != removed:
            raise DeviceCatalogIntegrityError("unauthenticated Exact withdrawal")
        touched -= owned
        displays, display_sources = _canonical_display_delta(
            old_root, new_root, old, current, changed_exact, removed, touched)
        touched -= displays
    from catalog.qualification.backend_source_reference import load_pinned_upstream
    engine = load_pinned_upstream(new_root) if changed_exact else None
    if changed_exact:
        from collections import defaultdict
        authority_hosts = defaultdict(set)
        known_routes = set()
        fallback_hosts = defaultdict(set)
        for row in old.values():
            if row.mapping_status == "mapped":
                known_routes.add((row.vendor, row.family, row.subfamily, row.base_device, row.target_config))
            source = urlsplit(row.source_authority or "")
            if source.scheme == "https" and source.hostname and source.username is None and source.password is None:
                authority_hosts[row.vendor].add(source.hostname.removeprefix("www."))
            else:
                link = re.search(r"https://[^;|\s]+", row.source_reference or "")
                if link:
                    parsed = urlsplit(link.group())
                    if parsed.hostname and parsed.username is None and parsed.password is None:
                        fallback_hosts[row.vendor].add(parsed.hostname.removeprefix("www."))
    original_mcp = {}
    # Register the original identity source as evidence, not a new route.
    # The new archive cannot change the predecessor identity or its route owner.
    saml_owner, saml_original = _MICROCHIP_ORIGINAL_IDENTITIES["SAML1X"]
    if saml_original in touched:
        from catalog.qualification.data_qualification import locked_csv
        source = locked_csv(new_root, saml_original, _SAML1X_ORIGINAL_BLOB)
        trusted = {old[k].identifier: (old[k], proof) for k, (_, _, _, proof, q) in before_results.items()
                   if q["catalog_level"] == 1 and old[k].vendor == "Microchip" and old[k].family == "SAML1X"
                   and _candidate_binding_has_locked_owner(proof["binding"], saml_owner, old_root)}
        if not source or source.keys() != trusted.keys() or saml_owner in touched:
            raise DeviceCatalogIntegrityError("original SAML1X identity archive lacks trusted Exact ownership")
        for name, (row, _) in trusted.items():
            _validate_exact_identity_source(row, row, set(), set(), None, mcp_identity=source[name])
        touched.remove(saml_original)
    # _read_accepted_results has independently authenticated every original
    # lock on both sides. A new Engine build does not touch any Exact result.
    touched.discard(_ENGINE_PIN_PATH)
    if _ENGINE_EVIDENCE_PATH in touched:
        # Reviewed packets name receipts in this file; those must stay as they are.
        kept, now = (json.loads((root / _ENGINE_EVIDENCE_PATH).read_bytes())["route_acceptance"]
                     for root in (old_root, new_root))
        if now["routes"] == kept["routes"] and kept["sources"].items() <= now["sources"].items():
            touched.remove(_ENGINE_EVIDENCE_PATH)
    if _L3_PATH in touched:
        # Every L3 record, old and new, is proved again by the current reader.
        keys, evidence = _verified_l3_additions(old_root, new_root, before_results, results, current)
        changed -= keys
        touched -= {_L3_PATH} | evidence
    load_scope, refreshed = (), {}
    if touched or changed_exact:
        from catalog.qualification.data_qualification import affected_source_qualification, qualification_dependency_owners
        from catalog.qualification.programming_qualification import qualification_source_bindings

        standalone = tuple(qualification_source_bindings(catalog, new_root))
        ci_consumers = touched & _CATALOG_CI_CONSUMERS
        if ci_consumers:
            # Test/report status does not override a manifest, receipt or
            # engineering dependency on either side of the Delta.
            for entries in (before_results, results):
                for entry in entries.values():
                    proof = entry[3]
                    ci_consumers.difference_update(proof["data"])
                    ci_consumers.discard(proof["binding"].partition("@")[0])
            for root, manifest_path, identity in ((old_root, base_manifest, previous), (new_root, manifest, catalog)):
                for item in json.loads(manifest_path.read_bytes())["sources"]:
                    source = (manifest_path.parent / item["path"]).resolve()
                    ci_consumers.discard(source.relative_to(root).as_posix())
                owners = {(r.vendor, r.family) for r in identity.records if r.identity_state == "IDENTIFIED"}
                ci_consumers.difference_update(
                    qualification_dependency_owners(lambda path: (root / path).read_bytes(), owners))
            for paths, *_ in (*standalone, *qualification_source_bindings(previous, old_root)):
                ci_consumers.difference_update(paths)
            touched -= ci_consumers
        prior = []
        for paths, _, _, _ in standalone:
            if not touched.intersection(paths):
                continue
            # Use the predecessor's actual accepted binding, not the current
            # registration code run against retired engineering inputs.
            primary = paths[0]
            members = [
                (old[k].vendor, old[k].identifier) for k, (_, _, _, proof, _) in before_results.items()
                if primary in proof["data"] or proof["binding"].partition("@")[0] == primary
            ]
            if members:
                prior.append((tuple(sorted(paths)), sorted(members)))
        load_scope, refreshed = affected_source_qualification(
            old_root, new_root, previous, catalog, touched, prior,
            identity_changes={(current[k].vendor, current[k].identifier) for k in changed_exact},
            identity_sources=changed_sources - touched)

    proven = set().union(*(exact for exact, _, _, _ in load_scope))
    affected = {key for key, row in current.items() if (row.vendor, row.identifier) in proven} | changed_exact
    for key in changed - affected:
        paths = refreshed.get((current[key].vendor, current[key].identifier), set())
        _, _, _, prior_proof, prior_q = before_results[key]
        _, _, _, proof, q = results[key]
        if (q != prior_q or proof["binding"] != prior_proof["binding"]
                or proof["data"].keys() != prior_proof["data"].keys()
                or any(path not in paths and digest != proof["data"][path]
                       for path, digest in prior_proof["data"].items())):
            raise DeviceCatalogIntegrityError("stored result changed without applicable engineering evidence")
    if any(before_results[k][4]["catalog_level"] == 3 for k in affected & old.keys()):
        raise DeviceCatalogIntegrityError("L3 revision requires separately authorized revocation")
    report = {
        "qualified": [],
        "unchanged": len((old.keys() & current.keys()) - affected),
        "software_provider_initializations": sum(
            load is not None and not candidate for _, load, candidate, _ in load_scope),
        "candidate_route_initializations": sum(
            load is not None and candidate for _, load, candidate, _ in load_scope),
    }
    if removed:
        report["withdrawn"] = [[old[k].vendor, old[k].identifier] for k in sorted(removed)]
    if not (added or affected):
        return report

    from catalog.qualification.programming_qualification import ProgrammingQualificationRegistry

    providers, candidates = [], []
    dependency_paths, candidate_owners = {}, {}
    for exact, load, candidate, paths in load_scope:
        for vendor, icpn in exact:
            key = (vendor.casefold(), icpn.casefold())
            if key in dependency_paths:
                raise DeviceCatalogIntegrityError("overlapping qualified Exact source bindings")
            dependency_paths[key] = set(paths)
        if load is None:
            continue
        binding = load()
        if candidate:
            candidates.append(binding)
            for vendor, icpn in exact:
                key = (vendor.casefold(), icpn.casefold())
                if key in current and binding.lookup(current[key]) is not None:
                    candidate_owners[key] = paths[0]  # The first path is the standalone route owner.
        else:
            if not set(binding.reviewed_exact_keys) <= exact:
                raise DeviceCatalogIntegrityError("actual Provider Exact scope differs from locked source")
            providers.append(binding)
    scoped = DeviceCatalog((current[k] for k in sorted(added | affected)), status="production")
    registry = ProgrammingQualificationRegistry(scoped, tuple(providers), candidate_registries=tuple(candidates))
    nxp_display = None
    for key in sorted(added | affected):
        row = current[key]
        q = registry.describe(row.vendor, row.identifier)
        proof = results[key][3]
        old_proof, prior_q = before_results[key][3:] if key in old else ({}, {})
        new_candidate = False
        retained_microchip_mcp = (key in changed_exact and key not in dependency_paths
                              and prior_q.get("catalog_level") == 1 and q["catalog_level"] == 0
                              and _retained_microchip_exact_route(row, old[key], proof, old_proof,
                                                              changed_sources, new_root))
        if retained_microchip_mcp:
            q = {**prior_q, "route_evidence": "backend_candidate_registry"}
        if q["catalog_level"] >= 2:
            permitted = dependency_paths.get(key, set())
            prior_files = set(old_proof.get("data", ()))
            current_files = set(proof["data"])
            matched = (current_files & permitted) - {"release/plasma-openocd-engine.json",
                                                       "release/plasma-openocd-engine-artifacts.json"}
            if (proof["binding"] != q["registry_id"] or not matched
                    or not current_files - prior_files <= permitted
                    or not prior_files <= current_files):
                raise DeviceCatalogIntegrityError("stored source proof differs from qualified Exact binding")
        else:
            if not row.target_config and q.get("route_evidence"):
                # Existing candidate Registry established the route independently.
                CatalogSqliteShadowRepository._validate_publication(
                    row, {**q, "route_evidence": row.source_reference})
            else:
                CatalogSqliteShadowRepository._validate_publication(row, q)
            verified = dependency_paths.get(key, set())
            promoted_route = (prior_q.get("catalog_level") == 0 and q["catalog_level"] == 1
                              and q.get("route_evidence") == "backend_candidate_registry")
            if promoted_route:
                path, sep, digest = proof["binding"].partition("@")
                if not sep or path not in verified or proof["data"].get(path) != digest:
                    raise DeviceCatalogIntegrityError("stored candidate binding differs from verified route evidence")
            if not old_proof and q["catalog_level"] == 1 and q.get("route_evidence") == "backend_candidate_registry":
                new_candidate = (not proof["data"] and _candidate_binding_matches_source(
                    proof["binding"], candidate_owners.get(key), changed_sources, new_root))
                if not new_candidate:
                    raise DeviceCatalogIntegrityError("stored candidate binding differs from verified route evidence")
            if (not old_proof and not new_candidate and (proof["data"] or proof["binding"])
                    or old_proof and (set(proof["data"]) - set(old_proof["data"])) - verified
                    or prior_q.get("catalog_level", 0) >= 2 and (not verified or proof["binding"])
                    or old_proof and prior_q["catalog_level"] < 2 and not promoted_route
                    and proof["binding"] != old_proof["binding"]):
                raise DeviceCatalogIntegrityError("unproved lower-level source evidence change")
        expected_display = prior_q.get("product_display")
        if (prior_q.get("catalog_level") == 0 and q["catalog_level"] == 1
                and q.get("route_evidence") == "backend_candidate_registry" and row.vendor == "NXP"):
            # A newly visible Exact also exposes its independent manufacturer evidence.
            from catalog.qualification.nxp_manufacturer_device_evidence import (
                EVIDENCE_RELATIVE_PATH, EXPECTED_FAMILIES, NXPManufacturerDeviceEvidence,
            )
            if row.family in EXPECTED_FAMILIES:
                if nxp_display is None:
                    nxp_display = NXPManufacturerDeviceEvidence.from_file(new_root / EVIDENCE_RELATIVE_PATH)
                from plasma_web.catalog_product_projection import project_product_display
                expected_display = project_product_display(row, {
                    **(expected_display or {}), "nxp_manufacturer_device_profile": nxp_display.resolve_exact(row),
                })
        if key in changed_exact:
            # A validated exact Provider result already proves its locked
            # Manufacturer/route applicability. Simpler L0/L1 inputs must
            # independently prove their own official identity and route.
            if q["catalog_level"] < 2:
                mcp_identity = None
                # MCP Exact identity is also valid at L0. It must match the
                # predecessor's independent original index, not a route or URL
                # inferred from the candidate order code.
                new_mcp_identity = (key in added and q["catalog_level"] == 0
                                    and "original_response_sha256=" in (row.source_reference or ""))
                if row.vendor == "Microchip" and (new_candidate or retained_microchip_mcp or new_mcp_identity):
                    mcp_identity = _original_mcp_identity(old_root, row.family, row.identifier, original_mcp)
                _validate_exact_identity_source(
                    row, old.get(key), authority_hosts[row.vendor] or fallback_hosts[row.vendor],
                    known_routes, engine, mcp_identity=mcp_identity)
            from catalog.qualification.backend_source_reference import backend_source_reference
            from catalog.qualification.openocd_provider_registry import mapped_source_description
            from catalog.research.manufacturer_device_basic import _registry_for_root
            from plasma_web.catalog_product_projection import project_product_display

            # Keep exact-specific display proof only while the underlying
            # route/identity remains applicable; recompute mapped metadata
            # and manufacturer bounds from their own existing inputs.
            prior_row = old.get(key)
            same_display_identity = prior_row is not None and all(
                getattr(row, field) == getattr(prior_row, field) for field in
                ("vendor", "family", "subfamily", "base_device", "package", "pin_count",
                 "flash_size", "target_config", "mapping_status", "temperature_grade"))
            display = dict(expected_display or {}) if same_display_identity else {}
            resolver = (display_sources[key] if key in display_sources
                        else _registry_for_root(str(new_root / "data/ic-support")))
            basic = resolver.resolve_exact(
                row.identifier, manufacturer=row.vendor, family=row.family, series=row.subfamily,
                base_device=row.base_device, package=row.package, pin_count=row.pin_count,
                flash_size=row.flash_size, temperature_grade=row.temperature_grade) if resolver else None
            display["manufacturer_device_basic_profile"] = (
                basic.to_payload() if basic is not None and q["catalog_level"] >= 1 else None)
            if row.mapping_status == "mapped":
                display["backend_source_reference"] = backend_source_reference(row, None, engine)
                display["backend_providers"] = [mapped_source_description(row, engine)]
            display.setdefault("backend_providers", [])
            expected_display = project_product_display(row, display)
            if new_candidate:
                from catalog.catalog_engineering_display import prepare_product_display
                expected_display = project_product_display(row, prepare_product_display(row, q))
        projected = project_product_qualification(row, q)
        projected["product_display"] = expected_display
        if projected != results[key][4]:
            raise DeviceCatalogIntegrityError(f"stored qualification differs from exact source verification: {key}")
        report["qualified"].append([row.vendor, row.identifier])
    return report


def publish_product_catalog(manifest_path: Path, target: Path, *, actor: str) -> str:
    """Project reviewed, committed catalog results into a fresh Product v5 database."""
    from plasma_web.catalog_product_projection import project_product_record, project_product_qualification
    from catalog.qualification.physical_compatibility import get_default_physical_compatibility_registry
    from catalog.qualification.family_ready import get_default_family_ready_registry

    if not isinstance(actor, str) or not actor.strip():
        raise DeviceCatalogIntegrityError("publisher actor required")
    target = Path(target)
    if target.exists():
        raise DeviceCatalogIntegrityError("product artifact target already exists")
    path = Path(manifest_path)
    catalog = DeviceCatalog.from_manifest(path)
    accepted = _read_accepted_results(path, catalog)
    physical = get_default_physical_compatibility_registry()
    family_ready = get_default_family_ready_registry()
    raw_physical = physical.exact_keys | family_ready.exact_keys
    seen_physical = set()
    rows = []
    for record in catalog.records:
        key = _identity(record)
        entry = accepted.pop(key, None)
        if entry is None or entry[:3] != (record.identifier, record.family.casefold(), _accepted_identity_digest(record)):
            raise DeviceCatalogIntegrityError(f"missing or stale accepted qualification: {key}")
        _, _, _, proof, q = entry
        if q["catalog_level"] >= 2 and not proof["data"]:
            raise DeviceCatalogIntegrityError(f"qualified result missing source evidence: {key}")
        if q["catalog_level"] == 3 or key in raw_physical:
            raw = {**q, "verified_configurations": physical.verified_for(*key),
                   "family_ready": family_ready.for_exact(*key)}
            if project_product_qualification(record, raw) != q:
                raise DeviceCatalogIntegrityError(f"accepted L3 differs from locked source evidence: {key}")
            seen_physical.add(key)
        published_record = replace(record, catalog_revision_sha256=proof["source_revision_sha256"])
        rows.append((*key, _encoded(asdict(project_product_record(published_record))), _encoded(q)))
    if accepted or seen_physical != raw_physical:
        raise DeviceCatalogIntegrityError("accepted result or L3 evidence without matching Exact identity")
    return CatalogSqliteShadowRepository._write_product_artifact(
        target, CatalogSqliteShadowRepository._metadata(catalog), rows,
        actor=actor, action="PRODUCT_EXPORT",
    )
