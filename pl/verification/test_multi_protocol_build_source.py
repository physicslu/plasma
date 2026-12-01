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
        assert len(pins)==len(set(pins))==56
        assert xdc.read_text().count("PULLDOWN TRUE")==4
        assert xdc.read_text().count("PULLUP TRUE")==4
        if target=="pynq-z2":
            assert set(pins)<=allowed
            assert pins[:2]==["Y18","Y19"] and pins[14:16]==["W14","Y14"]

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
    assert len(lines)==14*n
    for s in range(1,n+1):
        contacts=list(range(1,11))+list(range(13,17)) if s%2 else list(range(17,29))+[31,32]
        header=headers["JP1" if s<=2 else "JP2"]
        for idx,contact in enumerate(contacts):
            port=f"site{s}_pads[{idx}]" if idx<12 else f"site{s}_"+("permit" if idx==12 else "fault")
            pull="" if idx<12 else (" PULLDOWN TRUE" if idx==12 else " PULLUP TRUE")
            expected=f"set_property -dict {{PACKAGE_PIN {header[contact-1]} IOSTANDARD LVCMOS33{pull}}} [get_ports {{{port}}}]"
            assert lines[(s-1)*14+idx]==expected
    pins=re.findall(r"PACKAGE_PIN\s+([A-Z]+\d+)",xdc.read_text())
    assert len(set(pins))==14*n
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
    assert "CONFIG.Async_Clk 1" in site
    sim=(PROJECT/"simulate_native.tcl").read_text()
    assert "SIM_SOURCE_IN_SYNTHESIS_SET" in sim and "add_files -fileset sim_1" in sim
    build=(PROJECT/"create_project.tcl").read_text()
    assert "native_protocol_peers" not in build and "multi_protocol_native_tb" not in build
