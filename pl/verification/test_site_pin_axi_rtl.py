from pathlib import Path
from cocotb_test.simulator import run

PL = Path(__file__).resolve().parents[1]

def test_site_pin_axi(tmp_path):
    run(simulator="icarus",
        verilog_sources=[str(PL / "rtl/site" / name) for name in ("site_pin_mux.sv", "site_pin_axi.sv")],
        toplevel="site_pin_axi", module="test_site_pin_axi", compile_args=["-g2012"],
        parameters={"ENABLE_SPI_CLOCK_GUARD": 1},
        timescale="1ns/1ps", python_search=[str(PL / "verification/cocotb")],
        sim_build=str(tmp_path / "sim"))
