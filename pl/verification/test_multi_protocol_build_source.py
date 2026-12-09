"""Host-only source and verifier checks; not a Vivado build."""
from pathlib import Path
import importlib.util
import subprocess
import re
import xml.etree.ElementTree as ET
import pytest
from cocotb_test.simulator import run

PL=Path(__file__).resolve().parents[1]
PROJECT=PL/"projects/multi-protocol-native"
spec=importlib.util.spec_from_file_location("multi_hwh",PROJECT/"verify_hwh.py")
v=importlib.util.module_from_spec(spec)
spec.loader.exec_module(v)

def test_board_profiles(tmp_path):
    master=(PL/"constraints/pynq-z2/pynq-z2-base.xdc").read_text()
    allowed=set(re.findall(r"PACKAGE_PIN\s+([A-Z]+\d+)\s+IOSTANDARD LVCMOS33",master))
    for target in v.PARTS:
        xdc=tmp_path/f"{target}.xdc"
        script=f'source {{{PROJECT/"board_profiles.tcl"}}}\nplasma_board::write_xdc {target} 4 {{{xdc}}}\n'
        out=subprocess.run(["tclsh"],input=script,text=True,capture_output=True,check=True)
        assert not out.stderr
        pins=re.findall(r"PACKAGE_PIN\s+([A-Z]+\d+)",xdc.read_text())
        # IP-2E: 12 pads per Site, no external PERMIT/FAULT ports or pulls.
        assert len(pins)==len(set(pins))==48
        assert not re.search(r"permit|fault|PULL",xdc.read_text(),re.I)
        if target=="pynq-z2":
            assert set(pins)<=allowed
            assert pins[:2]==["Y18","Y19"] and pins[12:14]==["W14","Y14"]

def test_pad_guard(tmp_path):
    run(simulator="icarus",verilog_sources=[str(PL/p) for p in
        ("rtl/site/site_pad_guard.sv","sim/IOBUF.sv")],toplevel="site_pad_guard",
        module="test_site_pad_guard",compile_args=["-g2012"],timescale="1ns/1ps",
        python_search=[str(PL/"verification/cocotb")],sim_build=str(tmp_path/"sim"))

def test_hwh_verifier_negative_control(tmp_path):
    # A synthetic fixture only tests the verifier, never claims real HWH.
    n,mask=2,9
    image_id="1"*32;source="2"*40
    root=ET.Element("HWH")
    expected=v.address_map(n,mask)
    modules={}
    for name in set(expected)|{"ps7_0","root_axi","reset_100m"}:
        modules[name]=ET.SubElement(root,"MODULE",INSTANCE=name)
    def add(name,key,value):
        ET.SubElement(modules[name],"PARAMETER",NAME=key,VALUE=str(value))
    for k,val in (("IMAGE_ID",int(image_id,16)),("BUILD_ID",int(source[:32],16)),
                  ("CAPABILITIES",mask),("SITE_PRESENT",3),("SITE_READY",0)):
        add("opp_common",k,val)
    for s in (1,2):
        for bit,kind in enumerate(v.PROTOCOLS):
            add(f"gpio_site{s}","ENABLE_"+kind.upper(),(mask>>bit)&1)
        add(f"swd_site{s}","SITE_ID",s)
        add(f"swd_site{s}","SITE_BASE_ADDRESS",expected[f"swd_site{s}"][0])
    for name,(base,size) in expected.items():
        ET.SubElement(root,"MEMRANGE",INSTANCE=name,MASTERBUSINTERFACE="M_AXI_GP0",
                      BASEVALUE=hex(base),HIGHVALUE=hex(base+size-1))
    path=tmp_path/"fixture.hwh"
    ET.ElementTree(root).write(path)
    assert v.verify(path,n,mask,image_id,source)==expected
    ET.SubElement(root,"MODULE",INSTANCE="uart_site1")
    ET.ElementTree(root).write(path)
    with pytest.raises(ValueError,match="HWH_DISABLED_OR_MISSING_IP"):
        v.verify(path,n,mask,image_id,source)

