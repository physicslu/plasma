from pathlib import Path
from cocotb_test.simulator import run

PL = Path(__file__).resolve().parents[1]

def test_swd_four_site_mux(tmp_path):
    run(simulator="icarus", verilog_sources=[str(PL / p) for p in (
        "rtl/swd/plasma_swd_transaction_engine.sv",
        "rtl/swd/plasma_swd_site_axi_lite.sv",
        "rtl/site/site_pin_mux.sv",
        "sim/swd_four_site_mux_tb.sv")], toplevel="swd_four_site_mux_tb",
        module="test_swd_four_site_mux", compile_args=["-g2012"],
        timescale="1ns/1ps", python_search=[str(PL / "verification/cocotb")],
        sim_build=str(tmp_path / "sim"))
