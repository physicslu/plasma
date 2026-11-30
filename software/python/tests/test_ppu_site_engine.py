"""C-3 OpenOCD engine selection (ADR-0011 / U2; Host-only).

Engines are installed by the single installer (``openocd-runtime.py``); this
module only selects and verifies. Unified (v3) engines are selectable, pre-U2
Native (v1) engines stay selectable for an explicit rollback, the retired
Generic engine (schema 2) never is.
"""
from __future__ import annotations

import contextlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from .test_ppu_bundle_v3_packages_contract import ROOT
from .unified_engine_fixture import (  # noqa: F401  (pytest fixture)
    fake_engine_host, install_generic, install_legacy_native, install_unified,
    write_legacy_selection,
)

sys.path.insert(0, str(ROOT / "scripts"))
import ppu_site_engine as engine  # noqa: E402
import ppu_site_worker_service as service  # noqa: E402


def _base(product: Path) -> Path:
    return product / "programming-engines" / "openocd"


def test_unified_engine_is_selected_and_the_worker_runs_exactly_it(tmp_path, fake_engine_host):
    product, record = tmp_path / "product", tmp_path / "engine.json"
    a = install_unified(tmp_path, product, "a")
    b = install_unified(tmp_path, product, "b", admission_suffix="\n# admission b\n")
    assert a["engine_id"] != b["engine_id"] and a["binary_sha256"] == b["binary_sha256"]
    base = _base(product)
    for chosen in (a, b, a):
        out = engine.select(chosen["engine_id"], record=record, base=base, require_root=False)
        assert out["openocd_root"] == chosen["engine_root"]
        adapter = service.default_adapter(record, base=base, require_root=False)
        assert str(adapter.openocd) == chosen["engine_root"] + "/bin/openocd"
        assert adapter.adapter_driver == "plasma_swd"
        # First selection: the HIL-qualified default SWCLK, then kept on switch.
        assert adapter.adapter_khz == engine.DEFAULT_ADAPTER_KHZ
        assert adapter.engine_selection_sha256 == engine.load_engine(
            record, base=base, require_root=False).record_sha256
    engine.select(a["engine_id"], record=record, base=base, require_root=False, adapter_khz=4000)
    engine.select(b["engine_id"], record=record, base=base, require_root=False)
    assert service.default_adapter(record, base=base, require_root=False).adapter_khz == 4000
    with pytest.raises(engine.EngineNotReady, match="ADAPTER_KHZ_INVALID"):
        engine.select(a["engine_id"], record=record, base=base, require_root=False, adapter_khz=0)
    listing = engine.list_engines(record=record, base=base, require_root=False)
    assert listing["selection"] == "READY"
    assert [e["selected"] for e in listing["engines"]].count(True) == 1


def test_status_reports_the_selected_identity(tmp_path, fake_engine_host):
    product, record = tmp_path / "product", tmp_path / "engine.json"
    a = install_unified(tmp_path, product, "a")
    base = _base(product)
    assert engine.selected_identity(record=record, base=base, require_root=False) == {
        "selection": "NOT_READY", "code": "MISSING:engine.json", "record": str(record)}
    engine.select(a["engine_id"], record=record, base=base, require_root=False)
    status = engine.selected_identity(record=record, base=base, require_root=False)
    assert status["selection"] == "READY" and status["manifest_schema"] == 3
    assert status["engine_id"] == a["engine_id"]
    assert status["openocd_version"] == "0.12.0+dev"
    assert status["binary_sha256"] == a["binary_sha256"]
    assert status["admission_sha256"] == a["admission_sha256"]
    assert (status["adapter_driver"], status["driver_abi"]) == ("plasma_swd", 5)


def test_selection_for_engine_names_one_engine_and_keeps_the_current_clock(tmp_path,
                                                                          fake_engine_host):
    product, record = tmp_path / "product", tmp_path / "engine.json"
    legacy = install_legacy_native(_base(product), adapter_khz=4000)
    a = install_unified(tmp_path, product, "a")
    base = _base(product)
    write_legacy_selection(record, legacy, engine.ENGINE_SCHEMA)
    before = record.read_bytes()
    plan = engine.selection_for_engine(a["engine_id"], record=record, base=base,
                                       require_root=False)
    assert record.read_bytes() == before                       # planning never writes
    assert plan["openocd_root"] == a["engine_root"] and plan["adapter_khz"] == 4000
    assert plan["openocd_sha256"] == a["binary_sha256"]


