"""CQES product projection: exact qualification parity without engineering files."""
from __future__ import annotations

import json
import re
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from plasma_web.catalog_product_projection import project_product_qualification, project_product_record, validate_product_qualification
from catalog.catalog_engineering_repository import _read_accepted_results, validate_accepted_catalog_delta
from plasma_web.device_catalog import DeviceCatalogIntegrityError, default_catalog_manifest_path, get_default_device_catalog
from catalog.qualification.family_ready import get_default_family_ready_registry
from catalog.qualification.physical_compatibility import get_default_physical_compatibility_registry
from software.python.tests.product_catalog_fixture import product_qualification, product_snapshot


def _source(record):
    # Read accepted software facts; include original HIL fields when testing
    # their redaction, rather than reconstructing every Provider qualification.
    q = deepcopy(product_snapshot().qualifications[(record.vendor.casefold(), record.identifier.casefold())])
    q["verified_configurations"] = get_default_physical_compatibility_registry().verified_for(
        record.vendor, record.identifier)
    q["family_ready"] = get_default_family_ready_registry().for_exact(record.vendor, record.identifier)
    return q


def test_page_bank_variant_projection_rejects_gap_alias_and_bad_mode() -> None:
    from plasma_web.catalog_product_projection import project_page_bank_variants
    geometry = {"main_flash_start": "0x08000000", "main_flash_size_bytes": 128 * 1024,
                "erase_unit": "page", "program_unit": "doubleword", "program_unit_bytes": 8,
                "variants": [
                    {"bank_mode": "single", "dbank": 0, "erase_unit_bytes": 4096, "page_count": 32,
                     "banks": [{"bank": 1, "start": "0x08000000", "size_bytes": 131072,
                                "page_count": 32, "first_page_index": 0}]},
                    {"bank_mode": "dual", "dbank": 1, "erase_unit_bytes": 2048, "page_count": 64,
                     "banks": [{"bank": 1, "start": "0x08000000", "size_bytes": 65536,
                                "page_count": 32, "first_page_index": 0},
                               {"bank": 2, "start": "0x08040000", "size_bytes": 65536,
                                "page_count": 32, "first_page_index": 32}]}]}
    assert project_page_bank_variants(geometry) == geometry["variants"]
    for field, bad in (("start", "0x08010000"), ("first_page_index", 0),
                       ("size_bytes", 131072), ("bank", True)):
        tamper = deepcopy(geometry)
        tamper["variants"][1]["banks"][1][field] = bad
        with pytest.raises(DeviceCatalogIntegrityError, match="DBANK"):
            project_page_bank_variants(tamper)
    for bad in (False, 0, None, "1"):
        tamper = deepcopy(geometry)
        tamper["variants"][1]["dbank"] = bad
        with pytest.raises(DeviceCatalogIntegrityError, match="DBANK"):
            project_page_bank_variants(tamper)
    tamper = deepcopy(geometry)
    tamper["erase_unit_bytes"] = 2048
    with pytest.raises(DeviceCatalogIntegrityError, match="DBANK"):
        project_page_bank_variants(tamper)


def test_current_canonical_catalog_product_projection() -> None:
    catalog = get_default_device_catalog()
    product = product_snapshot()
    results = _read_accepted_results(default_catalog_manifest_path(), catalog)
    assert product.catalog.size == catalog.size == len(results)
    assert product.qualifications.keys() == results.keys()
    for key, (_, _, _, proof, source) in results.items():
        record = catalog.resolve(*key)
        published = product.catalog.resolve(*key)
        assert record is not None and published == project_product_record(
            replace(record, catalog_revision_sha256=proof["source_revision_sha256"]))
        assert product.qualifications[key] == source
        assert source["execution_authorized"] is False


def test_git_delta_noop_does_not_start_software_qualification(monkeypatch) -> None:
    from catalog.qualification import programming_qualification

    def forbidden(*args, **kwargs):
        raise AssertionError("a Git Catalog no-op must not initialize qualification")

    monkeypatch.setattr(programming_qualification, "ProgrammingQualificationRegistry", forbidden)
    monkeypatch.setattr(programming_qualification, "qualification_source_bindings", forbidden)
    path = default_catalog_manifest_path()
    result = validate_accepted_catalog_delta(path, path, set())
    assert result == {"qualified": [], "unchanged": get_default_device_catalog().size,
                      "software_provider_initializations": 0, "candidate_route_initializations": 0}


