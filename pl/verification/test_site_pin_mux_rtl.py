from pathlib import Path
from cocotb_test.simulator import run

PL = Path(__file__).resolve().parents[1]

def test_site_pin_mux(tmp_path):
    run(simulator="icarus", verilog_sources=[str(PL / "rtl/site/site_pin_mux.sv")],
        toplevel="site_pin_mux", module="test_site_pin_mux", compile_args=["-g2012"],
        timescale="1ns/1ps", python_search=[str(PL / "verification/cocotb")],
        sim_build=str(tmp_path / "sim"))
