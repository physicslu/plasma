"""Pin Router C core (production source) against site_pin_axi RTL; plus C unit."""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from cocotb_test.simulator import run

PL = Path(__file__).resolve().parents[1]
ROOT = PL.parent
NATIVE = ROOT / "software/native/pin_router"
sys.path.insert(0, str(ROOT / "software/python"))
import types as _types
if "plasma_interfaces" not in sys.modules:  # Z2 kit layout: no package __init__ side effects
    _pkg = _types.ModuleType("plasma_interfaces")
    _pkg.__path__ = [str(ROOT / "software/python/plasma_interfaces")]
    sys.modules["plasma_interfaces"] = _pkg

from plasma_interfaces.pin_router import build_library  # noqa: E402


def _cc():
    cc = shutil.which("cc") or shutil.which("gcc")
    if cc is None:
        pytest.skip("C compiler unavailable")
    return cc


def test_pin_router_c_unit(tmp_path):
    exe = tmp_path / "pin_router_test"
    subprocess.run([_cc(), "-std=c11", "-Wall", "-Wextra", "-Werror", "-pedantic",
                    str(NATIVE / "plasma_pin_router.c"),
                    str(NATIVE / "tests/test_plasma_pin_router.c"), "-o", str(exe)],
                   check=True)
    out = subprocess.run([str(exe)], capture_output=True, text=True, check=True).stdout
    assert "Pin Router C host-only PASS" in out


def test_pin_router_c_core_drives_site_pin_axi_rtl(tmp_path):
    lib = build_library(tmp_path / "libplasma_pin_router.so", NATIVE / "plasma_pin_router.c",
                        compiler=_cc())
    run(simulator="icarus",
        verilog_sources=[str(PL / "rtl/site" / name) for name in ("site_pin_mux.sv", "site_pin_axi.sv")],
        toplevel="site_pin_axi", module="test_site_pin_router_c", compile_args=["-g2012"],
        timescale="1ns/1ps",
        python_search=[str(PL / "verification/cocotb"), str(ROOT / "software/python")],
        extra_env={"PLASMA_PIN_ROUTER_SO": str(lib),
                   "PYTHONPATH": str(ROOT / "software/python")},
        sim_build=str(tmp_path / "sim"))