def test_git_delta_rejects_unknown_engineering_input_before_provider(monkeypatch) -> None:
    from catalog.qualification import programming_qualification

    def forbidden(*args, **kwargs):
        raise AssertionError("source scope must be proven before qualification")

    monkeypatch.setattr(programming_qualification, "ProgrammingQualificationRegistry", forbidden)
    path = default_catalog_manifest_path()
    with pytest.raises(DeviceCatalogIntegrityError, match="unproved Exact ownership"):
        validate_accepted_catalog_delta(path, path, {"data/unclassified-engineering-input.json"})


def test_git_delta_ci_consumers_reuse_existing_results(monkeypatch) -> None:
    from catalog.catalog_engineering_repository import _CATALOG_CI_CONSUMERS
    from catalog.qualification import programming_qualification

    def forbidden(*args, **kwargs):
        raise AssertionError("CI consumers must not initialize qualification")

    monkeypatch.setattr(programming_qualification, "ProgrammingQualificationRegistry", forbidden)
    path = default_catalog_manifest_path()
    assert validate_accepted_catalog_delta(path, path, _CATALOG_CI_CONSUMERS) == {
        "qualified": [], "unchanged": get_default_device_catalog().size,
        "software_provider_initializations": 0,
        "candidate_route_initializations": 0,
    }


def test_consumer_cannot_disguise_a_claimed_qualification_input(monkeypatch) -> None:
    from catalog.qualification import programming_qualification

    module = "data/ic-support/coverage_inventory.py"
    def forbidden(*args, **kwargs):
        raise AssertionError("Unproved dependencies must stop before provider loading")
    # A claimed global input cannot proceed through the consumer-only path.
    import catalog.qualification.data_qualification as data
    original = data.qualification_dependency_owners
    def with_claim(*args):
        return {**original(*args), module: ("shared", ())}
    monkeypatch.setattr(data, "qualification_dependency_owners", with_claim)
    monkeypatch.setattr(programming_qualification, "ProgrammingQualificationRegistry", forbidden)
    path = default_catalog_manifest_path()
    with pytest.raises(DeviceCatalogIntegrityError, match="unproved Exact ownership"):
        validate_accepted_catalog_delta(path, path, {module})


def test_new_candidate_binding_requires_actual_blob_and_exact_scope(tmp_path) -> None:
    from catalog.catalog_engineering_repository import _candidate_binding_matches_source
    from plasma_web.device_catalog import _git_blob_sha

    path = "data/catalog-route.json"
    (tmp_path / path).parent.mkdir()
    source = tmp_path / path
    source.write_bytes(b'{}')
    sha = _git_blob_sha(source.read_bytes())
    binding = f"{path}@{sha}"
    # Both paths can be changed inputs of this Exact, but only its registered
    # route owner may be named as the binding.
    dependency = "data/route-shared-dependency.json"
    (tmp_path / dependency).write_bytes(b'{"dependency":true}')
    dependency_sha = _git_blob_sha((tmp_path / dependency).read_bytes())
    changed = {path, dependency}
    assert _candidate_binding_matches_source(binding, path, changed, tmp_path)
    assert not _candidate_binding_matches_source(
        f"{dependency}@{dependency_sha}", path, changed, tmp_path)
    assert not _candidate_binding_matches_source(binding, None, {path}, tmp_path)
    assert not _candidate_binding_matches_source(binding, path, set(), tmp_path)
    assert not _candidate_binding_matches_source(f"{path}@{'0' * 40}", path, {path}, tmp_path)
    source.write_bytes(b'{"different":true}')
    assert not _candidate_binding_matches_source(binding, path, {path}, tmp_path)

    # Catalog export omits Python modules. Hash the installed package resource.
    from importlib.resources import files
    name = "nxp_mcxn_route_evidence.py"
    path = f"catalog/qualification/{name}"
    digest = _git_blob_sha(files("catalog.qualification").joinpath(name).read_bytes())
    assert _candidate_binding_matches_source(f"{path}@{digest}", path, {path}, tmp_path)
    assert not _candidate_binding_matches_source(f"{path}@{'0' * 40}", path, {path}, tmp_path)


