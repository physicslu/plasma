from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
LOCAL_CONTROL_STATION = ROOT / "utilities" / "plasmactl" / "backends" / "plasmactl-local-control-station"
LOCAL_CONTROL_STATION_DOC = ROOT / "docs" / "deployment" / "local-control-station.md"


def test_local_control_station_reachable_target_requires_managed_site_surface() -> None:
    source = LOCAL_CONTROL_STATION.read_text(encoding="utf-8")

    assert "validate_target_control_surface" in source
    assert 'local sites_url="${ppu_endpoint%/}/api/settings/sites"' in source
    assert "target PPU is reachable but managed-control API is unavailable" in source
    assert "configure the full Plasma Gateway endpoint, not a restricted diagnostics/status ingress" in source
    assert "validate_target_control_surface" in source.split("verify_profile()", 1)[1]


def test_swpc_co_resident_control_station_example_uses_full_gateway() -> None:
    script = LOCAL_CONTROL_STATION.read_text(encoding="utf-8")
    document = LOCAL_CONTROL_STATION_DOC.read_text(encoding="utf-8")

    assert "--ppu-endpoint http://127.0.0.1:18080" in script
    assert "--ppu-endpoint http://127.0.0.1:18080" in document
    assert "127.0.0.1:18081" in document
    assert "retired by Issue #549" in document
    assert "must remain unused" in document
