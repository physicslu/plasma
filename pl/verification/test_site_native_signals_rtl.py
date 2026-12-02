from pathlib import Path
import subprocess
from cocotb_test.simulator import run

PL = Path(__file__).resolve().parents[1]

def test_native_signals(tmp_path):
    run(simulator="icarus", verilog_sources=[str(PL / "rtl/site/site_native_signals.sv")],
        toplevel="site_native_signals", module="test_site_native_signals",
        compile_args=["-g2012"], timescale="1ns/1ps",
        python_search=[str(PL / "verification/cocotb")], sim_build=str(tmp_path / "sim"))

def test_native_address_plan():
    # Execute the actual Tcl address allocator, not a Python reproduction.
    script = PL / "projects/multi-protocol-native/create_native_site.tcl"
    result = subprocess.run(["tclsh"], input=f"""
source {{{script}}}
foreach site {{1 2 3 4}} {{
    puts [plasma_native::addresses $site]
}}
if {{![catch {{plasma_native::addresses 0}}] ||
     ![catch {{plasma_native::addresses 5}}]}} {{exit 1}}
""", text=True, capture_output=True, check=True)
    assert not result.stderr
    windows = []
    for line in result.stdout.splitlines():
        pairs = line.split()
        assert pairs[::2] == ["uart", "spi", "iic", "gpio"]
        windows.extend(int(x,16) for x in pairs[1::2])
    assert len(windows) == len(set(windows)) == 16
    assert windows[:4] == [0x43100000,0x43200000,0x43300000,0x43400000]
    assert windows[-4:] == [0x43130000,0x43230000,0x43330000,0x43430000]
    assert all(a % 0x10000 == 0 for a in windows)
    assert all(not (a <= old < a+0x10000) for a in windows
               for old in (0x43c01000,0x43c02000,0x43c03000,0x43c04000,0x43c05000,0x43c0f000))