@pytest.mark.parametrize("part", ("PIC32MX110F016B-I/ML", "ATSAML10D14A-MF"))
def test_retained_microchip_exact_route_requires_its_unchanged_locked_owner(part) -> None:
    from catalog.catalog_engineering_repository import (
        _MICROCHIP_ORIGINAL_IDENTITIES, _original_mcp_identity,
        _retained_microchip_exact_route, _validate_exact_identity_source,
    )
    from plasma_web.device_catalog import _git_blob_sha

    manifest = default_catalog_manifest_path()
    root = manifest.parents[3]
    catalog = get_default_device_catalog()
    exact = catalog.resolve("Microchip", part)
    proof = _read_accepted_results(manifest, catalog)[("microchip", exact.identifier.casefold())][3]
    candidate = replace(exact, source_reference=exact.source_reference +
                        f"; https://www.microchip.com/en-us/product/{exact.base_device}")
    identity = _original_mcp_identity(root, exact.family, exact.identifier, {})
    _validate_exact_identity_source(candidate, exact, set(), set(), None, mcp_identity=identity)
    assert _retained_microchip_exact_route(candidate, exact, proof, proof, set(), root)

    # A valid blob identifies file bytes, not the authority to review this order.
    other_family = "PIC32MX" if exact.family == "SAML1X" else "SAML1X"
    wrong_path, _ = _MICROCHIP_ORIGINAL_IDENTITIES[other_family]
    guard_path = "catalog/qualification/microchip_phase1_admission_guard.py"
    wrong = {**proof, "binding": f"{wrong_path}@{_git_blob_sha((root / wrong_path).read_bytes())}"}
    assert not _retained_microchip_exact_route(candidate, exact, wrong, proof, set(), root)
    assert not _retained_microchip_exact_route(candidate, exact, wrong, wrong, set(), root)
    assert not _retained_microchip_exact_route(
        replace(candidate, base_device=exact.base_device + "OTHER"), exact, proof, proof, set(), root)
    assert not _retained_microchip_exact_route(candidate, exact, proof, proof, {guard_path}, root)
    with pytest.raises(DeviceCatalogIntegrityError, match="original locked Exact record"):
        _validate_exact_identity_source(
            candidate, exact, set(), set(), None,
            mcp_identity={**identity, "original_mcp_response_sha256_refs": "0" * 64})
    assert not _retained_microchip_exact_route(
        replace(candidate, source_reference=candidate.source_reference.replace(
            "www.microchip.com", "www.microchip.example")), exact, proof, proof, set(), root)


def test_new_mcp_candidate_must_match_original_locked_exact_base_and_digest() -> None:
    from catalog.catalog_engineering_repository import _validate_exact_identity_source
    from catalog.qualification.data_qualification import locked_csv
    from catalog.qualification.microchip_phase1_admission_guard import PIC32_SOURCE_INDEX_BLOB

    root = default_catalog_manifest_path().parents[3]
    original = locked_csv(root, "data/device-catalog/research/microchip-phase1-remaining2441-exact-identity-v1.csv",
                          PIC32_SOURCE_INDEX_BLOB)
    record = original["ATSAMC20E15A-ANT"]
    template = next(row for row in get_default_device_catalog().records if row.vendor == "Microchip")
    exact, base = record["icpn"], record["base_device"]
    digest = record["original_mcp_response_sha256_refs"].split("|")[0]
    other = next(r for r in original.values() if r["base_device"] != base
                 and digest not in r["original_mcp_response_sha256_refs"].split("|"))
    other_digest = other["original_mcp_response_sha256_refs"].split("|")[0]

    def verify(order=exact, device=base, sha=digest, identity=record, stress=""):
        row = replace(template, identifier=order, base_device=device, target_config="", mapping_status="no_mapping",
                      source_authority="Microchip Technology official",
                      source_reference=f"partNumber={order}; basePartNumber={device}; "
                                       f"original_response_sha256={sha}; "
                                       f"https://www.microchip.com/en-us/product/{device}{stress}")
        _validate_exact_identity_source(row, None, {"microchip.com"}, set(), {}, mcp_identity=identity)

    verify()
    for change in (
        {"order": other["icpn"]}, {"device": other["base_device"]}, {"sha": other_digest},
        {"identity": {}}, {"stress": f"; original_response_sha256={digest}"},
    ):
        with pytest.raises(DeviceCatalogIntegrityError, match="original locked Exact record"):
            verify(**change)



