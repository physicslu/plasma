"""IP-2C: production C SWD lifecycle + Pin Router C library on Universal RTL.

Builds ONE shared library from the unmodified production sources and runs
pl/verification/cocotb/test_swd_pin_router_c.py against the two-Site
Universal RTL chain (pl/sim/swd_pin_router_site_tb.sv). Host-only.
"""
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from cocotb_test.simulator import run

PL = Path(__file__).resolve().parents[1]
ROOT = PL.parent
SWD = ROOT / "software/native/swd"
PIN_ROUTER = ROOT / "software/native/pin_router"
C_SOURCES = (SWD / "plasma_swd_fifo_core.c", PIN_ROUTER / "plasma_pin_router.c",
             SWD / "plasma_swd_site_route.c")
RTL_SOURCES = tuple(PL / x for x in (
    "rtl/swd/plasma_swd_transaction_engine.sv", "rtl/swd/plasma_swd_site_axi_lite.sv",
    "rtl/site/site_native_signals.sv", "rtl/site/site_pin_mux.sv",
    "rtl/site/site_pin_axi.sv", "rtl/site/site_pin_axi_bd.sv",
    "rtl/site/site_pad_guard.sv"))
FIXTURES = tuple(PL / x for x in (
    "sim/IOBUF.sv", "verification/sva/plasma_swd_site_checks.sv",
    "sim/swd_pin_router_site_tb.sv"))


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_library(build: Path) -> Path:
    cc = shutil.which("gcc") or shutil.which("cc")
    if cc is None:
        pytest.skip("C compiler unavailable")
    build.mkdir(parents=True, exist_ok=True)
    library = build / "libplasma_swd_site_route.so"
    subprocess.run([cc, "-std=c11", "-Wall", "-Wextra", "-Werror", "-pedantic",
                    "-O1", "-fPIC", "-shared", f"-I{SWD}", f"-I{PIN_ROUTER}",
                    *map(str, C_SOURCES), str(PL / "verification/cocotb/swd_c_core_abi.c"),
                    "-o", str(library)], check=True)
    return library


def test_production_swd_route_lifecycle_drives_universal_site_rtl():
    build = PL / "build/ip2c-swd-pin-router"
    library = build_library(build)
    identity = {"c": {str(p.relative_to(ROOT)): _sha(p) for p in C_SOURCES},
                "rtl": {str(p.relative_to(ROOT)): _sha(p) for p in RTL_SOURCES},
                "test_fixtures": {str(p.relative_to(ROOT)): _sha(p) for p in FIXTURES},
                "library_sha256": _sha(library),
                "evidence": "HOST_ONLY_C_RTL_SIMULATION_NOT_HIL"}
    (build / "source-identity.json").write_text(json.dumps(identity, indent=1, sort_keys=True))
    print("PLASMA_IP2C_C_RTL_SOURCE_IDENTITY=" + json.dumps(identity, sort_keys=True))
    run(simulator="icarus",
        verilog_sources=[str(p) for p in (*RTL_SOURCES, *FIXTURES)],
        toplevel="swd_pin_router_site_tb", module="test_swd_pin_router_c",
        compile_args=["-g2012"], timescale="1ns/1ps",
        python_search=[str(PL / "verification/cocotb"), str(ROOT / "software/python")],
        extra_env={"PLASMA_SWD_C_CORE_SO": str(library),
                   "PYTHONPATH": str(ROOT / "software/python")},
        sim_build=str(build / "sim"))