@pytest.mark.parametrize("n",[1,2,4])
def test_z7_lite_r11_symmetric_pin_contract(tmp_path,n):
    # Independent R11 vendor header reference in physical contact order.
    # "-" represents a supply or ground; last eight are not allocated.
    headers={
        "JP1":"N17 P18 R16 R17 T16 U17 W18 W19 Y18 Y19 - - Y16 Y17 V17 V18 W14 Y14 V16 W16 T17 R18 V12 W13 T14 T15 T11 T10 - - V15 W15 P14 R14 U14 U15 U13 V13 T12 U12".split(),
        "JP2":"L16 L17 H15 G15 F16 F17 E18 E19 B19 A20 - - D19 D20 E17 D18 H16 H17 G19 G20 J18 H18 K16 J16 C20 B20 G17 G18 - - L19 L20 F19 F20 M19 M20 K19 J19 J20 H20".split(),
    }
    xdc=tmp_path/"board.xdc"
    script=f'source {{{PROJECT/"board_profiles.tcl"}}}\nplasma_board::write_xdc z7-lite {n} {{{xdc}}}\n'
    out=subprocess.run(["tclsh"],input=script,text=True,capture_output=True,check=True)
    assert not out.stderr
    lines=xdc.read_text().splitlines()
    assert len(lines)==12*n
    for s in range(1,n+1):
        # IP-2E: former PERMIT/FAULT contacts 15/16 and 31/32 are unallocated.
        contacts=list(range(1,11))+[13,14] if s%2 else list(range(17,29))
        header=headers["JP1" if s<=2 else "JP2"]
        for idx,contact in enumerate(contacts):
            expected=f"set_property -dict {{PACKAGE_PIN {header[contact-1]} IOSTANDARD LVCMOS33}} [get_ports {{site{s}_pads[{idx}]}}]"
            assert lines[(s-1)*12+idx]==expected
    pins=re.findall(r"PACKAGE_PIN\s+([A-Z]+\d+)",xdc.read_text())
    assert len(set(pins))==12*n
    assert not {"T12","U12"}.intersection(pins)

def test_reset_and_native_clock_contract():
    # V1 native simulation found aux_reset_in (propagated ACTIVE_LOW) tied to 0,
    # holding every PL peripheral in reset; keep the inactive tie-off and the
    # single 100 MHz AXI domain (SPI CDC inside the AMD IP, no auto_cc/reset_spi).
    bd=(PROJECT/"create_block_design.tcl").read_text()
    site=(PROJECT/"create_native_site.tcl").read_text()
    assert "net one/dout reset_100m/aux_reset_in" in bd
    assert "zero/dout reset_100m/aux_reset_in" not in bd
    assert "RESET_POLARITY_UNEXPECTED" in bd and "RESET_TIE_OFF_MISMATCH" in bd
    assert "reset_spi" not in bd and not re.search(r"\bspi_mi\b", bd + site)
    assert "CONFIG.Async_Clk 0" in site and "CONFIG.ACLK_ASYNC 1" in site
    assert "CONFIG.C_SCK_RATIO 2" in site
    assert "rate_pending $mux/rate_pending" in bd
    assert "rate_site_idle $guard/site_idle" in bd
    assert v.address_map(4,15,programmable=True)["clkdiv_site4"] == (0x43630000,4096)
    assert v.address_map(4,15,programmable=True)["spi_bus_site4"] == (0x43230000,65536)
    sim=(PROJECT/"simulate_native.tcl").read_text()
    assert "SIM_SOURCE_IN_SYNTHESIS_SET" in sim and "add_files -fileset sim_1" in sim
    build=(PROJECT/"create_project.tcl").read_text()
    assert "native_protocol_peers" not in build and "multi_protocol_native_tb" not in build