def test_mcp_exact_identity_can_admit_l0_without_a_programming_route(tmp_path, monkeypatch) -> None:
    import csv
    import hashlib

    from catalog.catalog_engineering_repository import _accepted_identity_digest
    from catalog.qualification.programming_qualification import (
        ProgrammingQualificationRegistry, _k10_m100_qualification_sources,
    )
    from plasma_web.catalog_product_projection import project_product_display
    from plasma_web.device_catalog import ADMITTED_CANONICAL_FIELDS, DeviceCatalog, _git_blob_sha

    manifest = default_catalog_manifest_path()
    root = manifest.parents[3]
    rel = manifest.relative_to(root)
    actual = json.loads(manifest.read_bytes())
    reviewed = next(x for x in actual["sources"] if x["family"] == "SAML1X")
    source_dir = "data/device-catalog/research/"
    archive = source_dir + "microchip-phase1-remaining2441-exact-identity-v1.csv"
    shared = sorted({name for paths, _ in _k10_m100_qualification_sources(root) for name in paths})
    for target in (tmp_path / "before", tmp_path / "after"):
        for name in (archive, *shared, "data/ic-support/device-basic/stm32g0-device-basic-v1.json",
                     (manifest.parent / reviewed["path"]).resolve().relative_to(root).as_posix(),
                     "data/device-catalog/production/accepted/microchip/saml1x.json"):
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((root / name).read_bytes())
        methods = target / "data/device-catalog/qualification/manifest.json"
        methods.parent.mkdir(parents=True)
        methods.write_text('{"schema_version":1,"families":[]}', encoding="utf-8")
        (target / rel).write_text(json.dumps({**actual, "sources": [reviewed]}), encoding="utf-8")
    before, after = (tmp_path / side / rel for side in ("before", "after"))
    exact, base = "ATSAMC20E15A-ANT", "ATSAMC20E15A"
    with (root / archive).open(newline="", encoding="utf-8") as f:
        receipt = next(x for x in csv.DictReader(f) if x["icpn"] == exact)
    path = after.parent.parent / "research" / "samc20-acceptance-probe.csv"
    shard = after.parent / "accepted/microchip/samc20.json"

    def verify(digest, *, stamp=None, reject_before_provider=False):
        with path.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=ADMITTED_CANONICAL_FIELDS)
            w.writeheader()
            w.writerow(dict.fromkeys(ADMITTED_CANONICAL_FIELDS, "") | {
                "manufacturer": "Microchip", "icpn": exact, "base_device": base,
                "family": "SAMC20", "series": "SAMC20E", "package": "TQFP",
                "pin_count": "32", "flash_size": "32 KiB", "temperature_grade": "-40..105 C",
                "mapping_status": "no_mapping", "source_authority": "Microchip Technology official",
                "source_type": "microchip_official_mcp_exact_ordering",
                "verification_status": "verified_microchip_mcp_exact_ordering",
                "source_reference": f"partNumber={exact}; basePartNumber={base}; "
                                    f"original_response_sha256={digest}; "
                                    f"https://www.microchip.com/en-us/product/{base}",
            })
        data = path.read_bytes()
        added = dict(manufacturer="Microchip", family="SAMC20", path="../research/" + path.name,
                     row_count=1, git_blob_sha=_git_blob_sha(data), sha256=hashlib.sha256(data).hexdigest())
        after.write_text(json.dumps({**actual, "sources": [reviewed, added]}), encoding="utf-8")
        row = DeviceCatalog.from_manifest(after).resolve("Microchip", exact)
        previous = DeviceCatalog.from_manifest(before)
        registry = ProgrammingQualificationRegistry(DeviceCatalog((row,), status="production"), ())
        result = project_product_qualification(row, registry.describe("Microchip", exact))
        assert result["catalog_level"] == 0 and not result["execution_authorized"]
        proof = dict(binding="", data={}, source_revision_sha256=stamp)
        display = project_product_display(row, {"backend_providers": []})
        shard.write_text(json.dumps([[result, proof, [[exact, _accepted_identity_digest(row), display]]]]),
                         encoding="utf-8")
        with monkeypatch.context() as patch:
            if reject_before_provider:
                from catalog.qualification import programming_qualification

                def forbidden(*args, **kwargs):
                    pytest.fail("invalid provenance reached qualification scope or initialization")

                patch.setattr(programming_qualification, "qualification_source_bindings", forbidden)
                patch.setattr(programming_qualification, "ProgrammingQualificationRegistry", forbidden)
            report = validate_accepted_catalog_delta(before, after, {rel.as_posix(), source_dir + path.name})
        assert report == dict(qualified=[["Microchip", exact]], unchanged=previous.size,
                              software_provider_initializations=0, candidate_route_initializations=0)

    identity_digest = receipt["original_mcp_response_sha256_refs"]
    verify(identity_digest)
    aggregate = DeviceCatalog.from_manifest(after).revision_sha256
    for stamp in ("f" * 64, aggregate, identity_digest):
        with pytest.raises(DeviceCatalogIntegrityError, match="Exact source revision stamp mismatch"):
            verify(identity_digest, stamp=stamp, reject_before_provider=True)
    for stamp in ("invalid", False):
        with pytest.raises(DeviceCatalogIntegrityError, match="missing stored qualification binding"):
            verify(identity_digest, stamp=stamp, reject_before_provider=True)
    with pytest.raises(DeviceCatalogIntegrityError, match="original locked Exact record"):
        verify("0" * 64)


