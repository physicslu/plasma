from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from plasma_core.errors import ErrorCode, PlasmaError
from plasma_web import openocd_control_plane as diagnostic


class FakeWorker:
    instances: list["FakeWorker"] = []

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.generation = 0
        self.running = False
        self.__class__.instances.append(self)

    async def start(self):
        self.generation += 1
        self.running = True
        return SimpleNamespace(
            generation=self.generation,
            pid=4321,
            rpc_port=45678,
            running=True,
        )

    async def command(self, command: str, *, timeout_s: float | None = None) -> str:
        assert command == "version"
        assert timeout_s is not None
        return "Open On-Chip Debugger 0.12.0"

    async def stop(self) -> None:
        self.running = False

    def status(self):
        return SimpleNamespace(running=self.running)


ENGINE_ID = "0.12.0+dev-5088db4c9154-34adfdc96611923b"


def _runtime(tmp_path: Path, *, tamper: bool = False) -> dict:
    """A selected Unified engine: the Site Worker's root-owned selection record."""
    import hashlib

    base = tmp_path / "programming-engines" / "openocd"
    root = base / ENGINE_ID
    binary = root / "bin" / "openocd"
    binary.parent.mkdir(parents=True)
    binary.write_text("fake\n", encoding="utf-8")
    binary.chmod(0o755)
    (root / "share" / "openocd" / "scripts").mkdir(parents=True)
    (root / "plasma-runtime.json").write_text(json.dumps({
        "schema_version": 3, "engine_id": ENGINE_ID, "upstream_version": "0.12.0+dev",
        "target_arch": "armv7l"}), encoding="utf-8")
    record = tmp_path / "site-worker-engine.json"
    record.write_text(json.dumps({
        "schema": "plasma.ppu.site-worker-engine.v1", "openocd_root": str(root),
        "openocd_sha256": hashlib.sha256(b"fake\n").hexdigest(),
        "admission_sha256": "0" * 64, "adapter_driver": "plasma_swd", "driver_abi": 5,
        "adapter_khz": 2000}), encoding="utf-8")
    if tamper:
        binary.write_text("swapped\n", encoding="utf-8")
    return {"selection_path": record, "engine_base": base}


def _snapshot() -> dict:
    return {
        "ok": True,
        "ppu": {"ppu_id": "ppu-a", "facility_id": "lab"},
        "sites": [{"site_id": 1}, {"site_id": 2}],
    }


@pytest.mark.asyncio
async def test_control_plane_probe_uses_fixed_version_command_and_stops_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeWorker.instances.clear()
    monkeypatch.setattr(diagnostic, "OpenOCDWorker", FakeWorker)

    result = await diagnostic.execute_openocd_control_plane(
        {"site_id": 2, "timeout_ms": 5000},
        _snapshot(),
        **_runtime(tmp_path),
    )

    assert result["result"] == "PASS"
    assert result["site_id"] == 2
    assert result["openocd_version"] == "0.12.0+dev"
    assert result["engine_id"] == ENGINE_ID
    assert (result["adapter_driver"], result["driver_abi"]) == ("plasma_swd", 5)
    assert FakeWorker.instances[-1].kwargs["executable"].endswith(ENGINE_ID + "/bin/openocd")
    assert result["tcl_rpc_state"] == "pass"
    assert result["rpc_scope"] == "loopback"
    assert result["process_state"] == "stopped"
    assert result["probe_process_state"] == "running"
    assert result["execution_capability"] == "openocd-control-plane-only"
    assert result["hardware_runtime_ready"] is False
    assert FakeWorker.instances[-1].running is False
    assert FakeWorker.instances[-1].kwargs["site_id"] == 2


@pytest.mark.asyncio
async def test_control_plane_request_rejects_arbitrary_tcl_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(diagnostic, "OpenOCDWorker", FakeWorker)
    with pytest.raises(PlasmaError) as caught:
        await diagnostic.execute_openocd_control_plane(
            {"site_id": 1, "timeout_ms": 5000, "command": "shutdown"},
            _snapshot(),
            **_runtime(tmp_path),
        )
    assert caught.value.code == ErrorCode.INVALID_ARGUMENT
    assert "unexpected fields" in caught.value.message


@pytest.mark.asyncio
async def test_control_plane_request_rejects_unknown_site(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(diagnostic, "OpenOCDWorker", FakeWorker)
    with pytest.raises(PlasmaError) as caught:
        await diagnostic.execute_openocd_control_plane(
            {"site_id": 8, "timeout_ms": 5000},
            _snapshot(),
            **_runtime(tmp_path),
        )
    assert caught.value.code == ErrorCode.SITE_INVALID


@pytest.mark.asyncio
async def test_control_plane_refuses_a_selected_binary_that_differs_from_its_digest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(diagnostic, "OpenOCDWorker", FakeWorker)
    with pytest.raises(PlasmaError) as caught:
        await diagnostic.execute_openocd_control_plane(
            {"site_id": 1, "timeout_ms": 5000},
            _snapshot(),
            **_runtime(tmp_path, tamper=True),
        )
    assert caught.value.code == ErrorCode.CONFIG_INVALID


@pytest.mark.asyncio
async def test_control_plane_without_engine_selection_is_not_configured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No Generic receipt fallback: no selection means no diagnostic engine."""
    monkeypatch.setattr(diagnostic, "OpenOCDWorker", FakeWorker)
    receipt = tmp_path / "install" / "openocd-runtime.json"
    receipt.parent.mkdir()
    receipt.write_text(json.dumps({"result": "PASS"}), encoding="utf-8")
    with pytest.raises(PlasmaError) as caught:
        await diagnostic.execute_openocd_control_plane(
            {"site_id": 1, "timeout_ms": 5000},
            _snapshot(),
            selection_path=tmp_path / "missing.json",
            engine_base=tmp_path,
        )
    assert caught.value.code == ErrorCode.INTERFACE_NOT_CONFIGURED
    source = Path(diagnostic.__file__).read_text(encoding="utf-8")
    assert "openocd-runtime.json" not in source
