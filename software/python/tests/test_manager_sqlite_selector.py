"""Manager-owned SQLite-only Selector: full source parity and fail closed.

Host-only; no PPU, Z2, DUT, Gateway or live programming is contacted.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import tracemalloc
import urllib.error
import urllib.request
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import pytest

from plasma_manager import server as manager_server
from product_catalog_fixture import product_level_counts, product_snapshot, seed_product_catalog
from plasma_web import legacy_device_selector as selector
from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository
from plasma_web.device_catalog import DeviceCatalogIntegrityError


@pytest.fixture(scope="module")
def source_qualified_database(tmp_path_factory: pytest.TempPathFactory) -> Path:
    database = tmp_path_factory.mktemp("catalog-selector-sqlite") / "catalog.db"
    seed_product_catalog(database)
    return database


@pytest.fixture
def manager_port():
    httpd = manager_server.PlasmaManagerHTTPServer(
        ("127.0.0.1", 0), manager_server.PlasmaManagerHandler
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_port
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)


def _get(port: int, path: str) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=30) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_sqlite_only_matches_full_exact_source_and_qualification_snapshot(
    source_qualified_database: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Compare the installed Controller database against the verified Product
    # artifact it was seeded from (research-side parity lives in catalog/tests).
    source = product_snapshot()
    imported = CatalogSqliteShadowRepository(source_qualified_database).read_active()
    assert imported.catalog.records == source.catalog.records  # all exact ICPNs, ordered
    assert imported.catalog.size == len(imported.qualifications)
    level_counts = product_level_counts()
    for record in source.catalog.records:
        key = (record.vendor.casefold(), record.identifier.casefold())
        assert imported.qualifications[key] == source.qualifications[key]

    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(source_qualified_database))
    assert selector.warm() == level_counts
    for query, selected_levels, page_size in (
        ("STM32F103", (1, 2, 3), 7),
        ("STM32F103", (2, 3), 7),
        ("ATSAML", (1,), 5),
        ("PIC32MX", (1, 2, 3), 3),
        ("", (1, 2, 3), 100),
    ):
        def selected(record):
            return source.qualifications[
                (record.vendor.casefold(), record.identifier.casefold())
            ]["catalog_level"] in selected_levels

        # Public source and runtime Selector both enforce the 100-row page cap.
        # Compare every page rather than bypassing the source query contract.
        expected, total = source.catalog.search_with_total(
            query, limit=100, offset=0, predicate=selected,
        )
        expected = list(expected)
        for source_offset in range(100, total, 100):
            page, page_total = source.catalog.search_with_total(
                query, limit=100, offset=source_offset, predicate=selected,
            )
            assert page_total == total
            expected.extend(page)
        received = []
        for offset in range(0, total + page_size, page_size):
            raw = f"q={query}&levels={','.join(map(str, selected_levels))}&limit={page_size}&offset={offset}"
            status, payload = selector.search_response(raw)
            assert status == 200, payload
            assert payload["total_count"] == total
            assert payload["offset"] == offset
            assert payload["catalog_size"] == sum(level_counts[str(i)] for i in selected_levels)
            received.extend((row["vendor"], row["identifier"]) for row in payload["results"])
        assert received == [(row.vendor, row.identifier) for row in expected]
    assert selector.search_response("q=MCXE245VLH&limit=1")[1]["total_count"] == 0

    # Neither a missing env nor a stale source manifest may resurrect the old path.
    monkeypatch.delenv(selector.SQLITE_SELECTOR_DB_ENV)
    assert selector.search_response("q=STM32F103C8T6")[0] == 503
    with pytest.raises(DeviceCatalogIntegrityError):
        selector.warm()


def test_manager_http_sqlite_mode_retains_l0_and_invalid_query_contract(
    manager_port: int, source_qualified_database: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(source_qualified_database))
    status, body = _get(manager_port, "/api/devices/search?q=STM32F103C8T6&limit=1")
    assert status == 200 and body["results"][0]["icpn"] == "STM32F103C8T6"
    assert body["results"][0]["programming_qualification"]["execution_authorized"] is False
    status, body = _get(manager_port, "/api/devices/search?q=MCXE245VLH")
    assert status == 200 and body["total_count"] == 0  # L0 invisible
    status, body = _get(manager_port, "/api/devices/search?q=STM32&levels=0")
    assert status == 400 and body["error"]["error_type"] == "INVALID_DEVICE_SEARCH"


def test_unconfigured_or_missing_sqlite_fail_503_without_csv_fallback(
    tmp_path: Path, manager_port: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(selector.SQLITE_SELECTOR_DB_ENV, raising=False)
    status, body = _get(manager_port, "/api/devices/search?q=STM32")
    assert status == 503 and body["error"]["error_type"] == "DEVICE_SELECTOR_UNAVAILABLE"
    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, "")
    status, body = _get(manager_port, "/api/devices/search?q=STM32")
    assert status == 503 and "results" not in body
    assert body["error"]["error_type"] == "DEVICE_SELECTOR_UNAVAILABLE"
    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(tmp_path / "missing.sqlite3"))
    status, body = _get(manager_port, "/api/devices/search?q=STM32")
    assert status == 503 and "results" not in body
    assert not (tmp_path / "missing.sqlite3").exists()
    assert selector.warm is not None


def test_unqualified_snapshot_is_not_accepted_for_customer_search(
    tmp_path: Path, manager_port: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "unqualified.sqlite3"
    seed_product_catalog(db)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE catalog_records SET qualification_json = NULL WHERE ordinal = 0")
    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(db))
    status, body = _get(manager_port, "/api/devices/search?q=STM32F103C8T6")
    # A Product row stripped of its qualification fails the artifact integrity
    # check before any qualification is trusted.
    assert status == 503 and "results" not in body
    assert body["error"]["error_type"] == "DEVICE_SELECTOR_UNAVAILABLE"


def test_tampered_sqlite_snapshot_fails_closed_not_empty(
    tmp_path: Path, manager_port: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "tamper.sqlite3"
    seed_product_catalog(db)
    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(db))
    assert _get(manager_port, "/api/devices/search?q=STM32F103C8T6")[0] == 200
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE catalog_records SET qualification_json = ? WHERE ordinal = 0",
                     ('{"catalog_level":3,"execution_authorized":true}',))
    status, body = _get(manager_port, "/api/devices/search?q=STM32F103C8T6")
    assert status == 503 and "results" not in body
    assert body["error"]["error_type"] == "DEVICE_SELECTOR_UNAVAILABLE"


def test_selector_does_not_require_legacy_source_parity(
    source_qualified_database: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(source_qualified_database))
    with patch("plasma_web.device_catalog.get_default_device_catalog",
               side_effect=AssertionError("production Selector accessed source Catalog")):
        assert selector.warm() == product_level_counts()
        status, body = selector.search_response("q=STM32F103C8T6&limit=1")
    assert status == 200 and body["results"][0]["icpn"] == "STM32F103C8T6"


def test_catalog_management_local_round_trip_and_publisher_boundary(
    tmp_path: Path, manager_port: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "management.db"
    repo = CatalogSqliteShadowRepository(database)
    official_revision = seed_product_catalog(database)
    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(database))
    monkeypatch.setenv("PLASMA_CATALOG_PUBLISH_TOKEN", "test-publisher-secret")
    status, catalog_search = _get(manager_port, "/api/catalog/management/search?q=STM32F103C8T6")
    assert status == 200 and catalog_search["official"][0]["source"]
    assert catalog_search["official"][0]["level"] >= 1
    entry = {"record": {"vendor": "LocalVendor", "identifier": "LOCAL123", "family": "Demo", "package": "QFN", "flash_size": "64 KB"},
             "profile": {"profile_id": "custom-v1", "provider_id": "example", "operations": ["erase", "program"]}}

    def post(action: str, payload: dict, token: str | None = "test-publisher-secret") -> tuple[int, dict]:
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["X-Plasma-Catalog-Publisher"] = token
        request = urllib.request.Request(
            f"http://127.0.0.1:{manager_port}/api/catalog/management/{action}",
            data=json.dumps(payload).encode(), headers=headers, method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    assert post("local", {"entries": [entry]}, None)[0] == 403
    # The Product Manager never stages or publishes Official revisions, even
    # with a valid local-management token; the Engineering Publisher does.
    for action in ("validate-official", "stage", "evidence", "publish", "rollback"):
        assert post(action, {"entries": [entry]})[0] == 403, action
    assert repo.read_active().revision_sha256 == official_revision
    assert post("local", {"entries": [entry]}, "wrong")[0] == 403
    assert post("validate", {"entries": [entry]})[1]["changes"][0]["change"] == "ADDED"
    assert repo.local_records() == []
    assert post("local", {"entries": [entry]})[0] == 200
    assert CatalogSqliteShadowRepository(database).local_records()[0]["revision"] == 1
    status, result = _get(manager_port, "/api/devices/search?q=LOCAL123")
    assert status == 200 and result["local_results"][0]["verification"] == "UNVERIFIED"
    assert result["results"] == []
    assert repo.read_active().revision_sha256 == official_revision
    changed = json.loads(json.dumps(entry))
    changed["profile"]["profile_id"] = "custom-v2"
    assert post("local", {"entries": [changed]})[1]["changes"][0]["revision"] == 2
    assert repo.local_records()[0]["profile"]["profile_id"] == "custom-v2"
    forged = json.loads(json.dumps(entry))
    forged["record"]["identifier"] = "FORGED1"
    forged["profile"]["catalog_level"] = 2
    assert post("local", {"entries": [entry, forged]})[0] == 400
    assert len(repo.local_records()) == 1
    assert repo.read_active().revision_sha256 == official_revision
    official = json.loads(json.dumps(entry))
    official["record"].update(vendor="STMicroelectronics", identifier="STM32F103C8T6")
    status, result = post("local", {"entries": [official]})
    assert status == 200
    assert result["changes"][0]["verification"] == "UNVERIFIED"
    assert repo.read_active().revision_sha256 == official_revision
    status, coexist = _get(manager_port, "/api/devices/search?q=STM32F103C8T6")
    assert status == 200
    assert any(row["icpn"] == "STM32F103C8T6" for row in coexist["results"])
    assert any(row["record"]["identifier"] == "STM32F103C8T6"
               and row["verification"] == "UNVERIFIED"
               for row in coexist["local_results"])
    assert repo.linked_customer_profiles() == []


def test_manager_http_export_reads_one_snapshot_and_preserves_catalog(
    tmp_path: Path, source_qualified_database: Path, manager_port: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "export.db"
    with sqlite3.connect(source_qualified_database) as source, sqlite3.connect(database) as target:
        source.backup(target)
    repo = CatalogSqliteShadowRepository(database)
    repo.save_local_records([{
        "record": {"vendor": "LocalVendor", "identifier": "EXPORT123"},
        "profile": {"profile_id": "export-test"},
    }], actor="test")
    before = repo.read_active()
    local = repo.local_records()
    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(database))
    original = CatalogSqliteShadowRepository.read_active
    reads = 0

    def counted_read_active(self):
        nonlocal reads
        reads += 1
        return original(self)

    monkeypatch.setattr(CatalogSqliteShadowRepository, "read_active", counted_read_active)
    started = time.monotonic()
    status, body = _get(manager_port, "/api/catalog/management/export")
    elapsed = time.monotonic() - started
    assert status == 200 and body["ok"] is True
    assert set(body) == {"ok", "local", "official"}
    assert body["local"] == local
    expected_official = [
        {"record": asdict(record), "qualification": before.qualifications.get(
            (record.vendor.casefold(), record.identifier.casefold()))}
        for record in before.catalog.records
    ]
    assert body["official"] == json.loads(json.dumps(expected_official))
    assert reads == 1
    print(f"HTTP export: {len(body['official'])} records, {reads} snapshot read, {elapsed:.3f}s")
    assert repo.read_active().revision_sha256 == before.revision_sha256
    assert len(repo.local_records()) == 1


def test_local_ic_survives_manager_http_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = tmp_path / "restart-catalog.db"
    seed_product_catalog(database)
    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(database))
    monkeypatch.setenv("PLASMA_CATALOG_PUBLISH_TOKEN", "restart-test-publisher")

    def start_manager():
        server = manager_server.PlasmaManagerHTTPServer(("127.0.0.1", 0), manager_server.PlasmaManagerHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread

    server, thread = start_manager()
    try:
        entry = {"record": {"vendor": "LocalVendor", "identifier": "RESTART123", "family": "Demo", "package": "QFN", "flash_size": "64 KB"},
                 "profile": {"profile_id": "restart-custom-v1", "operations": ["program"]}}
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/catalog/management/local",
            data=json.dumps({"entries": [entry]}).encode(), method="POST",
            headers={"Content-Type": "application/json", "X-Plasma-Catalog-Publisher": "restart-test-publisher"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            assert response.status == 200
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=2)

    restarted, restarted_thread = start_manager()
    try:
        status, result = _get(restarted.server_port, "/api/devices/search?q=RESTART123")
        assert status == 200 and result["local_results"][0]["record"]["identifier"] == "RESTART123"
        status, management = _get(restarted.server_port, "/api/catalog/management")
        assert status == 200 and management["local"][0]["revision"] == 1
    finally:
        restarted.shutdown(); restarted.server_close(); restarted_thread.join(timeout=2)


def test_manager_customer_official_link_api_preserves_both_provenances(
    manager_port: int, source_qualified_database: Path, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "link-manager.sqlite3"
    with sqlite3.connect(source_qualified_database) as src, sqlite3.connect(database) as dst:
        src.backup(dst)
    repo = CatalogSqliteShadowRepository(database)
    monkeypatch.setenv("PLASMA_CATALOG_SQLITE_DB", str(database))
    monkeypatch.setenv("PLASMA_CATALOG_PUBLISH_TOKEN", "link-test-publisher")

    record = {"vendor": "STMicroelectronics", "identifier": "STM32F103C8T6",
              "family": "Customer STM32F1", "package": "LQFP48", "flash_size": "64 KiB"}
    original = {"record": record, "profile": {
        "profile_id": "customer-owned-f1", "provider_id": "customer-provider",
        "operations": ["erase", "program"], "source_evidence": ["owner-verified-custom"]}}
    repo.save_local_records([original], actor="owner")
    def post(token: str, confirmation: bool, revision: int) -> tuple[int, dict]:
        request = urllib.request.Request(
            f"http://127.0.0.1:{manager_port}/api/catalog/management/link-local-official",
            data=json.dumps({
                "vendor": record["vendor"], "icpn": record["identifier"],
                "expected_local_revision": revision, "confirmed_same_ic": confirmation,
            }).encode(), method="POST",
            headers={"Content-Type": "application/json", "X-Plasma-Catalog-Publisher": token},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    assert post("wrong", True, 1)[0] == 403
    assert post("link-test-publisher", False, 1)[0] == 400
    assert post("link-test-publisher", True, 2)[0] == 400
    assert len(repo.local_records()) == 1
    status, result = post("link-test-publisher", True, 1)
    assert status == 200
    assert result["link"]["ic_origin"] == "OFFICIAL"
    assert result["link"]["profile_origin"] == "CUSTOMER"
    assert result["link"]["profile_id"] == "customer-owned-f1"
    assert repo.local_records() == []

    status, manager = _get(manager_port, "/api/catalog/management")
    assert status == 200
    assert manager["local"] == []
    assert len(manager["linked_profiles"]) == 1
    assert manager["linked_profiles"][0]["profile"]["profile_id"] == "customer-owned-f1"
    assert manager["linked_profiles"][0]["verification"] == "UNVERIFIED"
    assert manager["linked_profiles"][0]["link_status"] == "ACTIVE"
    status, search = _get(manager_port, "/api/devices/search?q=STM32F103C8T6&limit=1")
    assert status == 200
    assert search["results"][0]["ic_origin"] == "OFFICIAL"
    assert search["results"][0]["linked_customer_profile"]["origin"] == "CUSTOMER"
    assert search["results"][0]["linked_customer_profile"]["verification"] == "UNVERIFIED"
    assert post("link-test-publisher", True, 1)[0] == 400
    assert [event["action"] for event in repo.history()["audit"]].count("LOCAL_LINK_OFFICIAL") == 1

def test_product_management_separates_local_and_engineering_authority(
    source_qualified_database: Path, tmp_path: Path, manager_port: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "product.db"
    revision = seed_product_catalog(db)
    product = CatalogSqliteShadowRepository(db)
    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(db))
    monkeypatch.setenv("PLASMA_CATALOG_PUBLISH_TOKEN", "local-token")
    def unexpected(*args, **kwargs):
        raise AssertionError("engineering source accessed")
    # The Product storage class has no engineering operation at all.
    for name in ("evidence_history", "stage_revision", "validate_changes",
                 "acquire_exact_evidence", "publish_staged", "import_verified_manifest",
                 "export_product_snapshot"):
        assert not hasattr(CatalogSqliteShadowRepository, name), name
    monkeypatch.setattr(CatalogSqliteShadowRepository, "rollback", unexpected)

    status, summary = _get(manager_port, "/api/catalog/management")
    assert status == 200
    assert summary["engineering_publication_available"] is False
    assert "evidence" not in summary
    assert summary["history"]["active_revision"] == revision
    status, official = _get(manager_port, "/api/catalog/management/official?vendor=STMicroelectronics&icpn=STM32F103C8T6")
    assert status == 200 and official["qualification"]["catalog_level"] == 3
    assert "publication_evidence" not in official["qualification"]
    status, selected = _get(manager_port, "/api/devices/search?q=STM32F103C8T6&limit=1")
    assert status == 200
    record = selected["results"][0]
    assert record["identifier"] == "STM32F103C8T6"
    assert record["catalog"]["active_revision_sha256"] == revision
    assert record["catalog"]["revision_sha256"] == product.read_active().catalog.resolve("STMicroelectronics", "STM32F103C8T6").catalog_revision_sha256
    assert record["catalog"]["revision_sha256"] != revision
    assert record["programming_qualification"]["registry_id"] == official["qualification"]["registry_id"]
    assert record["package"] == "LQFP"
    assert record["pin_count"] == "48"

    def post(action, body):
        request = urllib.request.Request(
            f"http://127.0.0.1:{manager_port}/api/catalog/management/{action}",
            data=json.dumps(body).encode(), method="POST",
            headers={"Content-Type": "application/json", "X-Plasma-Catalog-Publisher": "local-token"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    for action in ("stage", "validate-official", "evidence", "publish", "rollback"):
        status, response = post(action, {})
        assert status == 403
        assert "trusted engineering Publisher" in response["error"]["message"]
    entry = {"record": {"vendor": "LocalVendor", "identifier": "LOCAL123", "family": "Demo",
                        "package": "QFN", "flash_size": "64 KB"},
             "profile": {"profile_id": "local-v1", "provider_id": "example", "operations": ["erase"]}}
    assert post("local", {"entries": [entry]})[0] == 200
    assert product.local_records()[0]["verification"] == "UNVERIFIED"
    assert product.read_active().revision_sha256 == revision
    with sqlite3.connect(db) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name IN ('catalog_evidence','catalog_staging')").fetchall()


def test_warm_sql_selector_only_decodes_returned_page(
    source_qualified_database: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plasma_web import catalog_sqlite_selector as storage

    monkeypatch.setattr(storage, "_reads", storage._VerifiedProductReads())
    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(source_qualified_database))
    assert selector.warm()["3"] > 0

    def cannot_load(*args, **kwargs):
        raise AssertionError("warm SQL query must not load an entire revision")

    # Every whole-revision read, kept or streamed, goes through this one check.
    monkeypatch.setattr(CatalogSqliteShadowRepository, "_verify_rows", cannot_load)
    original = storage._row
    decoded = []

    def track(*args):
        row = original(*args)
        decoded.append(row[0].identifier)
        return row

    monkeypatch.setattr(storage, "_row", track)
    status, payload = selector.search_response("q=StM32F103C8T6&limit=1")
    assert status == 200
    assert payload["total_count"] >= 2
    assert decoded == [entry["identifier"] for entry in payload["results"]]
    assert decoded == ["STM32F103C8T6"]
    exact = storage.resolve_catalog_icpn(str(source_qualified_database), "STMicroelectronics", decoded[0])
    assert exact is not None
    revision, part, qualification = exact
    assert revision == payload["results"][0]["catalog"]["active_revision_sha256"]
    assert part.identifier == "STM32F103C8T6"
    assert qualification["execution_authorized"] is False
    # Offsets outside SQLite's signed 64-bit integer range still return an
    # empty page with the correct count, as the original Python slicing did.
    status, far = selector.search_response(f"q=STM32F103C8T6&offset={2**80}")
    assert status == 200
    assert far["total_count"] == payload["total_count"] and far["results"] == []


def test_deep_page_only_decodes_selected_rows(
    source_qualified_database: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plasma_web import catalog_sqlite_selector as storage

    source = product_snapshot()
    expected, total = source.catalog.search_with_total(
        "m", limit=20, offset=5000,
        predicate=lambda r: source.qualifications[(r.vendor.casefold(), r.identifier.casefold())]["catalog_level"] > 0,
    )
    assert len(expected) == 20  # Deep offset exercises a wide-matching query.
    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(source_qualified_database))
    with patch.object(storage, "_row", wraps=storage._row) as decoded:
        status, result = selector.search_response("q=m&limit=20&offset=5000")
    assert status == 200 and result["total_count"] == total
    assert decoded.call_count == 20
    assert [(r["vendor"], r["identifier"]) for r in result["results"]] == [
        (r.vendor, r.identifier) for r in expected
    ]


@pytest.mark.parametrize("query", ["sTm32\tF103", "QFN  32", "STM32%F103", "SAML_",
                                   "NXP cortex", "STM32F103C8T6", "Kinetis", "", "ß"])
def test_sql_ranked_tokens_and_literal_search_parity(
    source_qualified_database: Path, monkeypatch: pytest.MonkeyPatch, query: str,
) -> None:
    from urllib.parse import urlencode

    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(source_qualified_database))
    source = product_snapshot()
    levels = (1, 2, 3)
    records, total = source.catalog.search_with_total(
        query, limit=7, offset=3,
        predicate=lambda r: source.qualifications[(r.vendor.casefold(), r.identifier.casefold())]["catalog_level"] in levels,
    )
    status, payload = selector.search_response(urlencode(dict(q=query, limit=7, offset=3)))
    assert status == 200
    assert payload["total_count"] == total
    assert [(r["vendor"], r["identifier"]) for r in payload["results"]] == [
        (r.vendor, r.identifier) for r in records
    ]


def test_warm_sql_selector_detects_unreturned_change_in_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import closing

    path = tmp_path / "warm-wal.sqlite3"
    seed_product_catalog(path)
    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(path))
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        assert selector.search_response("q=STM32F103C8T6")[0] == 200
        inode = path.stat().st_ino
        row = writer.execute(
            "SELECT qualification_json FROM catalog_records WHERE ordinal=0"
        ).fetchone()[0]
        writer.execute("UPDATE catalog_records SET qualification_json='{}' WHERE ordinal=0")
        writer.commit()
        assert path.stat().st_ino == inode
        code, payload = selector.search_response("q=STM32F103C8T6")
        assert code == 503 and "results" not in payload
        writer.execute("UPDATE catalog_records SET qualification_json=? WHERE ordinal=0", (row,))
        writer.commit()
        assert selector.search_response("q=STM32F103C8T6")[0] == 200


def test_warm_sql_selector_revalidates_atomic_file_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shutil import copyfile

    path = tmp_path / "live.sqlite3"
    backup = tmp_path / "backup.sqlite3"
    replacement = tmp_path / "replacement.sqlite3"
    seed_product_catalog(path)
    copyfile(path, backup)
    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(path))
    assert selector.search_response("q=STM32F103C8T6")[0] == 200
    copyfile(path, replacement)
    with sqlite3.connect(replacement) as writer:
        writer.execute("UPDATE catalog_records SET qualification_json='{}' WHERE ordinal=0")
    original_inode = path.stat().st_ino
    replacement.replace(path)
    assert path.stat().st_ino != original_inode
    code, payload = selector.search_response("q=STM32F103C8T6")
    assert code == 503 and "results" not in payload
    backup.replace(path)
    assert selector.search_response("q=STM32F103C8T6")[0] == 200


def test_sql_selector_one_revision_when_a_wal_publication_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import closing

    from plasma_web import catalog_sqlite_selector as storage
    from plasma_web.catalog_sqlite_repository import _encoded, _identity

    path = tmp_path / "publish-wal.sqlite3"
    old = seed_product_catalog(path)
    source = product_snapshot()
    token = "ATSAML"
    removed = next(r for r in source.catalog.records
                   if token.casefold() in r.identifier.casefold()
                   and source.qualifications[_identity(r)]["catalog_level"] in (1, 2))
    rows = [(*_identity(r), _encoded(asdict(r)), _encoded(source.qualifications[_identity(r)]))
            for r in source.catalog.records if r != removed]
    artifact = tmp_path / "approved-update.sqlite3"
    repo = CatalogSqliteShadowRepository(path)
    new = repo._write_product_artifact(artifact, repo._metadata(source.catalog), rows,
                                       actor="selector-test", action="PRODUCT_SEED")
    assert new != old
    monkeypatch.setenv(selector.SQLITE_SELECTOR_DB_ENV, str(path))
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        status, before = selector.search_response("q=" + token)
        assert status == 200 and before["total_count"] > 1
        actual = storage._customer_results
        installed = False

        def publish_at_end(conn, revision, query):
            nonlocal installed
            if not installed:
                assert revision == old
                assert repo.install_product_revision(artifact, expected_revision=new,
                                                     expected_parent=old, actor="selector-test") == new
                installed = True
            return actual(conn, revision, query)

        monkeypatch.setattr(storage, "_customer_results", publish_at_end)
        status, after = selector.search_response("q=" + token)
        assert status == 200 and installed
        assert after["total_count"] == before["total_count"] - 1
        assert {row["catalog"]["active_revision_sha256"] for row in after["results"]} == {new}
        assert after["catalog_size"] == before["catalog_size"] - 1


def test_runtime_lookups_follow_the_active_revision(tmp_path: Path) -> None:
    from plasma_web import catalog_sqlite_selector as storage
    from plasma_web.catalog_sqlite_repository import _encoded, _identity

    source = product_snapshot()
    anchor = source.catalog.resolve("STMicroelectronics", "STM32F103C8T6")
    added = next(r for r in source.catalog.records if r.vendor == "NXP"
                 and source.qualifications[_identity(r)]["catalog_level"] == 1)
    repo = CatalogSqliteShadowRepository(tmp_path / "installed.sqlite3")

    def artifact(name, records):
        rows = [(*_identity(r), _encoded(asdict(r)), _encoded(source.qualifications[_identity(r)]))
                for r in records]
        return tmp_path / name, repo._write_product_artifact(
            tmp_path / name, repo._metadata(source.catalog), rows, actor="test", action="PRODUCT_EXPORT")

    before, old = artifact("before.sqlite3", (anchor,))
    after, new = artifact("after.sqlite3", (anchor, added))
    repo.seed_product_snapshot(before, expected_revision=old, actor="test")
    with sqlite3.connect(repo.path) as conn:
        conn.execute("INSERT INTO controller_overlays VALUES ('official_profile_link',?,?,?)",
                     (*_identity(added), json.dumps({"record": {"vendor": added.vendor,
                                                                "identifier": added.identifier}})))

    def seen():
        path = str(repo.path)
        return (storage.official_icpns(path, [added.identifier, anchor.identifier, "ABSENT"]),
                len(storage.qualifications_for_icpn(path, added.identifier)),
                repo.linked_customer_profiles()[0]["link_status"])

    first = frozenset({anchor.identifier.casefold()}), 0, "PENDING_OFFICIAL"
    second = frozenset({anchor.identifier.casefold(), added.identifier.casefold()}), 1, "ACTIVE"
    assert seen() == first
    repo.install_product_revision(after, expected_revision=new, expected_parent=old, actor="test")
    assert seen() == second
    repo.rollback(old, actor="test")
    assert seen() == first


def test_product_install_rollback_and_verified_recovery_preserve_local_profiles(
    tmp_path: Path,
) -> None:
    """Regression moved from legacy publication to accepted Product-v5 rows."""
    from plasma_web.catalog_sqlite_repository import _encoded, _identity

    source = product_snapshot()
    anchor = source.catalog.resolve("STMicroelectronics", "STM32F103C8T6")
    assert anchor is not None and source.qualifications[_identity(anchor)]["catalog_level"] == 3
    keep, added = [r for r in source.catalog.records
                   if r.vendor == "NXP" and source.qualifications[_identity(r)]["catalog_level"] == 1][:2]
    repo = CatalogSqliteShadowRepository(tmp_path / "installed.sqlite3")

    def artifact(name, records):
        target = tmp_path / name
        rows = [(*_identity(r), _encoded(asdict(r)), _encoded(source.qualifications[_identity(r)]))
                for r in records]
        revision = repo._write_product_artifact(
            target, repo._metadata(source.catalog), rows, actor="product-test", action="PRODUCT_EXPORT",
        )
        return target, revision

    before, old = artifact("before.sqlite3", (anchor, keep))
    after, new = artifact("after.sqlite3", (anchor, keep, added))
    no_anchor, withdrawn = artifact("no-l3.sqlite3", (keep,))
    # Even a locally supplied correct-format artifact cannot withdraw existing L3.
    assert repo.seed_product_snapshot(before, expected_revision=old, actor="product-test") == old
    local = {"profile_id": "local-v1", "official": False, "execution_authorized": False, "catalog_level": 1}
    repo.put_local_profile("controller-a", keep.vendor, keep.identifier, local, actor="product-test")
    saved = repo.create_programming_profile(
        exact_icpn=keep.identifier, display_name="Customer", base_route_id="test", snapshot_json="{}",
        snapshot_sha256=hashlib.sha256(b"{}").hexdigest(), actor="product-test",
    )
    with pytest.raises(DeviceCatalogIntegrityError, match="stale product Catalog parent"):
        repo.install_product_revision(after, expected_revision=new, expected_parent="0" * 64, actor="product-test")
    with pytest.raises(DeviceCatalogIntegrityError, match="expected revision mismatch"):
        repo.install_product_revision(after, expected_revision="0" * 64, expected_parent=old, actor="product-test")
    with pytest.raises(DeviceCatalogIntegrityError, match="L3 revision"):
        repo.install_product_revision(no_anchor, expected_revision=withdrawn, expected_parent=old, actor="product-test")
    assert repo.read_active().revision_sha256 == old
    assert repo.install_product_revision(after, expected_revision=new, expected_parent=old, actor="product-test") == new
    assert repo.install_product_revision(after, expected_revision=new, expected_parent=old, actor="product-test") == new
    assert repo.read_active().catalog.resolve(added.vendor, added.identifier) is not None
    repo.rollback(old, actor="product-test")
    assert repo.read_active().catalog.resolve(added.vendor, added.identifier) is None
    assert repo.get_local_profile("controller-a", keep.vendor, keep.identifier) == local
    assert repo.programming_profile(saved["profile_id"]) == saved

    backup = tmp_path / "backup.sqlite3"
    trusted = repo.backup_to(backup)
    assert trusted == hashlib.sha256(backup.read_bytes()).hexdigest()
    legacy = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(legacy) as conn:
        conn.execute("PRAGMA user_version = 4")
    with pytest.raises(DeviceCatalogIntegrityError, match="clean replacement required"):
        CatalogSqliteShadowRepository(legacy).read_active()
    with pytest.raises(DeviceCatalogIntegrityError, match="clean replacement required"):
        repo.restore_from(legacy, actor="product-test")
    with pytest.raises(DeviceCatalogIntegrityError, match="trusted backup SHA-256 required"):
        repo.restore_from(backup, actor="product-test")
    modified = tmp_path / "modified.sqlite3"
    modified.write_bytes(backup.read_bytes())
    with sqlite3.connect(modified) as conn:
        conn.execute("UPDATE controller_overlays SET profile_json='{}'")
    with pytest.raises(DeviceCatalogIntegrityError, match="trusted backup SHA-256 mismatch"):
        repo.restore_from(modified, actor="product-test", expected_backup_sha256=trusted)
    assert repo.read_active().revision_sha256 == old
    repo.delete_programming_profile(saved["profile_id"], expected_revision=1, actor="product-test")
    repo.restore_from(backup, actor="product-test", expected_backup_sha256=trusted)
    assert repo.programming_profile(saved["profile_id"]) == saved
    assert repo.get_local_profile("controller-a", keep.vendor, keep.identifier) == local
    assert len(repo.history()["revisions"]) == 2


def _small_catalog(source: Path, target: Path) -> Path:
    """A few real rows, including Family Ready ones and their PPU anchors."""
    with sqlite3.connect(source) as src, sqlite3.connect(target) as conn:
        src.backup(conn)
        conn.execute("""DELETE FROM catalog_records WHERE ordinal > 20 AND ordinal <> 6000
            AND json_extract(qualification_json, '$.family_ready') IS NULL
            AND json_extract(qualification_json, '$.catalog_level') < 3""")
        _resign(conn)
    return target


def _resign(conn: sqlite3.Connection) -> None:
    """Give edited rows a matching digest, so that only the row checks can object."""
    [(old, metadata)] = conn.execute("SELECT revision_sha256, metadata_json FROM catalog_revisions").fetchall()
    rows = conn.execute("SELECT vendor_key, icpn_key, record_json, qualification_json "
                        "FROM catalog_records ORDER BY ordinal").fetchall()
    new = CatalogSqliteShadowRepository._fingerprint(json.loads(metadata), rows)
    conn.execute("UPDATE catalog_revisions SET revision_sha256=?, row_count=?", (new, len(rows)))
    for table in ("catalog_records", "active_catalog_revision"):
        conn.execute(f"UPDATE {table} SET revision_sha256=? WHERE revision_sha256=?", (new, old))


_DIGEST = "snapshot digest/row count mismatch"


@pytest.mark.parametrize("signed,edit,message", [
    # Nothing may be parsed before the digest matches: these would otherwise
    # surface as TypeError, AttributeError, JSON or recursion errors.
    (False, "UPDATE catalog_records SET record_json='[]' WHERE ordinal=5", _DIGEST),
    (False, "UPDATE catalog_records SET qualification_json='[]' WHERE ordinal=5", _DIGEST),
    (False, "UPDATE catalog_records SET record_json='{' WHERE ordinal=5", _DIGEST),
    (False, "UPDATE catalog_records SET record_json=replace(hex(zeroblob(50000)),'0','[') WHERE ordinal=5", _DIGEST),
    (False, "DELETE FROM catalog_records WHERE ordinal=5", _DIGEST),
    (False, "UPDATE catalog_revisions SET row_count=row_count+1", _DIGEST),
    (True, "UPDATE catalog_records SET icpn_key='zzz' WHERE ordinal=5", "exact identity drift"),
    (True, "UPDATE catalog_records SET record_json=json_set(record_json,'$.identifier',"
           "json_extract(record_json,'$.identifier')||' ') WHERE ordinal=6000", "qualification identity missing"),
    (True, "UPDATE catalog_records SET qualification_json=NULL WHERE ordinal=5", "qualification missing"),
    (True, "UPDATE catalog_records SET qualification_json=json_set(qualification_json,"
           "'$.execution_authorized',json('true')) WHERE ordinal=5", "must not authorize execution"),
    (True, "UPDATE catalog_records SET record_json=json_set(record_json,'$.source_reference','/evidence/x.pdf') "
           "WHERE ordinal=5", "engineering provenance"),
    (True, "UPDATE catalog_records SET qualification_json=json_remove(qualification_json,'$.product_display') "
           "WHERE ordinal=5", "display metadata missing"),
    (True, "UPDATE catalog_records SET qualification_json=json_set(qualification_json,"
           "'$.family_ready.anchor_configuration_id','missing') "
           "WHERE json_extract(qualification_json,'$.family_ready') IS NOT NULL", "Family Ready anchor missing"),
    (True, "UPDATE catalog_revisions SET source_revision_sha256='0'", "source revision drift"),
    (True, "UPDATE catalog_revisions SET metadata_json=json_remove(metadata_json,'$.catalog_id')",
     "Selector integrity failure"),
])
def test_row_verification_refuses_each_kind_of_edit(
    source_qualified_database: Path, tmp_path: Path, signed: bool, edit: str, message: str,
) -> None:
    from plasma_web import catalog_sqlite_selector as storage

    database = _small_catalog(source_qualified_database, tmp_path / "catalog.sqlite3")
    reads = storage._VerifiedProductReads()
    assert reads.run(str(database), lambda _conn, _revision, counts: counts["3"]) > 0
    with sqlite3.connect(database) as conn:
        assert conn.execute(edit).rowcount > 0
        if signed:
            _resign(conn)
    with pytest.raises(DeviceCatalogIntegrityError, match=message):
        reads.run(str(database), lambda *_args: pytest.fail("unverified rows were released"))


def test_verification_does_not_hold_the_catalog_in_memory(source_qualified_database: Path) -> None:
    from plasma_web import catalog_sqlite_selector as storage

    with sqlite3.connect(source_qualified_database) as conn:
        [stored] = conn.execute("SELECT sum(length(record_json)+length(qualification_json)) "
                                "FROM catalog_records").fetchone()
    reads = storage._VerifiedProductReads()
    tracemalloc.start()
    try:
        counts = reads.run(str(source_qualified_database), lambda _conn, _revision, counts: counts)
        _live, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        reads._close()
    assert counts == product_level_counts()
    assert peak < stored / 4


@pytest.mark.parametrize("edit,accepted", [
    ("INSERT INTO controller_overlays VALUES ('user_catalog','v','i','{}')", True),
    ("UPDATE catalog_records SET record_json='[]' WHERE ordinal=5", False),
])
def test_a_write_between_the_two_passes_never_mixes_revisions(
    source_qualified_database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit: str, accepted: bool,
) -> None:
    from plasma_web import catalog_sqlite_selector as storage

    database = _small_catalog(source_qualified_database, tmp_path / "catalog.sqlite3")
    writer = sqlite3.connect(database)
    assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    original = CatalogSqliteShadowRepository._fingerprint
    passes = []

    def write_after_first_pass(metadata, rows):
        digest = original(metadata, rows)
        passes.append(digest)
        if len(passes) == 1:
            writer.execute(edit)
            writer.commit()
        return digest

    monkeypatch.setattr(CatalogSqliteShadowRepository, "_fingerprint", staticmethod(write_after_first_pass))
    reads = storage._VerifiedProductReads()
    try:
        if accepted:
            assert reads.run(str(database), lambda _conn, _revision, counts: counts["3"]) > 0
            assert passes[0] == passes[1]
        else:
            with pytest.raises(DeviceCatalogIntegrityError, match=_DIGEST):
                reads.run(str(database), lambda _conn, _revision, counts: counts)
        assert len(passes) == 2  # the write was noticed and everything verified again
    finally:
        reads._close()
        writer.close()


def test_row_verification_requires_a_read_transaction(source_qualified_database: Path) -> None:
    with sqlite3.connect(source_qualified_database) as conn:
        [revision] = conn.execute("SELECT revision_sha256 FROM active_catalog_revision").fetchone()
        with pytest.raises(DeviceCatalogIntegrityError, match="one read transaction"):
            CatalogSqliteShadowRepository.verified_rows(conn, revision)