@pytest.mark.parametrize(("original", "replacement"), [("a" * 64, None), (None, "a" * 64),
                                                        ("a" * 64, "b" * 64)])
def test_git_delta_rejects_restamping_an_existing_exact(tmp_path, monkeypatch, original, replacement) -> None:
    from catalog.qualification import programming_qualification

    def forbidden(*args, **kwargs):
        pytest.fail("restamping reached qualification scope or initialization")

    monkeypatch.setattr(programming_qualification, "qualification_source_bindings", forbidden)
    monkeypatch.setattr(programming_qualification, "ProgrammingQualificationRegistry", forbidden)
    manifest = default_catalog_manifest_path()
    raw = json.loads(manifest.read_bytes())
    source = next(entry for entry in raw["sources"] if entry["family"] == "LPC84X"
                  and entry["manufacturer"] == "NXP")
    shard = Path("accepted/nxp/lpc84x.json")
    manifests = []
    for side, stamp in (("prior", original), ("candidate", replacement)):
        target = tmp_path / side / manifest.relative_to(manifest.parents[3])
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps({**raw, "sources": [source]}))
        csv_path = target.parent / source["path"]
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        csv_path.write_bytes((manifest.parent / source["path"]).read_bytes())
        groups = json.loads((manifest.parent / shard).read_bytes())
        groups[0][1]["source_revision_sha256"] = stamp
        dst = target.parent / shard
        dst.parent.mkdir(parents=True)
        dst.write_text(json.dumps(groups))
        manifests.append(target)

    with pytest.raises(DeviceCatalogIntegrityError, match="Exact source revision stamp mismatch"):
        validate_accepted_catalog_delta(*manifests, set())


def test_git_delta_allows_real_order_without_peer_but_requires_source_and_route() -> None:
    from catalog.catalog_engineering_repository import _validate_exact_identity_source

    row = get_default_device_catalog().resolve("NXP", "LPC812M101JDH20J")
    engine = {"source_repository": "https://github.com/openocd-org/openocd.git", "source_commit": "a" * 40}
    route = "https://github.com/openocd-org/openocd/blob/" + "a" * 40 + "/tcl/target/lpc8xx.cfg"
    source = "https://www.nxp.com/webapp/chemical-content/LPC824M201JHI33E.html"
    new = replace(row, identifier="LPC824M201JHI33E", family="LPC82X", subfamily="LPC824",
                  base_device="LPC824M201JHI33", option_suffix=None, source_authority="https://www.nxp.com",
                  source_reference=f"{source}; {route}")
    _validate_exact_identity_source(new, None, {"nxp.com"}, set(), engine)
    with pytest.raises(DeviceCatalogIntegrityError, match="manufacturer identity"):
        _validate_exact_identity_source(replace(new, source_reference=source.replace("nxp.com", "fake.example")),
                                        None, {"nxp.com"}, set(), engine)
    with pytest.raises(DeviceCatalogIntegrityError, match="version-pinned route evidence"):
        _validate_exact_identity_source(replace(new, source_reference=source), None, {"nxp.com"}, set(), engine)
    _validate_exact_identity_source(replace(new, source_reference=source, mapping_status="no_mapping",
                                            target_config=""), None, {"nxp.com"}, set(), engine)