def test_internal_safety_constants_no_external_ports():
    # IP-2E: guard inputs tied to the BD constants; only the 12-pad bus is
    # external. Guard RTL keeps permit_i/fault_i for independent injection.
    bd=(PROJECT/"create_block_design.tcl").read_text()
    assert "net one/dout $pads/permit_i" in bd
    assert "net zero/dout $pads/fault_i" in bd
    assert "make_bd_pins_external -name site${s}_pads [pin $pads/pads]" in bd
    assert not re.search(r"site\$\{s\}_(permit|fault)",bd)
    guard=(PL/"rtl/site/site_pad_guard.sv").read_text()
    assert "input logic permit_i, fault_i" in guard
    tb=(PL/"sim/multi_protocol_native_tb.sv").read_text()
    assert not re.search(r"\.site\d_(permit|fault)",tb)
    # Never force the constant-driven ports: that forces the shared nets.
    assert "force dut.system_i.pad_site1.inst.safe_raw = 1'b0;" in tb
    assert not re.search(r"force\s+\S*(permit_i|fault_i)",tb)
    assert "plasma-multi-v3" in (PROJECT/"verify_hwh.py").read_text()
    assert "plasma-multi-v2" not in (PROJECT/"verify_hwh.py").read_text()


def test_spi_clock_divider_candidate(tmp_path):
    # Host RTL only, no native AMD IP model or hardware claim.
    output = tmp_path / "spi_divider.vvp"
    subprocess.run(["iverilog", "-g2012", "-s", "spi_clock_divider_tb",
                    "-o", str(output), str(PL/"rtl/site/spi_clock_divider.sv"),
                    str(PL/"sim/spi_clock_divider_tb.sv")], check=True)
    result = subprocess.run(["vvp", str(output)], text=True, capture_output=True,
                            check=True, timeout=30)
    assert "SPI_CLOCK_DIVIDER_HOST PASS" in result.stdout


def test_programmable_pynq_host_build_exercises_root_bundle():
    # The wrapper must use the existing paired BIT/BIN/HWH/Root verifier
    # on real output, not merely emit the engineering manifest.
    wrapper=(PL.parent/"tools/build/pl/plasma_multi_protocol_host_build.py").read_text()
    assert 'if programmable_spi and a.target == "pynq-z2":' in wrapper
    assert 'v.fpga_bundle(out, a.source_sha, a.sites, a.mask,' in wrapper
    assert 'root_bundle_validation.rpt' in wrapper
    assert 'HOST_BUNDLE_AUTHORITY_INVALID' in wrapper


def test_spi_router_iob_property_correction_is_exact_and_not_waiver():
    source = (PROJECT/"create_project.tcl").read_text()
    assert "spi_router_iob.xdc" in source
    assert "NO_DUAL_QUAD_MODE.QSPI_NORMAL/IO1_I_REG" in source
    assert "SCK_O_NE_4_FDRE_INST" in source
    assert "NAME == %s" in source
    driver = (PROJECT/"build_bitstream.tcl").read_text()
    assert "MULTI_SPI_ROUTER_IOB_CELL_MISSING" in driver
    assert "MULTI_SPI_ROUTER_IOB_PROPERTY_MISMATCH" in driver
    assert "spi_router_iob.rpt" in driver
    assert "puts $f [format {if" not in source
    assert "set_property IOB FALSE $spi_internal_reg" in source
    assert "set_property PROCESSING_ORDER LATE [get_files $iob_xdc]" in source
    assert "set_false_path" not in source and "create_waiver" not in source


def test_routed_hold_only_failure_attempts_physical_repair_before_signoff():
    build = (PROJECT/"build_bitstream.tcl").read_text()
    assert 'if {$pre_hold < 0}' in build
    assert 'phys_opt_design -aggressive_hold_fix' in build
    assert 'MULTI_POST_ROUTE_HOLD_OPT WNS=' in build
    assert build.index('phys_opt_design -aggressive_hold_fix') < build.index('report_timing_summary -file')
    assert 'if {$wns < 0 || $whs < 0} {error "MULTI_TIMING_FAIL"}' in build