def test_pre_unified_native_engine_is_never_selected_but_a_restored_record_still_loads(tmp_path):
    """ADR-0011 consolidation: no v1 engine selection. A rollback restores the
    previous record bytes (and its Runtime's own control plane); the Worker's
    record-only load_engine still accepts them, so rollback is not blocked."""
    base, record = tmp_path / "openocd", tmp_path / "engine.json"
    legacy = install_legacy_native(base, adapter_khz=500)
    with pytest.raises(engine.EngineNotReady, match="ENGINE_NOT_INSTALLED_BY_TOOL"):
        engine.select(legacy["engine_id"], record=record, base=base, require_root=False)
    assert not record.exists()
    write_legacy_selection(record, legacy, engine.ENGINE_SCHEMA)
    loaded = engine.load_engine(record, base=base, require_root=False)
    assert loaded.openocd_root == legacy["root"] and loaded.adapter_khz == 500


def test_generic_engine_and_unmanaged_dirs_are_never_selected(tmp_path, fake_engine_host):
    product, record = tmp_path / "product", tmp_path / "engine.json"
    base = _base(product)
    generic = install_generic(base)
    with pytest.raises(engine.EngineNotReady, match="ENGINE_NOT_SITE_CAPABLE"):
        engine.select(generic.name, record=record, base=base, require_root=False)
    with pytest.raises(engine.EngineNotReady, match="ENGINE_NOT_INSTALLED$"):
        engine.select("0.12.0+dev-nope", record=record, base=base, require_root=False)
    bare = base / "0.12.0-hand-made"
    (bare / "bin").mkdir(parents=True)
    with pytest.raises(engine.EngineNotReady, match="ENGINE_NOT_INSTALLED_BY_TOOL"):
        engine.select(bare.name, record=record, base=base, require_root=False)
    with pytest.raises(engine.EngineNotReady, match="RUNTIME_ID_INVALID"):
        engine.select("../x", record=record, base=base, require_root=False)
    good = install_unified(tmp_path, product, "a")
    (Path(good["engine_root"]) / "bin" / "openocd").write_bytes(b"\x7fELF-swapped")
    with pytest.raises(engine.EngineNotReady, match="OPENOCD_SHA256_MISMATCH"):
        engine.select(good["engine_id"], record=record, base=base, require_root=False)
    assert not record.exists()  # nothing was written by a refused select


def test_engine_without_a_supported_site_driver_is_refused(tmp_path, fake_engine_host):
    product, record = tmp_path / "product", tmp_path / "engine.json"
    a = install_unified(tmp_path, product, "a")
    manifest_path = Path(a["engine_root"]) / engine.UNIFIED_MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text())
    manifest["driver_abi"] = 4
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(engine.EngineNotReady, match="DRIVER_ABI_UNSUPPORTED"):
        engine.selection_for_engine(a["engine_id"], record=record, base=_base(product),
                                    require_root=False)


def test_restart_happens_only_while_holding_the_runtime_gate(tmp_path, fake_engine_host):
    product, record = tmp_path / "product", tmp_path / "engine.json"
    out = install_unified(tmp_path, product, "a")
    events = []

    @contextlib.contextmanager
    def gate():
        events.append("gate")
        yield {}
        events.append("released")

    def run(argv, **kw):
        events.append(" ".join(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    engine.select(out["engine_id"], record=record, base=_base(product), require_root=False,
                  restart=True, hold_gate=gate, run=run)
    assert events == ["gate", "systemctl restart plasma-site-worker.service", "released"]

    @contextlib.contextmanager
    def busy():
        raise RuntimeError("ASSET_SET_QUIESCE_NOT_GRANTED")
        yield

    record.unlink()
    with pytest.raises(RuntimeError, match="QUIESCE_NOT_GRANTED"):
        engine.select(out["engine_id"], record=record, base=_base(product), require_root=False,
                      restart=True, hold_gate=busy, run=run)
    assert not record.exists()  # busy Runtime: the selection is not switched


def test_engine_tool_names_no_engine_version_and_installs_nothing():
    source = (ROOT / "scripts" / "ppu_site_engine.py").read_text()
    assert "plasma-swd-" not in source and "5088db4c" not in source
    assert "/opt/plasma/python/" not in source
    # ADR-0011 / U2: openocd-runtime.py is the single engine installer.
    assert "def install(" not in source and "install_selected_admission" not in source
    assert "tarfile" not in source and "candidate-evidence" not in source