def test_git_delta_accepts_mcp_bound_base_product_link_but_not_unbound() -> None:
    from catalog.catalog_engineering_repository import _validate_exact_identity_source

    row = get_default_device_catalog().resolve("Microchip", "ATSAMC20E15A-ANT")
    engine = {"source_repository": "https://github.com/openocd-org/openocd.git", "source_commit": "a" * 40}
    fields = dict(re.findall(r"(?:^|[;\s])(\w+)=([^;\s]+)", row.source_reference))
    identity = {
        "manufacturer": "Microchip", "icpn": row.identifier,
        "base_device": row.base_device, "phase1_identity_status": "IDENTIFIED",
        "source_scope": "official_mcp_search_products_exact_partNumber_row",
        "official_material_source_uri": "https://api.microchip.com/mcp/resources",
        "original_mcp_response_sha256_refs": fields["original_response_sha256"],
    }
    # Trusted host is the reviewed manufacturer document hostname; the
    # product link host is its reviewed alias and names the MCP-bound base.
    _validate_exact_identity_source(row, None, {"ww1.microchip.com"}, set(), engine,
                                    mcp_identity=identity)
    unbound = replace(row, source_reference=row.source_reference.replace(
        "original_response_sha256=", "response_sha256="))
    with pytest.raises(DeviceCatalogIntegrityError, match="MCP candidate identity"):
        _validate_exact_identity_source(unbound, None, {"ww1.microchip.com"}, set(), engine,
                                        mcp_identity=identity)
    foreign = replace(row, source_reference=row.source_reference.replace(
        "www.microchip.com", "www.microchip.example"))
    with pytest.raises(DeviceCatalogIntegrityError, match="manufacturer identity"):
        _validate_exact_identity_source(foreign, None, {"ww1.microchip.com"}, set(), engine,
                                        mcp_identity=identity)


def test_git_delta_accepts_a_manifest_only_family_add_from_an_existing_source(tmp_path) -> None:
    from plasma_web.device_catalog import DeviceCatalog
    from catalog.catalog_engineering_repository import _canonical_input_delta

    source = default_catalog_manifest_path()
    raw = json.loads(source.read_bytes())
    original, added = (next(entry for entry in raw["sources"] if entry["family"] == family)
                       for family in ("LPC11UXX", "LPC11U2X"))
    relative = source.relative_to(source.parents[3])
    before, after = tmp_path / "before" / relative, tmp_path / "after" / relative
    for path, entries in ((before, [original]), (after, [original, added])):
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({**raw, "sources": entries}))
        for entry in (original, added):
            dst = path.parent / entry["path"]
            dst.parent.mkdir(exist_ok=True)
            dst.write_bytes((source.parent / entry["path"]).read_bytes())
    old, new = ({(row.vendor.casefold(), row.identifier.casefold()): row
                 for row in DeviceCatalog.from_manifest(path).records} for path in (before, after))
    paths, affected, withdrawn = _canonical_input_delta(before, after, old, new, {relative.as_posix()})
    assert paths == {relative.as_posix()}
    assert affected == new.keys() - old.keys()
    assert affected and {new[key].family for key in affected} == {"LPC11U2X"}
    assert not withdrawn


def test_withdrawal_rejects_collateral_display_changes(tmp_path) -> None:
    from catalog.catalog_engineering_repository import _canonical_display_delta

    manifest = default_catalog_manifest_path()
    record = get_default_device_catalog().resolve("STMicroelectronics", "STM32G0B1CET6")
    before, after = tmp_path / "old", tmp_path / "new"
    profile = "data/ic-support/device-basic/stm32g0-device-basic-v1.json"
    original = json.loads((manifest.parents[3] / profile).read_bytes())
    candidate = deepcopy(original)
    candidate["bindings"].pop(record.identifier)
    candidate["binding_count"] -= 1
    for root, display in ((before, original), (after, candidate)):
        (root / profile).parent.mkdir(parents=True)
        (root / profile).write_text(json.dumps(display))
    key = (record.vendor.casefold(), record.identifier.casefold())

    def verify():
        return _canonical_display_delta(before, after, {key: record}, {}, (), {key}, {profile})

    assert verify()[0] == {profile}
    unrelated_group = next(iter(candidate["bindings"].values()))
    candidate["groups"][unrelated_group]["ram_size"] = "1 KiB"
    (after / profile).write_text(json.dumps(candidate))
    with pytest.raises(DeviceCatalogIntegrityError, match="collateral manufacturer display"):
        verify()


def test_direct_hil_projection_preserves_result_not_receipts() -> None:
    catalog = get_default_device_catalog()
    record = catalog.resolve("STMicroelectronics", "STM32F103C8T6")
    source = _source(record)
    original = deepcopy(source)
    product = project_product_qualification(record, source)
    assert source == original
    assert product["catalog_level"] == 3
    assert product["ppu_readiness_source"] == "DIRECT_HIL"
    assert product["verified_configurations"]
    for approved, projected in zip(source["verified_configurations"], product["verified_configurations"]):
        assert projected["configuration_id"] == approved["configuration_id"]
        assert projected["engine"] == approved["engine"]
        assert "evidence" not in projected and "provenance" not in projected


