"""Independent Site Vivado artifact qualifier and operator CLI: HOST-ONLY.

Synthetic XML is ONLY an input mutation fixture. These tests never run Vivado,
OpenOCD, FPGA Manager, Z2, or write connected hardware.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
import json
import xml.etree.ElementTree as ET
import pytest

ROOT = Path(__file__).resolve().parents[2]
PROJECT = ROOT / "pl/projects/z2-swd-independent"


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


swd = load(PROJECT / "verify_hwh.py", "swd_hwh")
script = load(ROOT / "tools/build/pl/plasma_swd_host_build.py", "swd_host_build")


# Host-only excerpt shaped like the actual routed Vivado datasheet; NOT live HW.
ROUTED_FPGA_IO_DATASHEET_FIXTURE = """Input Ports Setup/Hold
clk_fpga_0 | swdio_site1 | FDRE | - | 5.329 (r) | SLOW | -0.699 (r) | SLOW |
clk_fpga_0 | swdio_site2 | FDRE | - | 6.276 (r) | SLOW | -1.348 (r) | SLOW |
Output Ports Clock-to-out
clk_fpga_0 | swclk_site1 | FDRE | - | 13.070 (r) | SLOW | 10.585 (r) | SLOW |
clk_fpga_0 | swclk_site2 | FDRE | - | 14.118 (r) | SLOW | 10.833 (r) | SLOW |
Setup between Clocks
"""

def synthetic_bit(payload: bytes = bytes.fromhex("ffffffffaa995566") * 256) -> bytes:
    """Xilinx BIT envelope around a synthetic payload: format fixture ONLY."""
    out = (9).to_bytes(2, "big") + bytes.fromhex("0ff00ff00ff00ff000") + (1).to_bytes(2, "big")
    for tag, value in ((b"a", b"system_wrapper\0"), (b"b", b"7z020clg400\0"),
                       (b"c", b"2026/11/29\0"), (b"d", b"00:00:00\0")):
        out += tag + len(value).to_bytes(2, "big") + value
    return out + b"e" + len(payload).to_bytes(4, "big") + payload


def fixture_hwh() -> ET.Element:
    root = ET.Element("SYSTEM")
    ET.SubElement(root, "SYSTEMINFO", BOARD="tul.com.tw:pynq-z2:part0:1.0",
                  DEVICE="7z020", PACKAGE="clg400", SPEEDGRADE="-1")
    external = ET.SubElement(root, "EXTERNALPORTS")
    for name in ("DDR_addr", "FIXED_IO_mio", *swd.PINS):
        ET.SubElement(external, "PORT", NAME=name)
    ps = ET.SubElement(root, "MODULE", INSTANCE="ps7_0")
    for key, value in {
        "PCW_GPIO_EMIO_GPIO_ENABLE": "0",
        "PCW_USE_M_AXI_GP0": "1",
        "PCW_CRYSTAL_PERIPHERAL_FREQMHZ": "50.0",
        "PCW_FPGA0_PERIPHERAL_FREQMHZ": "100.000",
    }.items():
        ET.SubElement(ps, "PARAMETER", NAME=key, VALUE=value)
    ET.SubElement(ps, "PORT", NAME="M_AXI_GP0_ACLK",
                  SIGNAME="ps7_0_FCLK_CLK0", CLKFREQUENCY="100000000")
    reset = ET.SubElement(root, "MODULE", INSTANCE="rst_ps7_0_100M")
    ET.SubElement(reset, "PARAMETER", NAME="C_EXT_RESET_HIGH", VALUE="0")
    ET.SubElement(reset, "PORT", NAME="ext_reset_in",
                  SIGNAME="ps7_0_FCLK_RESET0_N")
    fabric = ET.SubElement(root, "MODULE", INSTANCE="axi_interconnect_0")
    ET.SubElement(fabric, "PARAMETER", NAME="NUM_MI", VALUE="4")
    for clock in ("ACLK", "S00_ACLK", "M00_ACLK", "M01_ACLK", "M02_ACLK",
                  "M03_ACLK"):
        ET.SubElement(fabric, "PORT", NAME=clock, SIGNAME="ps7_0_FCLK_CLK0")
    for reset_pin in ("ARESETN", "S00_ARESETN", "M00_ARESETN",
                      "M01_ARESETN", "M02_ARESETN", "M03_ARESETN"):
        ET.SubElement(fabric, "PORT", NAME=reset_pin,
                      SIGNAME="rst_ps7_0_100M_peripheral_aresetn")
    ET.SubElement(fabric, "BUSINTERFACE", NAME="S00_AXI",
                  BUSNAME="ps7_0_M_AXI_GP0")
    ET.SubElement(ps, "BUSINTERFACE", NAME="M_AXI_GP0",
                  BUSNAME="ps7_0_M_AXI_GP0")
    for name, value in swd.BASES.items():
        module = ET.SubElement(root, "MODULE", INSTANCE=name)
        ET.SubElement(module, "PARAMETER", NAME="SITE_ID",
                      VALUE="1" if name.endswith("1") else "2")
        ET.SubElement(module, "PARAMETER", NAME="SITE_BASE_ADDRESS",
                      VALUE=f"0x{value:08x}")
        ET.SubElement(module, "PORT", NAME="s_axi_aclk",
                      SIGNAME="ps7_0_FCLK_CLK0")
        ET.SubElement(module, "PORT", NAME="s_axi_aresetn",
                      SIGNAME="rst_ps7_0_100M_peripheral_aresetn")
        index = 0 if name.endswith("1") else 1
        bus = f"axi_interconnect_0_M{index:02d}_AXI"
        ET.SubElement(module, "BUSINTERFACE", NAME="S_AXI", BUSNAME=bus)
        ET.SubElement(fabric, "BUSINTERFACE", NAME=f"M{index:02d}_AXI",
                      BUSNAME=bus)
        ET.SubElement(root, "MEMRANGE", INSTANCE=name,
                      MASTERBUSINTERFACE="M_AXI_GP0",
                      SLAVEBUSINTERFACE="S_AXI",
                      BASEVALUE=f"0x{value:08x}",
                      HIGHVALUE=f"0x{value + 0xfff:08x}")
    common = ET.SubElement(root, "MODULE", INSTANCE="opp_common")
    for key, value in {"IMAGE_ID": f"0x{swd.IMAGE_ID:032x}",
                       "BUILD_ID": "0x" + "a" * 32,
                       "SITE_PRESENT": "3", "SITE_READY": "0",
                       "CAPABILITIES": "0", "PPU_STATUS": "0"}.items():
        ET.SubElement(common, "PARAMETER", NAME=key, VALUE=value)
    ET.SubElement(common, "PORT", NAME="s_axi_aclk",
                  SIGNAME="ps7_0_FCLK_CLK0")
    ET.SubElement(common, "PORT", NAME="s_axi_aresetn",
                  SIGNAME="rst_ps7_0_100M_peripheral_aresetn")
    ET.SubElement(common, "BUSINTERFACE", NAME="s_axi",
                  BUSNAME="axi_interconnect_0_M02_AXI")
    ET.SubElement(fabric, "BUSINTERFACE", NAME="M02_AXI",
                  BUSNAME="axi_interconnect_0_M02_AXI")
    ET.SubElement(root, "MEMRANGE", INSTANCE="opp_common",
                  MASTERBUSINTERFACE="M_AXI_GP0", SLAVEBUSINTERFACE="s_axi",
                  BASEVALUE="0x43c03000", HIGHVALUE="0x43c03fff")
    lt02 = ET.SubElement(root, "MODULE", INSTANCE="lt02_diag")
    ET.SubElement(lt02, "PARAMETER", NAME="AXI_BASE_ADDRESS", VALUE="0x43C0F000")
    ET.SubElement(lt02, "PORT", NAME="s_axi_aclk", SIGNAME="ps7_0_FCLK_CLK0")
    ET.SubElement(lt02, "PORT", NAME="s_axi_aresetn",
                  SIGNAME="rst_ps7_0_100M_peripheral_aresetn")
    ET.SubElement(lt02, "BUSINTERFACE", NAME="S_AXI",
                  BUSNAME="axi_interconnect_0_M03_AXI")
    ET.SubElement(fabric, "BUSINTERFACE", NAME="M03_AXI",
                  BUSNAME="axi_interconnect_0_M03_AXI")
    ET.SubElement(root, "MEMRANGE", INSTANCE="lt02_diag",
                  MASTERBUSINTERFACE="M_AXI_GP0", SLAVEBUSINTERFACE="S_AXI",
                  BASEVALUE="0x43c0f000", HIGHVALUE="0x43c0ffff")
    return root


def test_hwh_common_and_two_real_slaves_are_not_f1b_composite():
    result = swd.validate_hwh(fixture_hwh(), "a" * 40)
    assert result["site_count_implemented"] == 2
    assert result["regions"]["swd_site1"]["base"] == "0x43C01000"
    assert result["regions"]["swd_site2"]["base"] == "0x43C02000"
    assert result["regions"]["opp_common"]["base"] == "0x43C03000"
    assert result["regions"]["lt02_diag"] == {
        "base": "0x43C0F000", "size": 4096, "resource": "lt02-diag-v1"}
    assert result["real_target_qualified"] is False


def test_hwh_common_parameter_literal_formats():
    assert swd.wide_number(f"128'h{swd.IMAGE_ID:032x}") == swd.IMAGE_ID
    assert swd.wide_number("32'h00000003") == 3
    assert swd.wide_number("64'd0") == 0


@pytest.mark.parametrize("tamper,expected", [
    ("missing_common", "OPP_HWH_REQUIRES_FOUR_AXI_REGIONS"),
    ("missing_site", "OPP_HWH_REQUIRES_FOUR_AXI_REGIONS"),
    ("lt02_at_future_site3", "OPP_HWH_WINDOW_MISMATCH"),
    ("lt02_wrong_param", "OPP_HWH_LT02_PARAM_OR_CLOCK_MISMATCH"),
    ("lt02_wrong_route", "OPP_HWH_INTERCONNECT_ROUTE_MISMATCH"),
    ("wrong_common_mem_intf", "OPP_HWH_UNEXPECTED_OR_DUPLICATE_SLAVE"),
    ("wrong_common_bus_intf", "OPP_HWH_INTERCONNECT_ROUTE_MISMATCH"),
    ("old_composite", "OPP_HWH_UNEXPECTED_OR_DUPLICATE_SLAVE"),
    ("wrong_base", "OPP_HWH_WINDOW_MISMATCH"),
    ("duplicate_site", "OPP_HWH_UNEXPECTED_OR_DUPLICATE_SLAVE"),
    ("wrong_route", "OPP_HWH_INTERCONNECT_ROUTE_MISMATCH"),
    ("wrong_fabric_reset", "OPP_HWH_INTERCONNECT_CLOCK_RESET_MISMATCH"),
    ("wrong_build_id", "OPP_HWH_BUILD_ID_MISMATCH"),
    ("false_ready", "OPP_HWH_COMMON_IDENTITY_OR_STATUS_MISMATCH"),
    ("wrong_clock", "SWD_HWH_FCLK_FREQUENCY_MISMATCH"),
    ("wrong_reset", "SWD_HWH_RESET_SOURCE_MISMATCH"),
    ("wrong_id", "SWD_HWH_SITE_PARAM_MISMATCH"),
    ("gpio", "SWD_HWH_WRONG_EXTERNAL_SWDPADS"),
    ("drop_pmod", "SWD_HWH_WRONG_EXTERNAL_SWDPADS"),
])
def test_reject_unsafe_or_fabricated_hwh(tamper, expected):
    h = fixture_hwh()
    mem = list(h.iter("MEMRANGE"))
    by_name = {m.get("INSTANCE"): m for m in mem}
    modules = {m.get("INSTANCE"): m for m in h.iter("MODULE")}
    if tamper == "missing_common":
        h.remove(by_name["opp_common"])
    elif tamper == "lt02_at_future_site3":
        by_name["lt02_diag"].set("BASEVALUE", "0x43c04000")
        by_name["lt02_diag"].set("HIGHVALUE", "0x43c04fff")
    elif tamper == "lt02_wrong_param":
        modules["lt02_diag"].find("PARAMETER").set("VALUE", "0x40004000")
    elif tamper == "lt02_wrong_route":
        modules["lt02_diag"].find("BUSINTERFACE").set("BUSNAME", "unrelated")
    elif tamper == "missing_site":
        h.remove(mem[1])
    elif tamper == "wrong_common_mem_intf":
        by_name["opp_common"].set("SLAVEBUSINTERFACE", "S_AXI")
    elif tamper == "wrong_common_bus_intf":
        next(b for b in modules["opp_common"].iter("BUSINTERFACE")
             if b.get("NAME") == "s_axi").set("NAME", "S_AXI")
    elif tamper == "old_composite":
        mem[0].set("INSTANCE", "mpe_0")
    elif tamper == "wrong_base":
        mem[1].set("BASEVALUE", "0x40000000")
    elif tamper == "duplicate_site":
        mem[1].set("INSTANCE", "swd_site1")
    elif tamper == "wrong_route":
        next(b for b in modules["opp_common"].iter("BUSINTERFACE")
             if b.get("NAME") == "s_axi").set("BUSNAME", "unrelated")
    elif tamper == "wrong_fabric_reset":
        next(p for p in modules["axi_interconnect_0"].iter("PORT")
             if p.get("NAME") == "M02_ARESETN").set("SIGNAME", "unrelated")
    elif tamper == "wrong_build_id":
        next(p for p in modules["opp_common"].iter("PARAMETER")
             if p.get("NAME") == "BUILD_ID").set("VALUE", "0x0")
    elif tamper == "false_ready":
        next(p for p in modules["opp_common"].iter("PARAMETER")
             if p.get("NAME") == "SITE_READY").set("VALUE", "3")
    elif tamper == "wrong_clock":
        modules["ps7_0"].find("PORT").set("CLKFREQUENCY", "50000000")
    elif tamper == "wrong_reset":
        modules["rst_ps7_0_100M"].find("PORT").set("SIGNAME", "unsafe")
    elif tamper == "wrong_id":
        modules["swd_site2"].find("PARAMETER").set("VALUE", "1")
    elif tamper == "gpio":
        ET.SubElement(h.find("EXTERNALPORTS"), "PORT", NAME="gpio_extra")
    elif tamper == "drop_pmod":
        external = h.find("EXTERNALPORTS")
        for port in external.findall("PORT"):
            if port.get("NAME") == "swdio_site2":
                external.remove(port)
    with pytest.raises(swd.SWDBuildDenied, match=expected):
        swd.validate_hwh(h, "a" * 40)


def test_artifact_requires_real_tcl_marker_and_records_no_hardware(tmp_path):
    hwh = tmp_path / "system.hwh"
    ET.ElementTree(fixture_hwh()).write(hwh, encoding="utf-8")
    bit = tmp_path / "system_wrapper.bit"
    bit.write_bytes(synthetic_bit())
    reports = tmp_path / "reports"
    reports.mkdir()
    for name in swd.REPORT_NAMES:
        (reports / name).write_text("Synthetic regression fixture ONLY\n")
    (reports / "check_timing.rpt").write_text(
        "5. checking no_input_delay (2)\\n"
        "6. checking no_output_delay (4)\\n")
    (reports / "methodology.rpt").write_text(
        "| TIMING-18 | Warning | Missing input or output delay | 6 |\\n")
    (reports / "datasheet_io.rpt").write_text(
        ROUTED_FPGA_IO_DATASHEET_FIXTURE, encoding="utf-8")
    xdc = ROOT / "pl/constraints/pynq-z2/z2-swd-independent.xdc"
    sha = "a" * 40
    with pytest.raises(swd.SWDBuildDenied, match="SWD_BUILD_TCL_SIGNOFF_MARKER_MISSING"):
        swd.verify_artifacts(hwh=hwh, bit=bit, reports=reports,
                             xdc=xdc, source_sha=sha)
    result = swd.verify_artifacts(
        hwh=hwh, bit=bit, reports=reports, xdc=xdc, source_sha=sha,
        build_stdout="SWD_HOST_IMPL_REPORTS_TIMING_DRC_PASS")
    assert len(result["bit_sha256"]) == 64
    assert result["host_build_status"] == "SUPERVISOR_REVIEW_REQUIRED"
    assert result["z2_hil"] == "NOT_RUN"
    assert result["openocd_swd"] == "NOT_QUALIFIED"
    assert result["fpga_only_swd_rx_ideal_budget"]["candidate_hw_max_swd_hz"] == 12500000
    assert result["external_swd_io_timing"]["timing18_warnings"] == 6

    # The merged generic Path 2 interface supplies build= rather than
    # xdc/build_stdout. It must preserve every project-specific safety gate.
    (tmp_path / "vivado-stdout.log").write_text(
        "SWD_HOST_IMPL_REPORTS_TIMING_DRC_PASS setup=1.0 hold=0.1\n"
        "OPP_COMMON_SWD5_HOST_BUILD_EVIDENCE_READY_REVIEW_REQUIRED\n")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "system_wrapper.bit").write_bytes(bit.read_bytes())
    (artifacts / "system.hwh").write_bytes(hwh.read_bytes())
    run = tmp_path / "project/z2_swd_independent.runs/impl_1"
    run.mkdir(parents=True)
    (run / "system_wrapper.bit").write_bytes(bit.read_bytes())
    generic = swd.verify_artifacts(
        hwh=hwh, bit=bit, reports=reports, source_sha=sha, build=tmp_path)
    assert generic["map"] == result["hwh"]["regions"]
    assert generic["bit_sha256"] == result["bit_sha256"]
    assert generic["report_sha256"] == result["report_sha256"]
    assert generic["external_swd_io_timing"]["gate"] == (
        "BLOCKED_MISSING_OFFCHIP_TIMING")
    assert generic["external_swd_io_timing"]["external_io_timing_qualified"] is False
    assert generic["physical_image_loaded"] == "NOT_RUN"
    assert generic["z2_hil"] == "NOT_RUN"
    assert generic["manifest_sha256"] == swd.sha256(
        artifacts / "plasma-image-manifest.json")
    assert generic["bin_sha256"] == swd.sha256(artifacts / "system_wrapper.bin")
    (artifacts / "system.hwh").write_bytes(hwh.read_bytes() + b"\n")
    with pytest.raises(swd.SWDBuildDenied,
                       match="OPP_PAIRED_ARTIFACT_MISMATCH"):
        swd.pair_manifest(tmp_path, sha, hwh)

    (tmp_path / "vivado-stdout.log").write_text(
        "OPP_COMMON_SWD5_HOST_BUILD_EVIDENCE_READY_REVIEW_REQUIRED\n")
    with pytest.raises(swd.SWDBuildDenied,
                       match="SWD_BUILD_TCL_SIGNOFF_MARKER_MISSING"):
        swd.verify_artifacts(hwh=hwh, bit=bit, reports=reports,
                             source_sha=sha, build=tmp_path)
    (tmp_path / "vivado-stdout.log").unlink()
    with pytest.raises(swd.SWDBuildDenied,
                       match="SWD_GENERIC_BUILD_LOG_MISSING_OR_UNSAFE"):
        swd.verify_artifacts(hwh=hwh, bit=bit, reports=reports,
                             source_sha=sha, build=tmp_path)


def test_real_swd_timing18_report_fixture_is_blocked(tmp_path):
    # Exact counts, severity, and Tcl report headline from real SWPC run.
    (tmp_path / "check_timing.rpt").write_text(
        "5. checking no_input_delay (2)\\n"
        "6. checking no_output_delay (4)\\n"
        "There are 2 input ports with no input delay specified. (HIGH)\\n"
        "swdio_site1\\nswdio_site2\\n"
        "swdclk_site1\\nswdclk_site2\\n")
    (tmp_path / "methodology.rpt").write_text(
        "| TIMING-18 | Warning | Missing input or output delay | 6 |\\n")
    x = swd.audit_external_io_timing(tmp_path)
    assert x["timing18_warnings"] == 6
    assert x["unconstrained_input_ports"] == 2
    assert x["unconstrained_output_ports"] == 4
    assert x["gate"] == "BLOCKED_MISSING_OFFCHIP_TIMING"
    assert x["external_io_timing_qualified"] is False


def test_zero_warnings_still_requires_real_timing_profile(tmp_path):
    (tmp_path / "check_timing.rpt").write_text(
        "5. checking no_input_delay (0)\\n6. checking no_output_delay (0)\\n")
    (tmp_path / "methodology.rpt").write_text("No timing methodology violations\\n")
    x = swd.audit_external_io_timing(tmp_path)
    assert x["gate"] == "PENDING_SOURCE_REVIEWED_TARGET_BOARD_BUDGET"
    assert x["external_io_timing_qualified"] is False


def test_inconsistent_timing_report_is_rejected(tmp_path):
    (tmp_path / "check_timing.rpt").write_text(
        "5. checking no_input_delay (2)\\n6. checking no_output_delay (4)\\n")
    (tmp_path / "methodology.rpt").write_text(
        "| TIMING-18 | Warning | Missing input or output delay | 5 |\\n")
    with pytest.raises(swd.SWDBuildDenied, match="SWD_IO_TIMING_REPORTS_DISAGREE"):
        swd.audit_external_io_timing(tmp_path)


def test_routed_fpga_only_rx_budget_fails_fast_before_target_tco(tmp_path):
    (tmp_path / "datasheet_io.rpt").write_text(
        ROUTED_FPGA_IO_DATASHEET_FIXTURE, encoding="utf-8")
    result = swd.fpga_only_swd_rx_ideal_budget(tmp_path)
    assert result["fclk_hz"] == 100000000
    assert result["candidate_hw_max_swd_hz"] == 12500000
    assert result["candidate_max_half_period_ns"] == 40.0
    site1 = result["estimated_ideal_fpga_only"]["site1"]
    site2 = result["estimated_ideal_fpga_only"]["site2"]
    assert site1["necessary_fpga_only_halfcycle_ns"] == 18.399
    assert site1["unqualified_25mhz_ideal_margin_ns"] == 1.601
    assert site2["necessary_fpga_only_halfcycle_ns"] == 20.394
    assert site2["unqualified_25mhz_ideal_margin_ns"] == -0.394
    assert site1["candidate_12_5mhz_fpga_only_margin_ns"] == 21.601
    assert site2["candidate_12_5mhz_fpga_only_margin_ns"] == 19.606
    assert result["external_timing_qualified"] is False


def test_fpga_rx_budget_fails_closed_on_missing_pad_or_bad_value(tmp_path):
    path = tmp_path / "datasheet_io.rpt"
    path.write_text(ROUTED_FPGA_IO_DATASHEET_FIXTURE.replace(
        "swclk_site2", "SWCLK_UNKNOWN"), encoding="utf-8")
    with pytest.raises(swd.SWDBuildDenied,
                       match="SWD_FPGA_DATASHEET_PORT_ABSENT_OR_DUPLICATE"):
        swd.fpga_only_swd_rx_ideal_budget(tmp_path)
    path.write_text(ROUTED_FPGA_IO_DATASHEET_FIXTURE.replace(
        "14.118 (r)", "INVALID"), encoding="utf-8")
    with pytest.raises(swd.SWDBuildDenied,
                       match="SWD_FPGA_DATASHEET_BAD_NUMBER"):
        swd.fpga_only_swd_rx_ideal_budget(tmp_path)


def test_operator_entry_is_exact_source_pinned_and_no_root_workflow():
    assert script.VIVADO_TIMEOUT < script.RUNNER_TIMEOUT_EXPECTED == 1800
    assert script.BOARD_SHA == "e02d6a3866b5465218f777168cdc51344ac94e07"
    with pytest.raises(script.BuildRejected, match="SWD_SOURCE_SHA_INVALID"):
        script.validate_source("unverified")
    with pytest.raises(script.BuildRejected, match="SWD_SOURCE_PIN_MISMATCH"):
        script.validate_source("a" * 40)
    body = (ROOT / "tools/build/pl/plasma_swd_host_build.py").read_text()
    for forbidden in ("fpga_manager", "z2-root-operation",
                      "plasma_vivado_host_build", "sudo -S", "scp "):
        assert forbidden not in body.lower() or forbidden == "fpga_manager" and "No SSH" in body
    assert 'PLASMA_BOARD_REPO' in body and "XILINXD_LICENSE_FILE" in body


def test_cloned_source_not_counted_as_hardware_build():
    script_text = (ROOT / "tools/build/pl/plasma_swd_host_build.py").read_text()
    assert "PREFLIGHT_ONLY_NOT_BUILD" in script_text
    assert "SWPC_HOST_BUILD_ARTIFACTS_VERIFY_REVIEW_REQUIRED" in script_text
    assert "SWD_VIVADO_BUILD_FAILED" in script_text
    assert "SWD_VIVADO_BUILD_TIMED_OUT_STARTED" in script_text
    assert "z2_hil" in script_text and "NOT_RUN" in script_text


def test_paired_candidate_manifest_is_root_devmem_resource_image(tmp_path):
    """The emitted Manifest must parse in Root and match the HWH exactly."""
    from pl.hil import fpga_image_root as root
    from pl.hil import fpga_image_guard as guard
    impl = tmp_path / "project/z2_swd_independent.runs/impl_1"
    impl.mkdir(parents=True)
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    hwh = tmp_path / "system.hwh"
    ET.ElementTree(fixture_hwh()).write(hwh, encoding="utf-8")
    (impl / "system_wrapper.bit").write_bytes(synthetic_bit())
    (artifacts / "system_wrapper.bit").write_bytes(synthetic_bit())
    (artifacts / "system.hwh").write_bytes(hwh.read_bytes())
    paired = swd.pair_manifest(tmp_path, "b" * 40, hwh)
    release = root.parse_image_manifest_bytes(
        (artifacts / "plasma-image-manifest.json").read_bytes())
    assert paired["image_id"] == "z2-swd-opp-v1-" + "b" * 12
    assert release.firmware_name == "plasma-swd-opp-" + "b" * 12 + ".bin"
    assert release.expected_uio["backend"] == "devmem"
    assert release.abi_version == 0x00050001
    assert list(guard.devmem_resources(release)) == [
        "swd-v5-site1", "swd-v5-site2", "opp-common-v1", "lt02-diag-v1"]
    assert (release.axi_base, release.axi_bytes) == (0x43C01000, 0xF000)
    firmware = (artifacts / "system_wrapper.bin").read_bytes()
    assert firmware[:8] == bytes.fromhex("ffffffff665599aa")  # word byte-swapped
    assert firmware.endswith(bytes.fromhex("00000020"))      # Bootgen 2026.1 NOP
    assert release.firmware_sha256 == swd.sha256(artifacts / "system_wrapper.bin")


@pytest.mark.parametrize("bit,code", [
    (b"\xAA" * 4096, "OPP_BIT_ENVELOPE_INVALID"),
    (synthetic_bit()[:-2], "OPP_BIT_ENVELOPE_INVALID"),
    (synthetic_bit().replace(b"7z020clg400", b"7z010clg400"), "OPP_BIT_PART_MISMATCH"),
    (synthetic_bit(b"\x00" * 64), "OPP_BIN_SYNC_WORD_MISSING"),
])
def test_zynq_bin_conversion_rejects_bad_bit(bit, code):
    with pytest.raises(swd.SWDBuildDenied, match=code):
        swd.zynq_fpga_manager_bin(bit)
