from pathlib import Path
import subprocess
import pytest
from cocotb_test.simulator import run

PL = Path(__file__).resolve().parents[1]
PROTOCOLS = ("SWD","UART","SPI","IIC")

@pytest.mark.parametrize("mask", [15,1,2,4,8,3,9])
def test_routing_configuration(tmp_path,mask):
    run(simulator="icarus", verilog_sources=[str(PL / "rtl/site" / p)
        for p in ("site_pin_mux.sv","site_pin_axi.sv")],
        toplevel="site_pin_axi", module="test_site_pin_config",
        parameters={f"ENABLE_{p}":(mask >> i)&1 for i,p in enumerate(PROTOCOLS)},
        extra_env={"PLASMA_TEST_PROTOCOL_MASK":str(mask)},
        compile_args=["-g2012"],timescale="1ns/1ps",
        python_search=[str(PL / "verification/cocotb")],sim_build=str(tmp_path/"sim"))

def test_all_compile_configurations():
    # Evaluate production Tcl with minimal BD command spies; no claim of
    # actual Vivado catalog or address decode validation.
    script = PL / "projects/multi-protocol-native/create_native_site.tcl"
    test = PL / "verification/test_compile_config.tcl"
    subprocess.run(["tclsh",str(test),str(script)],check=True)