def test_nested_evidence_is_not_serialized() -> None:
    catalog = get_default_device_catalog()
    record = catalog.resolve("STMicroelectronics", "STM32F103C8T6")
    source = _source(record)
    source["publication_evidence"] = {"source_path": "private/review.md"}
    source["provider"]["documentary_lock"] = {"sha256": "private-digest"}
    source["programming"]["flash_geometry"]["evidence"] = {"path": "private/manual.pdf"}
    source["operations"]["program"]["evidence"] = ["private/receipt.json"]
    result = project_product_qualification(record, source)
    assert "private/" not in json.dumps(result)
    assert "private-digest" not in json.dumps(result)


def test_sector_geometry_projection_preserves_variants_and_strips_nested_evidence() -> None:
    catalog = get_default_device_catalog()
    record = catalog.resolve("STMicroelectronics", "STM32F429ZGY6TR")
    source = _source(record)
    expected = deepcopy(source["programming"])
    assert expected["electrical"]["psize_program"] == "x16"
    assert expected["electrical"]["psize_erase"] == "x8"
    variants = source["programming"]["flash_geometry"]["variants"]
    assert {v["bank_mode"] for v in variants} == {"single", "dual"}
    variants[0]["evidence"] = {"path": "private/manual.pdf"}
    variants[1]["sectors"][0]["provenance"] = {"path": "private/receipt.json"}
    product = project_product_qualification(record, source)
    assert product["programming"] == expected
    validate_product_qualification(record, product)
    product["programming"]["flash_geometry"]["variants"][0]["sectors"][0]["evidence"] = {}
    with pytest.raises(DeviceCatalogIntegrityError, match="non-product fields"):
        validate_product_qualification(record, product)


def test_f7_sector_projection_preserves_ndbank_and_rejects_invalid_encoding() -> None:
    catalog = get_default_device_catalog()
    for size, expected in ((1024 * 1024, [1]), (2048 * 1024, [1, 0])):
        record, source = next(
            (record, source) for record in catalog.records
            if record.identifier.startswith(("STM32F765", "STM32F767"))
            and (source := _source(record)).get("programming")
            and source["programming"]["flash_geometry"]["main_flash_size_bytes"] == size
        )
        product = project_product_qualification(record, source)
        variants = product["programming"]["flash_geometry"]["variants"]
        assert [v["ndbank"] for v in variants] == expected
        assert product["programming"] == source["programming"]
        validate_product_qualification(record, product)
        for invalid in (0, 2, True, "1", None):
            if invalid is None:
                continue  # None is used for fixed single-bank families.
            changed = deepcopy(product)
            changed["programming"]["flash_geometry"]["variants"][0]["ndbank"] = invalid
            with pytest.raises(DeviceCatalogIntegrityError, match="invalid nDBANK"):
                validate_product_qualification(record, changed)


@pytest.mark.parametrize("changes", [
    {"execution_authorized": True},
    {"hardware_runtime_ready": True},
    {"catalog_level": 1},
    {"job_selectable": False},
    {"ppu_readiness_source": "FAMILY_DERIVED"},
    {"operations": {}},
])
def test_projection_rejects_inconsistent_results(changes) -> None:
    catalog = get_default_device_catalog()
    record = catalog.resolve("STMicroelectronics", "STM32F103C8T6")
    source = _source(record)
    source.update(changes)
    with pytest.raises(DeviceCatalogIntegrityError):
        project_product_qualification(record, source)

@pytest.mark.parametrize("mutation", [
    "wrong_icpn", "wrong_provider", "missing_configuration", "wrong_site",
    "failed_configuration", "invented_socket", "duplicate_configuration",
])
def test_product_read_validator_rejects_inconsistent_physical_configuration(mutation) -> None:
    catalog = get_default_device_catalog()
    record = catalog.resolve("STMicroelectronics", "STM32F103C8T6")
    product = project_product_qualification(record, _source(record))
    configurations = product["verified_configurations"]
    first = configurations[0]
    if mutation == "wrong_icpn":
        first["identity"]["icpn"] = "OTHER"
    elif mutation == "wrong_provider":
        first["engine"]["provider_id"] = "other"
    elif mutation == "missing_configuration":
        configurations.clear()
    elif mutation == "wrong_site":
        first["ppu_site"]["site_id"] = 0
    elif mutation == "failed_configuration":
        first["result"] = "FAILED"
    elif mutation == "invented_socket":
        product["socket_ready"] = True
    else:
        configurations.append(deepcopy(first))
    with pytest.raises(DeviceCatalogIntegrityError):
        validate_product_qualification(record, product)


def test_product_read_validator_rejects_embedded_engineering_fields() -> None:
    catalog = get_default_device_catalog()
    record = catalog.resolve("STMicroelectronics", "STM32F103C8T6")
    product = project_product_qualification(record, _source(record))
    product["verified_configurations"][0]["evidence"] = [{"path": "engineering/receipt.json"}]
    with pytest.raises(DeviceCatalogIntegrityError, match="non-product fields"):
        validate_product_qualification(record, product)


@pytest.mark.parametrize("mutation", ["provider", "profile", "erase", "anchor", "socket"])
def test_product_read_validator_rejects_inconsistent_family_ready(mutation) -> None:
    catalog = get_default_device_catalog()
    record, source = next(
        (record, source) for record in catalog.records
        if (source := _source(record)).get("family_ready")
    )
    product = project_product_qualification(record, source)
    family = product["family_ready"]
    if mutation == "provider":
        family["provider"]["version"] = "other"
    elif mutation == "profile":
        family["programming_profile_id"] = "other"
    elif mutation == "erase":
        family["erase_unit_bytes"] *= 2
    elif mutation == "anchor":
        family["anchor_configuration_id"] = ""
    else:
        product["socket_ready"] = True
    with pytest.raises(DeviceCatalogIntegrityError):
        validate_product_qualification(record, product)

def test_product_identity_does_not_retain_embedded_engineering_source_locks() -> None:
    catalog = get_default_device_catalog()
    record = catalog.resolve("STMicroelectronics", "STM32F103C8T6")
    source = replace(record, source_reference="https://www.st.com/resource/en/datasheet/stm32f103.pdf?raw_sha256=secret#evidence; docs/evidence/private.json",
                     catalog_origin="data/device-catalog/research/locked.csv")
    projected = project_product_record(source)
    assert projected.source_reference == "https://www.st.com/resource/en/datasheet/stm32f103.pdf"
    assert projected.catalog_origin == "official-product-catalog"
    assert projected.identifier == source.identifier and projected.package == source.package
    assert project_product_record(projected) == projected
    assert project_product_record(replace(source, source_reference="docs/evidence/receipt.json")).source_reference is None


def test_h7_source_only_sector_projection_preserves_exact_geometry() -> None:
    catalog = get_default_device_catalog()
    for icpn, count in (("STM32H730VBT6", 1), ("STM32H723VET6", 4), ("STM32H733VGT6", 8),
                        ("STM32H730IBK6QTR", 1), ("STM32H725AGI3", 8), ("STM32H735VGY6TR", 8)):
        row = catalog.resolve("STMicroelectronics", icpn)
        source = _source(row)
        product = project_product_qualification(row, source)
        assert product["programming"] == source["programming"]
        assert product["catalog_level"] == 2 and product["execution_authorized"] is False
        variants = product["programming"]["flash_geometry"]["variants"]
        assert len(variants) == 1 and variants[0]["bank_mode"] == "single"
        assert len(variants[0]["sectors"]) == count
        validate_product_qualification(row, product)


def test_current_stm32_held_qualification_is_not_promoted() -> None:
    """Preserve the prior exact negative probes without replaying a transaction."""
    packet = json.loads((Path(__file__).resolve().parents[2] /
        "release/openocd-qualification/plasma-openocd-5088-stm32g0-20261202-v1.json").read_text())
    held = {"STM32F100VET6", "STM32F101RBH6", "STM32F103RBH6R",
            "STM32F103RBH6RTR", "STM32F105RCT6V", "STM32F105RCT6W"}
    held.update(row["icpn"] for row in packet["blocked_candidates"])
    for icpn in held:
        q = product_qualification("STMicroelectronics", icpn)
        assert q["catalog_level"] == 1
        assert not q["job_selectable"]


def test_catalog_fingerprint_streaming_preserves_canonical_digest():
    from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository, _digest
    for metadata, rows in [({}, []), ({"vendor": "測試", "count": 2},
                            [("st", "abc", '{"x":"\\n"}', None),
                             ("nxp", "xyz", '{"x":"µ"}', "{}")])]:
        assert CatalogSqliteShadowRepository._fingerprint(metadata, rows) == _digest({"metadata": metadata, "rows": rows})
