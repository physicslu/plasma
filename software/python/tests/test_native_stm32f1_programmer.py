"""Host-only: the native STM32F1 Programmer (no OpenOCD), #2031.

The real C program and the real C FIFO core run against a simulated SWD IP,
debug port and STM32F103 Flash (software/native/stm32f1/tests). The same Images
go through the OpenOCD path with its Flash model, and both must leave the same
Flash. A PASS here is not Z2, FPGA or DUT evidence.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from plasma_opf import bundle_v3

from .test_c3_programming_operations import ops_body
from .test_c3_rest_flash_cycle import FlashSim, Stack, run, short_tmp
from .test_intel_hex_programming import (BAD, CROSSING, EPV, INSIDE, PROGRAM_ONLY, body, d, direct,
                                         find, hexfile, plan_of, safety, sha)
from .test_ofe1b_resource_reuse_job_image import FW_A, submit

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "ps/runtime"), str(ROOT / "scripts"), str(ROOT / "ps/providers")]
import ppu_site_adapter_native as native  # noqa: E402
import ppu_site_engine as site_engine  # noqa: E402
import ppu_site_worker as worker  # noqa: E402

CC = shutil.which("cc")
pytestmark = [
    pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux AF_UNIX + SO_PEERCRED"),
    pytest.mark.skipif(CC is None, reason="C compiler required")]
BASE, SIZE, PAGE = 0x08000000, 0x10000, 1024
OLD = b"\x11" * SIZE
ROUTE = Path(__file__).with_name("native_stm32f1_test_route.json")
C_ROOT = ROOT / "software/native"


def build(out: Path, source: Path = C_ROOT / "stm32f1/plasma_stm32f1.c") -> Path:
    subprocess.run([CC, "-std=c11", "-Wall", "-Wextra", "-Werror", "-O1", "-g",
                    "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                    "-I", str(C_ROOT / "swd"), "-I", str(C_ROOT / "pin_router"), str(source),
                    str(C_ROOT / "stm32f1/tests/plasma_stm32f1_sim.c"),
                    str(C_ROOT / "swd/plasma_swd_fifo_core.c"), "-o", str(out)], check=True)
    return out


@pytest.fixture(scope="session")
def program_file(tmp_path_factory):
    return build(tmp_path_factory.mktemp("native") / "plasma-stm32f1")


class Chip:
    """One simulated Site: Flash content, faults and what the chip saw."""

    def __init__(self, folder: Path, monkeypatch, old: bytes = OLD) -> None:
        self.flash, self.log = folder / "flash.bin", folder / "trace.txt"
        self.flash.write_bytes(old)
        self.env = monkeypatch
        monkeypatch.setenv("PLASMA_SIM_FLASH", str(self.flash))
        monkeypatch.setenv("PLASMA_SIM_TRACE", str(self.log))
        self.fault("")

    def fault(self, names: str) -> None:
        self.env.setenv("PLASMA_SIM_FAULT", names)

    @property
    def memory(self) -> bytes:
        return self.flash.read_bytes()

    def did(self, *words: str) -> list[list[str]]:
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        assert not any("FORBIDDEN" in line for line in lines), lines[-3:]
        return [line.split() for line in lines if line.split()[0] in words]


@pytest.fixture
def chip(tmp_path, monkeypatch):
    return Chip(tmp_path, monkeypatch)


def make_adapter(tmp_path: Path, program: Path, khz: int = 2000):
    admitted = FlashSim(BASE, SIZE)  # only its fake Root admission is used
    argvs: list[list[str]] = []

    def popen(argv, **options):
        argvs.append(list(argv))
        return subprocess.Popen(argv, **options)

    (tmp_path / "native-rec").mkdir(exist_ok=True)
    adapter = native.NativeStm32f1Adapter(
        engine=site_engine.NativeEngine(program, tmp_path / "admission.py", "plasma_swd", 5, khz,
                                        site_engine._sha256(program)),
        python=Path(sys.executable), journal=tmp_path / "native-journal",
        record_dir=tmp_path / "native-rec", run=admitted.run, popen=popen,
        openocd_running=lambda: False, poll_s=0.002, evidence_dir=tmp_path / "native-evidence")
    return adapter, argvs, admitted


def bind(image: bytes, hex_image=None, *, size=SIZE, target=native.NATIVE_TARGET, **profile):
    import hashlib
    parsed = worker.parse_flash_profile({
        "icpn": "STM32F103C8T6", "target_config": target, "flash_base": BASE,
        "flash_size": size, "erase_granularity": PAGE, **profile})
    return worker.FlashImage(parsed, image, hashlib.sha256(image).hexdigest(), BASE, hex_image)


def bind_hex(image, *, window=SIZE, approval=None, **profile):
    return bind(image, {"window": window, "resource_set_sha256": "2" * 64,
                        "truncation_approval": approval}, **profile)


def go(adapter, bound, operations=EPV, **options):
    return adapter.run(2, "programming", operations=tuple(operations), image=bound,
                       deadline=time.monotonic() + 60, cancel=threading.Event(), **options)


# ------------------------------------------------- same Flash as the OpenOCD path

IMAGES = {
    "BIN small": FW_A, "BIN one byte": b"\x5a", "BIN odd": d(1023), "BIN page and one": d(1025),
    "BIN whole Flash": d(SIZE), "BIN with FF": b"\xff" * 700 + d(701) + b"\xff" * 5,
    **{"HEX " + name: [(BASE + a, data) for a, data in sections]
       for name, (sections, real) in PROGRAM_ONLY.items() if real == SIZE},
}


@pytest.mark.parametrize("operations", [["program"], ["erase", "program"], EPV], ids="-".join)
@pytest.mark.parametrize("name", IMAGES)
def test_the_same_image_leaves_the_same_flash_as_openocd(tmp_path, chip, program_file, name,
                                                         operations):
    old = bytearray(random.Random(7).randbytes(SIZE))
    if operations == ["program"]:
        old = bytearray(b"\xff" * SIZE)  # nothing is erased by this Job
    chip.flash.write_bytes(old)
    source = IMAGES[name]
    image = source if isinstance(source, bytes) else hexfile(*source)
    adapter, argvs, admitted = make_adapter(tmp_path, program_file)
    bound = bind(image) if isinstance(source, bytes) else bind_hex(image)
    result = go(adapter, bound, operations)
    assert result["result"] == "PASS", result
    assert worker.programming_receipt_error(tuple(operations), result, image=bound,
                                            flash_range=None) is None
    other, other_bound, sim = direct(tmp_path, image)
    if isinstance(source, bytes):
        other_bound = bind(image, target="target/stm32f1x.cfg")
    sim.memory[:] = old
    reference = go(other, other_bound, operations)
    assert reference["result"] == "PASS", reference
    assert chip.memory == bytes(sim.memory)
    assert result["steps"] == reference["steps"]
    assert result.get("image_plan") == reference.get("image_plan")
    assert len(argvs) == 1 and not hasattr(admitted, "parses")  # nobody asked OpenOCD


@pytest.mark.parametrize("operations", [["erase"], ["verify"], ["program", "verify"]], ids="-".join)
def test_other_operation_lists(tmp_path, chip, program_file, operations):
    sections = [(BASE + 0x101, b"abc"), (BASE + 0x2000, d(9))]
    old = bytearray(b"\xff" * SIZE if "program" in operations else OLD)
    if operations == ["verify"]:
        for at, data in sections:
            old[at - BASE:at - BASE + len(data)] = data
    chip.flash.write_bytes(old)
    adapter, _, _ = make_adapter(tmp_path, program_file)
    if operations == ["erase"]:
        profile = bind(b"x").profile
        result = adapter.run(2, "programming", operations=("erase",), cancel=threading.Event(),
                             flash_range=worker.FlashRange(profile, "erase", BASE + PAGE, 2 * PAGE),
                             deadline=time.monotonic() + 60)
        assert chip.memory == OLD[:PAGE] + b"\xff" * (2 * PAGE) + OLD[3 * PAGE:]
    else:
        result = go(adapter, bind_hex(hexfile(*sections)), operations)
        for at, data in sections:
            old[at - BASE:at - BASE + len(data)] = data
        assert chip.memory == bytes(old)
    assert result["result"] == "PASS", result
    if operations == ["verify"]:
        assert chip.did("erase", "program") == []


def test_read_returns_the_bytes_and_changes_nothing(tmp_path, chip, program_file):
    old = random.Random(3).randbytes(SIZE)
    chip.flash.write_bytes(old)
    adapter, _, _ = make_adapter(tmp_path, program_file)
    result = adapter.run(2, "read", cancel=threading.Event(), deadline=time.monotonic() + 60,
                         flash_range=worker.FlashRange(bind(b"x").profile, "read", BASE + 1021, 2051))
    import base64
    assert result["result"] == "PASS", result
    assert base64.b64decode(result["data_base64"]) == old[1021:1021 + 2051]
    assert chip.memory == old and chip.did("erase", "program") == []


# -------------------------------------------------- odd edges and their neighbours

@pytest.mark.parametrize("start,size", [(0x101, 8), (0x100, 7), (0x101, 1), (0xFFFF, 1)])
def test_padding_never_changes_a_programmed_neighbour(tmp_path, chip, program_file, start, size):
    """Program Only: the other byte of the half-word already holds data."""
    data = d(size)
    edge = start - 1 if start % 2 else start + size
    old = bytearray(b"\xff" * SIZE)
    old[edge] = 0x5A
    chip.flash.write_bytes(old)
    adapter, _, _ = make_adapter(tmp_path, program_file)
    result = go(adapter, bind_hex(hexfile((BASE + start, data))), ["program"])
    assert result["result"] == "FAIL" and result["code"] == "FLASH_PROGRAM_ERROR", result
    assert chip.memory[edge] == 0x5A
    # Into erased Flash the same bytes pass, and the edge stays erased.
    old[edge] = 0xFF
    chip.flash.write_bytes(old)
    assert go(adapter, bind_hex(hexfile((BASE + start, data))), ["program"])["result"] == "PASS"
    old[start:start + size] = data
    assert chip.memory == bytes(old)


# ---------------------------------------------------- refused before the first change

@pytest.mark.parametrize("fault,code", [
    ("id=0x20036414", "FLASH_DEVICE_ID_MISMATCH"), ("kib=128", "FLASH_CAPACITY_MISMATCH"),
    ("kib=32", "FLASH_CAPACITY_MISMATCH"), ("kib=0xffff", "FLASH_CAPACITY_MISMATCH"),
    ("rdp", "FLASH_READ_PROTECTED"), ("wrp=1", "FLASH_WRITE_PROTECTED"),
    ("dead", "TARGET_NOT_CONNECTED"), ("wait-forever", "TARGET_HALT_FAILED"),
    ("no-halt", "TARGET_RESET_HALT_FAILED"), ("locked", "FLASH_UNLOCK_FAILED")])
def test_a_wrong_or_protected_chip_is_refused_before_erase(tmp_path, chip, program_file, fault,
                                                           code):
    chip.fault(fault)
    adapter, _, _ = make_adapter(tmp_path, program_file)
    result = go(adapter, bind(FW_A))
    assert (result["result"], result["code"], result["failed_step"]) == ("FAIL", code, "erase")
    assert chip.memory == OLD and chip.did("erase", "program") == []
    assert result["safe_off"] is True, result


def test_write_protection_elsewhere_does_not_matter(tmp_path, chip, program_file):
    chip.fault("wrp=0x2")  # pages 4..7; the Image needs page 0 only
    adapter, _, _ = make_adapter(tmp_path, program_file)
    assert go(adapter, bind(FW_A))["result"] == "PASS"


def test_a_route_for_a_larger_chip_is_refused_before_erase(tmp_path, chip, program_file):
    """The F1 case of #2015: here the size register refuses it up front."""
    adapter, _, _ = make_adapter(tmp_path, program_file)
    image = hexfile((BASE, d(16)), (BASE + SIZE, d(16)))
    result = go(adapter, bind_hex(image, window=2 * SIZE, size=2 * SIZE), ["program"])
    assert (result["result"], result["code"]) == ("FAIL", "FLASH_CAPACITY_MISMATCH"), result
    assert chip.memory == OLD and chip.did("erase", "program") == []


@pytest.mark.parametrize("change", [
    {"target": "target/stm32f1x.cfg"}, {"flash_base": 0x08001000}, {"erase_granularity": 2048},
    {"size": 256 * 1024}])
def test_another_flash_profile_is_refused_before_the_site(tmp_path, chip, program_file, change):
    adapter, argvs, _ = make_adapter(tmp_path, program_file)
    profile = bind(FW_A, **{**change, "flash_base": BASE}).profile
    if "flash_base" in change:
        import dataclasses
        profile = dataclasses.replace(profile, flash_base=change["flash_base"])
    bound = worker.FlashImage(profile, FW_A, bind(FW_A).sha256, profile.flash_base)
    with pytest.raises(worker.TransportDenied, match="FLASH_PROFILE_TARGET_MISMATCH"):
        go(adapter, bound)
    assert argvs == []


# --------------------------------------------------------- failures while it works

@pytest.mark.parametrize("fault,code,step", [
    ("pgerr=700", "FLASH_PROGRAM_ERROR", "program"), ("wrp-late", "FLASH_PROGRAM_ERROR", "program"),
    ("erase-weak=0", "FLASH_PROGRAM_ERROR", "program"),
    ("erase-hangs", "FLASH_BUSY_TIMEOUT", "erase"),
    ("lost=1700", "SWD_TRANSFER_FAILED", "program"),
    ("bus-error=1700", "SWD_TRANSFER_FAILED", "program"),
    ("drop-write=100", "VERIFY_MISMATCH", "verify"), ("bad-read=77", "VERIFY_MISMATCH", "verify")])
def test_a_failure_is_never_a_pass_and_ends_safe(tmp_path, chip, program_file, fault, code, step):
    chip.fault(fault)
    adapter, _, _ = make_adapter(tmp_path, program_file)
    result = go(adapter, bind(d(2048)), finalization="RESET_RUN")
    assert (result["result"], result["code"], result["failed_step"]) == ("FAIL", code, step), result
    assert result["safe_off"] is True
    assert result["finalization"]["execution"] == "NOT_EXECUTED"
    locked = int(chip.did("safe-off")[-1][2], 16) & 0x80
    assert locked or fault.startswith("lost"), "the Flash stays unlocked"


def half_words(chip) -> list[int]:
    """The half-words that reached the Flash, in this order."""
    return [int(line[1], 16) - BASE for line in chip.did("program")]


@pytest.mark.parametrize("khz", [500, 2000, 5000, 12500])
@pytest.mark.parametrize("size", [1, 2, 8, 32, 1500])
@pytest.mark.parametrize("slow", [1, 70, 5000])
def test_the_next_half_word_waits_for_the_flash_to_be_ready(tmp_path, chip, program_file, khz,
                                                            size, slow):
    """PM0075 2.3.3. "early": sent before the answer BSY = 0, no error, was taken."""
    chip.fault(f"slow-chip={slow}")
    adapter, _, _ = make_adapter(tmp_path, program_file, khz)
    result = go(adapter, bind(d(size)))
    assert (result["result"], result["safe_off"]) == ("PASS", True), result
    pages = (size + PAGE - 1) // PAGE * PAGE
    assert chip.memory == d(size) + b"\xff" * (pages - size) + OLD[pages:]
    assert half_words(chip) == list(range(0, size, 2))
    assert not chip.did("early", "wait", "dropped", "lost")


@pytest.mark.parametrize("last", [0, 1, 511, 512, 749])  # of 750 half-words
@pytest.mark.parametrize("fault,code", [("pgerr", "FLASH_PROGRAM_ERROR"),
                                        ("program-hangs", "FLASH_BUSY_TIMEOUT")])
def test_nothing_is_written_after_an_error_or_a_timeout(tmp_path, chip, program_file, fault, code,
                                                        last):
    chip.fault(f"{fault}={last}")
    adapter, _, _ = make_adapter(tmp_path, program_file)
    result = go(adapter, bind(d(1500)), finalization="RESET_RUN")
    assert (result["result"], result["code"], result["failed_step"]) == (
        "FAIL", code, "program"), result
    assert result["safe_off"] is True
    assert result["finalization"]["execution"] == "NOT_EXECUTED"
    written = last + (fault == "program-hangs")  # the one with the PGERR is not programmed
    assert half_words(chip) == list(range(0, 2 * written, 2))
    assert not chip.did("early")


# What the program did before: it relied on the chip to hold the bus.
READY = '''        if ((busy_check || (a + 2) % BLOCK == 0 || a + 2 == last) &&
            flash_ready(program_ms, "FLASH_PROGRAM_ERROR"))
            return -1;
'''
LOOP_END = '''            sleep_us((long)(left * 1e3) + 1);
    }
'''


@pytest.mark.parametrize("nth,size", [(1, 4), (1, 1500), (2, 1500), (300, 1500)])  # (1, 4): the last one
def test_the_model_catches_a_program_that_does_not_wait(tmp_path, chip, program_file, nth,
                                                             size):
    """The chip loses one half-word that arrives while it is busy, and reports no error."""
    source = (C_ROOT / "stm32f1/plasma_stm32f1.c").read_text()
    assert source.count(READY) == source.count(LOOP_END) == 1
    (tmp_path / "old.c").write_text(source.replace(READY, "").replace(
        LOOP_END, LOOP_END + '    if (flash_ready(program_ms, "FLASH_PROGRAM_ERROR"))\n        return -1;\n'))
    old = build(tmp_path / "old", tmp_path / "old.c")
    chip.fault(f"lose-busy={nth}")
    adapter, _, _ = make_adapter(tmp_path, old, 5000)
    result = go(adapter, bind(d(size)))
    assert (result["result"], result["code"]) == ("FAIL", "VERIFY_MISMATCH"), result
    assert len(chip.did("early")) == size // 2 - 1 and len(chip.did("lost")) == 1
    at = int(chip.did("lost")[0][1], 16) - BASE
    assert chip.memory[:size] == d(size)[:at] + b"\xff\xff" + d(size)[at + 2:]
    chip.log.unlink()
    adapter, _, _ = make_adapter(tmp_path, program_file, 5000)
    assert go(adapter, bind(d(size)))["result"] == "PASS"
    assert chip.memory[:size] == d(size) and not chip.did("early", "lost")


# ------------------------------------------------ pacing and BSY check (#2052)

def paced(us, busy_check=False):
    return {"programming_settings": {"pacing_us": us, "busy_check": busy_check}}


def gaps(chip) -> list[int]:
    return [int(line[2], 16) for line in chip.did("gap")]


@pytest.mark.parametrize("khz", [2000, 5000, 12500])  # 12.5 MHz: 80 us only on the PS
@pytest.mark.parametrize("us", [70, 80, 700])
@pytest.mark.parametrize("size", [1, 2, 126, 1500, 2049])
def test_without_the_busy_check_the_fpga_keeps_the_least_time(tmp_path, chip, program_file, khz,
                                                              us, size):
    adapter, _, _ = make_adapter(tmp_path, program_file, khz)
    result = go(adapter, bind(d(size), **paced(us)))
    assert (result["result"], result["safe_off"]) == ("PASS", True), result
    assert result["flash_write"] == {"pacing_us": us, "busy_check": False,
                                     "wait_extra_transfers": 0}
    assert chip.memory[:size] == d(size) and half_words(chip) == list(range(0, size, 2))
    assert not chip.did("wait", "dropped", "lost")
    if size > 2:
        assert min(gaps(chip)) >= us
        # Not a wait on top of the transfers: they count.
        by_fpga = us * khz / 1000 <= 656
        assert sorted(gaps(chip))[len(gaps(chip)) // 2] <= max(us, 3 * 54e3 / khz) + (
            1 if by_fpga else 200)


def test_the_gap_test_sees_a_program_that_forgets_the_idle_clocks(tmp_path, chip):
    source = (C_ROOT / "stm32f1/plasma_stm32f1.c").read_text()
    assert source.count("data), idle_after_write);") == 1
    (tmp_path / "fast.c").write_text(source.replace("data), idle_after_write);", "data), 8);"))
    adapter, _, _ = make_adapter(tmp_path, build(tmp_path / "fast", tmp_path / "fast.c"), 5000)
    go(adapter, bind(d(1500), **paced(80)))
    assert min(gaps(chip)) < 80


@pytest.mark.parametrize("lost", [0, 1, 300])
def test_a_chip_slower_than_the_pacing(tmp_path, chip, program_file, lost):
    """The shared recovery works as before and is counted; lost data is no PASS."""
    chip.fault("slow-chip=90" + (f",lose-busy={lost}" if lost else ""))
    adapter, _, _ = make_adapter(tmp_path, program_file, 5000)
    result = go(adapter, bind(d(1500), **paced(80)))
    assert result["safe_off"] is True and result["flash_write"]["wait_extra_transfers"] > 0
    assert chip.did("wait")
    if lost:
        assert (result["result"], result["code"]) == ("FAIL", "VERIFY_MISMATCH"), result
    else:
        assert result["result"] == "PASS", result
        assert half_words(chip) == list(range(0, 1500, 2)) and chip.memory[:1500] == d(1500)


@pytest.mark.parametrize("last", [0, 5, 511, 512, 749])
@pytest.mark.parametrize("fault,code", [("pgerr", "FLASH_PROGRAM_ERROR"),
                                        ("program-hangs", None)])
def test_without_the_busy_check_an_error_is_still_a_failure(tmp_path, chip, program_file, fault,
                                                            code, last):
    chip.fault(f"{fault}={last}")
    adapter, _, _ = make_adapter(tmp_path, program_file)
    result = go(adapter, bind(d(1500), **paced(80)), finalization="RESET_RUN")
    assert (result["result"], result["failed_step"]) == ("FAIL", "program"), result
    assert code in (None, result["code"]) and result["safe_off"] is True
    assert result["finalization"]["execution"] == "NOT_EXECUTED"
    block = (last // 512 + 1) * 512  # FLASH_SR is read at the end of each block
    assert len(half_words(chip)) <= min(block, 750)


@pytest.mark.parametrize("us", [0, 80, 1000])
def test_with_the_busy_check_the_pacing_is_a_least_time_too(tmp_path, chip, program_file, us):
    adapter, argvs, _ = make_adapter(tmp_path, program_file, 5000)
    result = go(adapter, bind(d(300), **paced(us, True)))
    assert result["result"] == "PASS" and result["flash_write"]["busy_check"] is True, result
    assert min(gaps(chip)) >= us and not chip.did("early", "wait")
    plain_log = chip.did("gap")
    chip.log.unlink()
    assert go(adapter, bind(d(300)))["result"] == "PASS"
    assert not any("pacing" in arg for arg in argvs[1])  # an older Bundle: the same command line
    assert us or chip.did("gap") == plain_log


def test_no_pacing_turns_the_busy_check_on(tmp_path, chip, program_file):
    adapter, _, _ = make_adapter(tmp_path, program_file, 5000)
    result = go(adapter, bind(d(1500), **paced(0, False)))
    assert result["result"] == "PASS", result
    assert result["flash_write"] == {"pacing_us": 0, "busy_check": True, "wait_extra_transfers": 0}
    assert not chip.did("early", "wait")
    # The program itself does the same when somebody calls it without the adapter.
    chip.log.unlink()
    (tmp_path / "image").write_bytes(d(4))
    done = subprocess.run([program_file, "site=2", "khz=5000", "size=65536", "busy_check=0",
                           f"data={tmp_path / 'image'}", "erase=0x08000000,1024",
                           "write=0x08000000,4"], capture_output=True, text=True)
    assert "PLASMA_PROGRAMMING pacing_us=0 busy_check=1 wait_extra=0" in done.stdout, done.stdout
    assert not chip.did("early")


@pytest.mark.parametrize("us", [1, 10, 50, 69])
def test_a_pacing_below_the_program_time_is_allowed_and_never_a_false_pass(tmp_path, chip,
                                                                           program_file, us):
    adapter, _, _ = make_adapter(tmp_path, program_file, 5000)
    chip.fault("slow-chip=70")
    assert go(adapter, bind(d(1500), **paced(us)))["result"] == "PASS"
    assert chip.memory[:1500] == d(1500) and min(gaps(chip)) >= us
    chip.fault("slow-chip=70,lose-busy=3")
    result = go(adapter, bind(d(1500), **paced(us)))
    # The chip needs 70 us and lost one half-word: Verify finds it.
    assert chip.did("lost")
    assert (result["result"], result["code"]) == ("FAIL", "VERIFY_MISMATCH"), result


@pytest.mark.parametrize("check", [True, False])
def test_a_pacing_that_does_not_fit_into_the_job_is_refused_before_the_site(
        tmp_path, chip, program_file, check):
    adapter, argvs, _ = make_adapter(tmp_path, program_file)
    with pytest.raises(worker.TransportDenied, match="PACING_EXCEEDS_JOB_TIME"):
        go(adapter, bind(d(1500), **paced(1_000_000, check)))  # 750 s, the Job has 60 s
    assert argvs == [] and chip.did("attach") == []
    assert go(adapter, bind(d(4), **paced(1_000_000, check)))["result"] == "PASS"
    assert min(gaps(chip)) >= 1_000_000


@pytest.mark.parametrize("settings", [
    {"pacing_us": 1_000_001, "busy_check": True}, {"pacing_us": -1}, {"pacing_us": True},
    {"pacing_us": 80.0, "busy_check": True}, {"pacing_us": 80, "busy_check": 0}, {}, None,
    {"pacing_us": 80, "other": 1}])
def test_the_worker_refuses_malformed_settings(settings):
    with pytest.raises(worker.SiteWorkerDenied) as refused:
        bind(b"x", programming_settings=settings)
    assert refused.value.code == "PROFILE_PROGRAMMING_SETTINGS_INVALID"


@pytest.mark.parametrize("extra", [["pacing_us=1000001"], ["busy_check=2"], ["pacing_us=-1"],
                                   ["pacing_us=1.5"]])
def test_the_program_refuses_malformed_settings(tmp_path, chip, program_file, extra):
    done = subprocess.run([program_file, "site=2", "khz=2000", "size=65536", *extra],
                          capture_output=True, text=True)
    assert done.returncode == 2 and "PLASMA_ERROR=ARGUMENT_INVALID" in done.stdout, done.stdout
    assert chip.did("attach") == []


@pytest.mark.parametrize("report", ["", "pacing_us=80 busy_check=1 wait_extra=%u"])
def test_a_program_that_did_not_do_as_told_is_a_failure(tmp_path, chip, report):
    source = (C_ROOT / "stm32f1/plasma_stm32f1.c").read_text()
    line = "PLASMA_PROGRAMMING pacing_us=%u busy_check=%d wait_extra=%u"
    assert source.count(line) == 1
    (tmp_path / "other.c").write_text(source.replace(line, "PLASMA_OTHER %u %d %u" if not report else
                                                     line.replace("busy_check=%d", "busy_check=1%.0d")))
    adapter, _, _ = make_adapter(tmp_path, build(tmp_path / "other", tmp_path / "other.c"), 5000)
    result = go(adapter, bind(d(64), **paced(80)))
    assert (result["result"], result["code"], result["safe_off"]) == (
        "FAIL", "PROGRAMMING_SETTINGS_NOT_OBSERVED", True), result


# ------------------------------------- unit timeouts and polling (#2052, V1.9 08/09/11)

WAITS = {"program_unit_timeout_ms": 100, "erase_unit_timeout_ms": 200, "busy_poll_us": 0}
WAIT_SETTINGS = ("program_unit_timeout_ms", "erase_unit_timeout_ms", "busy_polling_interval_us")


def waits(**values):
    return {"programming_settings": values}


def test_the_defaults_change_nothing_on_the_wire(tmp_path, chip, program_file):
    """An older Bundle, the defaults written out, and main: the same accesses."""
    adapter, argvs, _ = make_adapter(tmp_path, program_file)
    traces = []
    for profile in ({}, waits(**WAITS)):
        chip.flash.write_bytes(OLD)
        chip.log.unlink(missing_ok=True)
        result = go(adapter, bind(d(1500), **profile))
        assert result["result"] == "PASS" and result["flash_waits"] == WAITS, result
        traces.append(chip.log.read_text())
    assert traces[0] == traces[1]
    assert not any(arg.startswith(("program_ms", "erase_ms", "poll_us")) for arg in argvs[0])


@pytest.mark.parametrize("setting,value,fault,step", [
    ("program_unit_timeout_ms", 1, "program-hangs=3", "program"),
    ("program_unit_timeout_ms", 1000, "program-hangs=3", "program"),
    ("erase_unit_timeout_ms", 1, "", "erase"),       # the model needs 20 ms for a page
    ("erase_unit_timeout_ms", 2000, "erase-hangs", "erase")])
@pytest.mark.parametrize("poll", [0, 500])
def test_a_busy_chip_ends_at_the_chosen_time_and_safe(tmp_path, chip, program_file, setting, value,
                                                      fault, step, poll):
    chip.fault(fault)
    adapter, _, _ = make_adapter(tmp_path, program_file)
    result = go(adapter, bind(d(64), **waits(**{setting: value, "busy_poll_us": poll})))
    assert (result["result"], result["code"], result["failed_step"], result["safe_off"]) == (
        "FAIL", "FLASH_BUSY_TIMEOUT", step, True), result
    assert result["flash_waits"] == {**WAITS, setting: value, "busy_poll_us": poll}
    # The last wait: the limit, one polling interval and a few transfers.
    reached = int(chip.did("busy")[-1][2], 16)
    assert value * 1000 - 400 <= reached <= value * 1000 + poll + 400


@pytest.mark.parametrize("ms,verdict", [(19, "FAIL"), (21, "PASS")])
def test_the_erase_timeout_decides_around_the_time_of_the_chip(tmp_path, chip, program_file, ms,
                                                               verdict):
    adapter, _, _ = make_adapter(tmp_path, program_file)
    assert go(adapter, bind(d(64), **waits(erase_unit_timeout_ms=ms)))["result"] == verdict


def test_polling_reads_the_status_less_often_and_loses_nothing(tmp_path, chip, program_file):
    adapter, _, _ = make_adapter(tmp_path, program_file)
    reads = []
    for poll in (0, 1000):
        chip.flash.write_bytes(OLD)
        chip.log.unlink(missing_ok=True)
        result = go(adapter, bind(d(1500), **waits(busy_poll_us=poll)))
        assert result["result"] == "PASS" and chip.memory[:1500] == d(1500), result
        assert not chip.did("early", "lost")
        reads.append(sum(int(line[1], 16) for line in chip.did("busy")))
    assert reads[1] < reads[0] / 2


@pytest.mark.parametrize("name,least,most", [
    ("program_unit_timeout_ms", 1, 1000), ("erase_unit_timeout_ms", 1, 2000),
    ("busy_polling_interval_us", 0, 1000)])
def test_each_wait_has_the_same_limits_everywhere(tmp_path, chip, program_file, name, least, most):
    from plasma_opf import profile_v2
    key = next(k for k, setting in bundle_v3.FLASH_WAITS.items() if setting == name)
    option = {"program_unit_timeout_ms": "program_ms", "erase_unit_timeout_ms": "erase_ms",
              "busy_poll_us": "poll_us"}[key]
    for value in (least, most):
        route = with_settings(native_route(), **{name: value})
        chosen = bundle_v3.resource_set_descriptor(route)["constraints"]["programming_settings"]
        assert chosen == {key: value}
        assert bind(b"x", programming_settings=chosen).profile.programming_settings == {
            "pacing_us": 0, "busy_check": True, **WAITS, key: value}
    for value in (least - 1, most + 1, float(most), str(most), True, None):
        with pytest.raises(profile_v2.ProfileV2Error, match="PROVIDER_SETTING_INVALID"):
            with_settings(native_route(), **{name: value})
        with pytest.raises(bundle_v3.BundleBuildError, match="PROGRAMMING_SETTINGS_INVALID"):
            bundle_v3.check_programming_settings({key: value}, "plasma-native-stm32f1")
        with pytest.raises(worker.SiteWorkerDenied, match="PROFILE_PROGRAMMING_SETTINGS_INVALID"):
            bind(b"x", programming_settings={key: value})
    for value in (least - 1, most + 1, f"{most}.0", ""):
        done = subprocess.run([program_file, "site=2", "khz=2000", "size=65536", f"{option}={value}"],
                              capture_output=True, text=True)
        assert done.returncode == 2 and "PLASMA_ERROR=ARGUMENT_INVALID" in done.stdout, done.stdout
    assert chip.did("attach") == []


@pytest.mark.parametrize("timeout", ["program_unit_timeout_ms", "erase_unit_timeout_ms"])
def test_a_polling_interval_as_long_as_a_timeout_is_refused(tmp_path, chip, program_file, timeout):
    from plasma_opf import profile_v2
    with pytest.raises(profile_v2.ProfileV2Error, match="BUSY_POLLING_NOT_SHORTER_THAN_TIMEOUT"):
        with_settings(native_route(), **{timeout: 1, "busy_polling_interval_us": 1000})
    with_settings(native_route(), **{timeout: 1, "busy_polling_interval_us": 999})
    with pytest.raises(worker.SiteWorkerDenied, match="PROFILE_PROGRAMMING_SETTINGS_INVALID"):
        bind(b"x", programming_settings={timeout: 1, "busy_poll_us": 1000})
    option = "program_ms" if timeout.startswith("program") else "erase_ms"
    done = subprocess.run([program_file, "site=2", "khz=2000", "size=65536", f"{option}=1",
                           "poll_us=1000"], capture_output=True, text=True)
    assert done.returncode == 2 and chip.did("attach") == []


@pytest.mark.parametrize("settings,risks", [
    ({"erase_unit_timeout_ms": 39}, ["ERASE_TIMEOUT_BELOW_MANUFACTURER_TIME"]),
    ({"erase_unit_timeout_ms": 40}, []), ({"program_unit_timeout_ms": 1}, [])])
def test_a_timeout_below_the_manufacturer_time_is_a_warning(settings, risks):
    """DS5319 Rev 20, Table 28: at most 40 ms for a page, 70 us for a half-word."""
    from plasma_opf import profile_v2
    route = with_settings(native_route(), **settings)
    document = json.loads(profile_v2.builtin_profile(route).canonical_json)
    assert profile_v2.effective_programming(document)["risks"] == risks


def test_a_program_that_used_other_waits_is_a_failure(tmp_path, chip):
    source = (C_ROOT / "stm32f1/plasma_stm32f1.c").read_text()
    line = "erase_ms = (uint32_t)page;"
    assert source.count(line) == 1
    (tmp_path / "other.c").write_text(source.replace(line, "(void)page;"))
    adapter, _, _ = make_adapter(tmp_path, build(tmp_path / "other", tmp_path / "other.c"))
    bound = bind(d(64), **waits(erase_unit_timeout_ms=300))
    for result in (go(adapter, bound), adapter.run(
            2, "programming", operations=("erase",), cancel=threading.Event(),
            flash_range=worker.FlashRange(bound.profile, "erase", BASE, PAGE),
            deadline=time.monotonic() + 60)):
        assert (result["result"], result["code"], result["safe_off"]) == (
            "FAIL", "PROGRAMMING_SETTINGS_NOT_OBSERVED", True), result


def test_openocd_never_ignores_the_settings(tmp_path):
    other, bound, sim = direct(tmp_path, FW_A)
    import dataclasses
    profile = dataclasses.replace(bound.profile, **paced(80, True))
    with pytest.raises(worker.TransportDenied, match="PROGRAMMING_SETTINGS_UNSUPPORTED"):
        go(other, dataclasses.replace(bound, profile=profile))


def with_settings(route, clock=5_000_000, **settings):
    from plasma_opf import profile_v2
    doc = json.loads(profile_v2.builtin_profile(route).canonical_json)
    doc["provider"]["settings"] = {**({} if clock is None else {"swd_clock_hz": clock}), **settings}
    return profile_v2.apply_profile(route, profile_v2.parse_profile_v2(doc))


@pytest.mark.parametrize("settings,effective,risks", [
    ({"programming_pacing_us": 0, "busy_check_enable": False}, (0, True), []),
    ({"busy_check_enable": False}, (0, True), []),
    ({"programming_pacing_us": 80}, (80, True), []),
    ({"programming_pacing_us": 80, "busy_check_enable": False}, (80, False),
     ["BUSY_CHECK_OFF"]),
    ({"programming_pacing_us": 69, "busy_check_enable": False}, (69, False),
     ["BUSY_CHECK_OFF", "PACING_BELOW_MANUFACTURER_PROGRAM_TIME"]),
    ({"programming_pacing_us": 1_000_000, "busy_check_enable": True}, (1_000_000, True), [])])
def test_bundle_and_worker_agree_on_the_effective_settings(settings, effective, risks):
    from plasma_opf import profile_v2
    route = with_settings(native_route(), None, **settings)
    chosen = bundle_v3.resource_set_descriptor(route)["constraints"]["programming_settings"]
    assert json.loads(profile_v2.profile_from_resource_set(
        bundle_v3.resource_set_descriptor(route)).canonical_json)["provider"]["settings"] == settings
    values = {**dict(zip(("pacing_us", "busy_check"), effective)), **WAITS}
    assert bundle_v3.effective_programming_settings(chosen) == {**values, "risks": risks}
    assert bind(b"x", programming_settings=chosen).profile.programming_settings == values


@pytest.mark.parametrize("settings", [
    {"programming_pacing_us": 1_000_001}, {"programming_pacing_us": -1},
    {"programming_pacing_us": 80.5}, {"programming_pacing_us": True},
    {"programming_pacing_us": 80, "busy_check_enable": 1}])
def test_a_profile_with_a_malformed_setting_is_not_saved(settings):
    from plasma_opf import profile_v2
    with pytest.raises(profile_v2.ProfileV2Error, match="PROVIDER_SETTING_INVALID"):
        with_settings(native_route(), **settings)


def test_the_shown_timing_parameters_are_the_ones_in_the_code():
    from plasma_opf import profile_v2
    rows = {row["name"]: row for row in profile_v2.profile_constraints(native_route())["parameters"]}
    official = bundle_v3.parse_route(json.loads(
        (ROOT / "data/opf/programming-routes/z2-site2-stm32f103c8t6-operations.json").read_text()))
    other = {row["name"]: row for row in profile_v2.profile_constraints(official)["parameters"]}
    # The 14 parameters of Owner Decision V1.9; the BSY check is number 12.
    assert set(rows) == set(other) and len(rows) == 14
    assert {name for name, row in rows.items() if row["state"] == "CONFIGURABLE"} == {
        "swd_clock_hz", "programming_pacing_us", "busy_check_enable", "job_timeout", *WAIT_SETTINGS}
    assert {name for name, row in other.items() if row["state"] == "CONFIGURABLE"} == {
        "swd_clock_hz", "job_timeout"}
    managed = {"programming_pacing_us", "busy_check_enable", "mass_erase_timeout", *WAIT_SETTINGS}
    missing = {"hardware_watchdog"}
    for shown, provider, absent in ((rows, set(), missing | {"mass_erase_timeout"}),
                                    (other, managed, missing)):
        states = {}
        for name, row in shown.items():
            states.setdefault(row["state"], set()).add(name)
        assert states.get("PROVIDER_MANAGED", set()) == provider
        assert states["NOT_IMPLEMENTED"] == absent
        assert shown["job_timeout"] == {
            "name": "job_timeout", "state": "CONFIGURABLE", "unit": "s", "value": 180,
            "minimum": 10, "maximum": 300}
        # A value is shown exactly where the code fixes one.
        assert {name for name, row in shown.items() if "value" in row} == (
            states["READ_ONLY"] | {"job_timeout"})
    program = (C_ROOT / "stm32f1/plasma_stm32f1.c").read_text()
    core = (C_ROOT / "swd/plasma_swd_fifo_core.h").read_text()
    value = {name: row.get("value") for name, row in rows.items()}
    assert f"PLASMA_SWD_WAIT_RETRIES {value['wait_retry_limit']}u" in core
    assert f"PLASMA_SWD_IDLE_DEFAULT {value['idle_clocks']}u" in core
    rules = bundle_v3.PROVIDER_SETTINGS_SCHEMA
    defaults = [rules[name]["default"] for name in WAIT_SETTINGS]
    assert defaults == list(WAITS.values()) == [100, 200, 0]
    assert f"program_ms = {defaults[0]}, erase_ms = {defaults[1]}, poll_us;" in program
    for name, limit in zip(WAIT_SETTINGS, ("PROGRAM_MAX_MS", "ERASE_MAX_MS", "POLL_MAX_US")):
        assert f"#define {limit} {rules[name]['maximum']}u" in program
    assert worker._FLASH_WAITS == {key: tuple(rules[name][k] for k in ("minimum", "maximum", "default"))
                                   for key, name in bundle_v3.FLASH_WAITS.items()}
    assert native.PROGRAMMING_SESSION_MAX_S == profile_v2.JOB_TIMEOUT_MAX_S
    # 1,000,000 cycles of the 100 MHz bus clock.
    assert value["transaction_timeout"] == 10 and "timeout_q <= 32'd1000000;" in (
        ROOT / "pl/rtl/swd/plasma_swd_site_axi_lite.sv").read_text()


def test_only_this_provider_offers_the_settings_and_old_resources_keep_their_identity():
    from plasma_opf import profile_v2
    official = bundle_v3.parse_route(json.loads(
        (ROOT / "data/opf/programming-routes/z2-site2-stm32f103c8t6-operations.json").read_text()))
    both = {"programming_pacing_us", "busy_check_enable", *WAIT_SETTINGS}
    assert not both & set(profile_v2.profile_constraints(official)["provider_settings"])
    assert both < set(profile_v2.profile_constraints(native_route())["provider_settings"])
    with pytest.raises(profile_v2.ProfileV2Error, match="PROVIDER_SETTING_UNSUPPORTED"):
        with_settings(official, programming_pacing_us=80, busy_check_enable=True)
    for route in (official, native_route()):
        plain = bundle_v3.resource_set_descriptor(route)
        assert "programming_settings" not in json.dumps(plain)
        same = profile_v2.apply_profile(route, profile_v2.builtin_profile(route))
        assert bundle_v3.resource_set_descriptor(same) == plain
    data = json.loads(json.dumps({**json.loads(ROUTE.read_text())}))
    data["profile"]["flash_profile"].update(paced(1_000_001))
    with pytest.raises(bundle_v3.BundleBuildError, match="PROGRAMMING_SETTINGS_INVALID"):
        bundle_v3.parse_route(data)
    data = json.loads(
        (ROOT / "data/opf/programming-routes/z2-site2-stm32f103c8t6-operations.json").read_text())
    data["profile"]["flash_profile"].update(paced(80))
    with pytest.raises(bundle_v3.BundleBuildError, match="PROGRAMMING_SETTINGS_UNSUPPORTED"):
        bundle_v3.parse_route(data)


def test_an_fpga_image_without_the_data_phase_still_fails(tmp_path, chip, program_file):
    """Nothing makes the chip send a WAIT any more; if one comes, the old IP ends the Job."""
    chip.fault("old-ip,wait-at=1700")
    adapter, _, _ = make_adapter(tmp_path, program_file)
    result = go(adapter, bind(d(1500)))
    assert (result["result"], result["code"]) == ("FAIL", "SWD_TRANSFER_FAILED"), result
    assert result["safe_off"] is True
    assert len(half_words(chip)) == len(set(half_words(chip)))


def test_a_wait_anywhere_is_recovered_and_nothing_is_done_twice(tmp_path, chip, program_file):
    adapter, _, _ = make_adapter(tmp_path, program_file)
    assert go(adapter, bind(d(1100)))["result"] == "PASS"
    total, erased = int(chip.did("time-us-and-transfers")[-1][2], 16), chip.did("erase")
    hidden = 0
    for at in [*range(8, 60), *range(60, total, max(37, total // 60))]:
        chip.flash.write_bytes(OLD)
        chip.log.unlink()
        chip.fault(f"wait-at={at}")
        result = go(adapter, bind(d(1100)))
        if result.get("code") == "TARGET_RESET_HALT_FAILED":  # it hid the proof of the reset
            assert chip.memory == OLD and not chip.did("erase", "program")
            hidden += 1
            continue
        assert (result["result"], result["safe_off"]) == ("PASS", True), (at, result)
        assert chip.memory[:2 * PAGE] == d(1100) + b"\xff" * (2 * PAGE - 1100)
        assert half_words(chip) == list(range(0, 1100, 2)) and chip.did("erase") == erased
        assert not chip.did("early")
    assert hidden <= 1


def test_a_wait_anywhere_in_a_sparse_hex_keeps_edges_and_neighbours(tmp_path, chip, program_file):
    """Program Only: odd start, odd end, a 1 KiB border and the last byte of the Flash."""
    sections = [(BASE + 0x101, b"abc"), (BASE + PAGE - 3, d(8)), (BASE + SIZE - 1, b"z")]
    clean = bytearray(b"\xff" * SIZE)
    clean[0x105] = clean[PAGE + 7] = clean[SIZE - 3] = 0x5A  # programmed bytes close by
    want = bytearray(clean)
    for at, data in sections:
        want[at - BASE:at - BASE + len(data)] = data
    adapter, _, _ = make_adapter(tmp_path, program_file, 5000)
    chip.flash.write_bytes(clean)
    assert go(adapter, bind_hex(hexfile(*sections)), ["program"])["result"] == "PASS"
    total, written = int(chip.did("time-us-and-transfers")[-1][2], 16), half_words(chip)
    assert len(written) == len(set(written)) == 2 + 5 + 1
    for at in range(40, total, 2):  # behind the reset
        chip.flash.write_bytes(clean)
        chip.log.unlink()
        chip.fault(f"wait-at={at}")
        result = go(adapter, bind_hex(hexfile(*sections)), ["program"])
        assert (result["result"], result["safe_off"]) == ("PASS", True), (at, result)
        assert chip.memory == bytes(want) and half_words(chip) == written
        assert not chip.did("early")


@pytest.mark.parametrize("khz,half", [(100, 500), (500, 100), (1000, 50), (2000, 25), (3000, 17),
                                      (4000, 13), (5000, 10), (8000, 7), (12500, 4), (100000, 4)])
def test_the_swd_clock_is_never_faster_than_asked(tmp_path, chip, program_file, khz, half):
    """Model only: signal quality above 5 MHz needs a hardware test."""
    adapter, _, _ = make_adapter(tmp_path, program_file, khz)
    assert go(adapter, bind(d(4095)))["result"] == "PASS"
    assert chip.memory[:4095] == d(4095)
    assert int(chip.did("half")[-1][1], 16) == half  # 12.5 MHz at most
    assert half_words(chip) == list(range(0, 4095, 2)) and not chip.did("dropped")


def test_erase_only_that_leaves_data_fails(tmp_path, chip, program_file):
    chip.fault("erase-weak=0x400")
    adapter, _, _ = make_adapter(tmp_path, program_file)
    result = adapter.run(2, "programming", operations=("erase",), cancel=threading.Event(),
                         flash_range=worker.FlashRange(bind(b"x").profile, "erase", BASE, 2 * PAGE),
                         deadline=time.monotonic() + 60)
    assert (result["result"], result["code"]) == ("FAIL", "ERASE_NOT_BLANK"), result


def test_a_missing_safe_off_is_unknown_and_a_foreign_site_lock_is_a_refusal(
        tmp_path, chip, program_file):
    adapter, _, _ = make_adapter(tmp_path, program_file)
    chip.fault("no-safe-off")
    with pytest.raises(worker.TransportUnknown, match="SAFE_OFF_NOT_VERIFIED"):
        go(adapter, bind(FW_A))
    chip.fault("site-locked")
    with pytest.raises(worker.TransportDenied, match="PS_OWNER_SITE_LOCK_UNAVAILABLE"):
        go(adapter, bind(FW_A))


@pytest.mark.parametrize("how,reason", [("cancel", "CANCELLED_DURING_OPERATION"),
                                        ("timeout", "OPERATION_TIMEOUT")])
def test_cancel_and_timeout_kill_the_program_and_prove_safe_off(tmp_path, chip, program_file, how,
                                                                reason):
    adapter, argvs, _ = make_adapter(tmp_path, program_file)
    chip.fault("hang=1500")
    real, cancel = adapter._popen, threading.Event()

    def popen(argv, **options):  # the hang ends with the killed program
        if len(argvs) == 1:
            chip.fault("")
        return real(argv, **options)

    adapter._popen = popen
    adapter.evidence_job[2] = "job-1"
    if how == "cancel":
        threading.Timer(0.5, cancel.set).start()
    with pytest.raises(worker.TransportFailed, match=reason):
        adapter.run(2, "programming", operations=tuple(EPV), image=bind(d(4096)), cancel=cancel,
                    deadline=time.monotonic() + (60 if how == "cancel" else 0.5))
    assert len(argvs) == 2 and not any("=0x08" in part for part in argvs[1])  # a probe only
    # SAFE_OFF is proven, a result is not: the record stays, also with a PASS line.
    acks = tmp_path / "acks"
    acks.mkdir()
    (acks / time.strftime("%Y-%m-%d.log", time.gmtime())).write_text(
        f"PASS 2 job-1 {'a' * 64} {time.time_ns()}\n")
    assert adapter.maintain_evidence(acks, lambda: True)["closed"] == 0
    [first, *_] = sorted(adapter.evidence_dir.glob("site2-job-1-*.json"))
    record = json.loads(first.read_text())
    assert (record["result"], record["termination_reason"]) == ("UNKNOWN", reason)
    assert go(adapter, bind(d(4096)))["result"] == "PASS"  # the next Job is complete


@pytest.mark.parametrize("policy", ["RESET_HALT", "RESET_RUN"])
def test_completion_reset_follows_the_verified_bytes(tmp_path, chip, program_file, policy):
    adapter, _, _ = make_adapter(tmp_path, program_file)
    result = go(adapter, bind(FW_A), finalization=policy)
    assert result["result"] == "PASS" and result["finalization"]["execution"] == "SUCCEEDED"
    events = [row[0] for row in chip.did("program", "reset", "core")]
    assert "reset" in events[len(events) - events[::-1].index("program"):]


# --------------------------------------------------- the adapter proves the result

@pytest.mark.parametrize("change,code", [
    (lambda text: text.replace("wrote 0x08000000 ", "wrote 0x08000002 "),
     "PROGRAM_RANGE_NOT_OBSERVED"),
    (lambda text: text.replace("erased 0x08000000 1024\n", ""), "ERASE_RANGE_NOT_OBSERVED"),
    (lambda text: text.replace("read 0x08000000 ", "read 0x08000400 "),
     "VERIFY_RANGE_NOT_OBSERVED")])
def test_a_line_that_differs_from_the_plan_is_no_pass(tmp_path, chip, program_file, change, code):
    adapter, _, _ = make_adapter(tmp_path, program_file)
    session = adapter._session

    def forged(*args, **options):
        log, rc, safe_off = session(*args, **options)
        assert change(log) != log
        return change(log), rc, safe_off

    adapter._session = forged
    result = go(adapter, bind(FW_A))
    assert (result["result"], result["code"]) == ("FAIL", code), result


def test_the_readback_file_is_compared_again(tmp_path, chip, program_file):
    adapter, _, _ = make_adapter(tmp_path, program_file)
    session = adapter._session

    def forged(*args, argv, **options):
        answer = session(*args, argv=argv, **options)
        path = Path(next(a for a in argv if a.startswith("readback="))[9:])
        path.write_bytes(b"\xee" + path.read_bytes()[1:])
        return answer

    adapter._session = forged
    result = go(adapter, bind(FW_A))
    assert (result["result"], result["code"]) == ("FAIL", "VERIFY_MISMATCH"), result


@pytest.mark.parametrize("extra", [
    ["erase=0x08000001,1024"], ["erase=0x08000000,1000"], ["erase=0x08010000,1024"],
    ["erase=0x0800fc00,2048"], ["read=0x07ffffff,4"], ["read=0x08000000,0"],
    ["write=0x08000000,4"], ["mass-erase=1"], ["unlock=1"], ["read=0x08000000"],
    ["read=0x08000000,4", "size=65536"], ["final=RUN"]])
def test_bad_arguments_never_reach_the_site(tmp_path, chip, program_file, extra):
    done = subprocess.run([program_file, "site=2", "khz=2000", "size=65536",
                           f"readback={tmp_path / 'r'}", *extra], capture_output=True, text=True)
    assert done.returncode == 2 and "PLASMA_ERROR=ARGUMENT_INVALID" in done.stdout, done.stdout
    assert chip.did("attach") == [] and chip.memory == OLD


# ------------------------------------------- REST -> Runtime -> Worker -> program

def native_route(**capabilities):
    data = json.loads(ROUTE.read_text())
    data["profile"]["capabilities"].update(capabilities)
    return bundle_v3.parse_route(data)


def test_the_test_route_changes_only_what_selects_the_programmer():
    official = json.loads((ROOT / "data/opf/programming-routes"
                           / "z2-site2-stm32f103c8t6-operations.json").read_text())
    route = json.loads(ROUTE.read_text())
    for key in ("route_id", "description"):
        official[key] = route[key]
    official["provider"]["id"] = worker.NATIVE_PROVIDER
    official["profile"]["capabilities"]["provider_package"] = worker.NATIVE_PROVIDER
    official["profile"]["id"] = route["profile"]["id"]
    official["profile"]["flash_profile"]["target_config"] = native.NATIVE_TARGET
    assert route == official
    assert not any(worker.NATIVE_PROVIDER in path.read_text()
                   for path in (ROOT / "data/opf").rglob("*.json"))


@contextlib.contextmanager
def native_stack(program: Path, *, installed=True, openocd=False, route=None, bundle=None,
                 in_process=True):
    """``openocd=False``: the OpenOCD engine of this PPU is not installed."""
    with short_tmp() as folder:
        root = Path(folder)
        product = root / "product"
        release = product / "releases/one/runtime"
        for name in ("ppu/native", "control-plane/z2"):
            (release / name).mkdir(parents=True)
        (product / "current").symlink_to("releases/one")
        (release / "control-plane/z2" / site_engine.ADMISSION_NAME).write_text("# test\n")
        (release / "control-plane/z2" / site_engine.ADMISSION_NAME).chmod(0o644)
        if installed:
            shutil.copy2(program, release / "ppu/native" / site_engine.NATIVE_PROGRAM)
            (release / "ppu/native" / site_engine.NATIVE_PROGRAM).chmod(0o755)
        adapter, argvs, _ = make_adapter(root, program)
        route = route or native_route()
        built = bundle or bundle_v3.build_user_image_bundle(route, FW_A)
        stack = Stack(root, in_process=in_process, bundle_options={"programming_bundle": built},
                      provider_adapters=(adapter,) if installed else ())
        stack.native_argvs = argvs
        real = site_engine.native_engine
        with patch.object(site_engine, "native_engine",
                          lambda *_a, **_k: real(product, require_root=False)):
            yield stack, bundle_v3.resource_set_descriptor(route), openocd


async def entered(stack, openocd):
    native_adapter = stack.core._provider_adapters.get((worker.NATIVE_PROVIDER, "fpga", "plasma_swd:5"))
    if native_adapter is not None:
        native_adapter.journal = stack.adapter.journal  # one FPGA Image for the whole PPU
    if not openocd:
        stack.core.adapter.not_ready = "ENGINE_SELECTION_MISSING"

        def absent(*_args, **_kwargs):
            raise site_engine.EngineNotReady("ENGINE_SELECTION_MISSING")
        stack.opf_context.enter_context(patch.object(site_engine, "load_engine", absent))


def native_jobs(program, *requests, **options):
    async def scenario():
        with native_stack(program, **options) as (stack, resource, openocd):
            async with stack:
                await entered(stack, openocd)
                done = [await submit(stack, request(resource)) for request in requests]
                assert stack.sim.argvs == [] and not hasattr(stack.sim, "parses")
                return done, stack.native_argvs, resource
    return run(scenario())


@pytest.mark.parametrize("openocd", [False, True])
def test_rest_jobs_run_without_any_openocd(chip, program_file, openocd):
    image = hexfile(*INSIDE)
    done, argvs, resource = native_jobs(
        program_file, lambda r: ops_body(r, EPV, FW_A), lambda r: body(r, image),
        lambda r: body(r, image, finalization="RESET_RUN"), openocd=openocd)
    for status, job in done:
        assert status == 202 and job["state"] == "success", job
    assert len(argvs) == 3
    result = done[1][1]["result"]
    assert find(result, "image_plan") == plan_of(resource, image, INSIDE)
    assert find(result, "opf_programmer_sha256") == site_engine._sha256(program_file)
    assert find(result, "opf_openocd_sha256") is None
    for at, data in INSIDE:
        assert chip.memory[at - BASE:at - BASE + len(data)] == data


def test_the_settings_of_a_bundle_reach_the_program_and_its_evidence(chip, program_file):
    route = with_settings(native_route(), programming_pacing_us=80, busy_check_enable=False)
    done, argvs, resource = native_jobs(
        program_file, lambda r: ops_body(r, EPV, FW_A), route=route)
    status, job = done[0]
    assert status == 202 and job["state"] == "success", job
    assert resource["constraints"]["programming_settings"] == {"pacing_us": 80, "busy_check": False}
    assert {"khz=5000", "pacing_us=80", "busy_check=0"} <= set(argvs[0])
    assert find(job["result"], "flash_write") == {"pacing_us": 80, "busy_check": False,
                                                  "wait_extra_transfers": 0}
    assert min(gaps(chip)) >= 80


def test_hex_truncation_needs_the_exact_approval(chip, program_file):
    image = hexfile(*CROSSING)
    done, argvs, _ = native_jobs(
        program_file, lambda r: body(r, image), lambda r: body(r, image, approval="0" * 64),
        lambda r: body(r, image, approval=sha(plan_of(r, image, CROSSING))))
    for _, job in done[:2]:
        assert safety(job)["code"] == "TRUNCATION_REQUIRED"
        assert safety(job)["hardware_touched"] is False
    assert done[2][1]["state"] == "success", done[2][1]
    assert len(argvs) == 1
    assert chip.memory == OLD[:-PAGE] + b"\xff" * (PAGE - 32) + bytes(range(32))


@pytest.mark.parametrize("name", BAD)
def test_bad_hex_files_are_refused_before_the_site(chip, program_file, name):
    image, code = BAD[name]
    [(_, job)], argvs, _ = native_jobs(program_file, lambda r: body(r, image))
    assert safety(job)["code"] == "IMAGE_HEX_REFUSED:" + code
    assert argvs == [] and chip.memory == OLD


def test_a_refused_chip_is_a_failed_job(chip, program_file):
    chip.fault("kib=128")
    [(_, job)], _, _ = native_jobs(program_file, lambda r: ops_body(r, EPV, FW_A))
    assert job["state"] != "success" and "FLASH_CAPACITY_MISMATCH" in str(job["result"]["error"])
    assert chip.memory == OLD


def test_a_chip_that_stays_busy_is_a_failed_job_and_the_site_stays_usable(chip, program_file):
    chip.fault("program-hangs=3")
    [(_, job)], _, _ = native_jobs(program_file, lambda r: ops_body(r, EPV, FW_A))
    assert job["state"] != "success" and "FLASH_BUSY_TIMEOUT" in str(job["result"]["error"])
    assert chip.memory[:len(FW_A)] != FW_A
    chip.fault("")
    [(_, job)], _, _ = native_jobs(program_file, lambda r: ops_body(r, EPV, FW_A))
    assert job["state"] == "success" and chip.memory[:len(FW_A)] == FW_A


def timed_out_job(program, chip, seconds, *, still_hangs=False, grace=60):
    """(Job, seconds after its start) of a Programmer that hangs until it is killed."""
    async def scenario():
        with native_stack(program) as (stack, resource, openocd):
            async with stack:
                await entered(stack, openocd)
                job_body = {**ops_body(resource, EPV, FW_A), "timeout_s": float(seconds)}
                shared = {key: job_body.pop(key) for key in ("image_asset", "asset_base64")
                          if key in job_body}
                adapter = stack.core._provider_adapters[
                    (worker.NATIVE_PROVIDER, "fpga", "plasma_swd:5")]
                real, calls = adapter._popen, []

                def popen(argv, **options):
                    calls.append(argv)
                    chip.fault("hang=200" if len(calls) == 1 else "hang=1" if still_hangs else "")
                    return real(argv, **options)
                adapter._popen = popen
                began = time.monotonic()
                status, answer = await stack.api("POST", "/api/jobs", {"jobs": [job_body], **shared})
                assert status == 202, answer
                job_id = answer["admissions"][0]["job_id"]
                while time.monotonic() < began + seconds + grace:
                    _, seen = await stack.api("GET", "/api/status")
                    for item in seen.get("terminal_evidence", []):
                        if item.get("job_id") == job_id:
                            took = time.monotonic() - began
                            _, receipt = await stack.api("GET", f"/api/jobs/{job_id}/receipt")
                            return receipt.get("job", item), took
                    await asyncio.sleep(0.05)
                raise AssertionError("the Job did not end")
    return run(scenario())


@pytest.mark.parametrize("still_hangs", [False, True])
def test_a_job_timeout_kills_the_program_and_says_only_what_is_proven(chip, program_file,
                                                                      still_hangs):
    job, took = timed_out_job(program_file, chip, 2, still_hangs=still_hangs)
    # TIMEOUT only with the proof that a session after the kill saw SAFE_OFF.
    assert job["state"] == ("error" if still_hangs else "timeout") and 2 <= took < 20, (job, took)
    assert (find(job["result"], "safe_off") is True) is not still_hangs, job


def test_a_sealed_site_is_proven_and_opened_by_the_program_that_sealed_it(chip, program_file):
    async def scenario():
        with native_stack(program_file) as (stack, resource, openocd):
            async with stack:
                await entered(stack, openocd)

                def ask(op, **fields):
                    return stack.core.handle({"protocol": worker.PROTOCOL, "op": op, **fields},
                                             (os.getpid(), os.getuid(), os.getgid()), "control")
                chip.fault("no-safe-off")
                _, job = await submit(stack, ops_body(resource, EPV, FW_A))
                assert job["state"] != "success"
                assert ask("status")["result"]["sealed_sites"] == [2]
                assert not ask("verify_site", site=2)["ok"]  # still unproven
                chip.fault("")
                native_adapter = stack.core._adapters[1]
                native_adapter.not_ready = "X"
                assert ask("verify_site", site=2)["error"] == "ENGINE_NOT_READY"
                native_adapter.not_ready = None
                reply = ask("verify_site", site=2)
                assert reply["ok"], reply
                assert ask("status")["result"]["sealed_sites"] == []
                assert stack.sim.argvs == []
                assert not any("=0x08" in part for part in stack.native_argvs[-1])
    run(scenario())


# ------------------------------------------------ evidence retention (#1870)

def test_retention_never_runs_beside_a_native_job_and_keeps_what_is_not_proven(
        chip, program_file, tmp_path, monkeypatch):
    """The real Runtime gate and one Worker with OpenOCD and native evidence."""
    from .test_ppu_log_retention import Store, day, give_space
    give_space(monkeypatch)
    (tmp_path / "openocd").mkdir()
    store = Store(tmp_path / "openocd")  # an OpenOCD PASS that may leave
    store.job("done")
    store.ack("done")

    def ack(*job_ids):
        with (store.acks / f"{day(time.time())}.log").open("a") as stream:
            for job_id in job_ids:
                stream.write(f"PASS 2 {job_id} {'a' * 64} {time.time_ns()}\n")

    async def scenario():
        with native_stack(program_file, openocd=True) as (stack, resource, openocd):
            async with stack:
                await entered(stack, openocd)
                await stack.control.start()
                adapter = stack.core._adapters[1]
                stack.core._adapters = (store.adapter, adapter)

                def clean():
                    stack.manager._retention_not_before = 0
                    return stack.core.maintain_evidence(
                        store.acks, lambda: worker.runtime_idle_gate(stack.root / "runtime.sock"))

                def records():
                    return {path.name: json.loads(path.read_text())
                            for path in adapter.evidence_dir.glob("site2-*.json")}

                async def job(*states):
                    _, done = await submit(stack, ops_body(resource, EPV, FW_A))
                    assert done["state"] in states, done
                    return done["job_id"]

                try:
                    # While the program runs, nothing of either program moves.
                    running, go_on, real = threading.Event(), threading.Event(), adapter._popen

                    def popen(argv, **options):
                        running.set()
                        assert go_on.wait(20)
                        return real(argv, **options)

                    adapter._popen = popen
                    first = asyncio.create_task(job("success"))
                    try:
                        assert await asyncio.to_thread(running.wait, 20)
                        for _ in range(3):
                            assert await asyncio.to_thread(clean) is False
                        assert store.closed() == []
                    finally:
                        go_on.set()
                    passed = await first
                    adapter._popen = real
                    silent = await job("success")  # its PASS is never acknowledged
                    chip.fault("kib=128")
                    failed = await job("failed", "error")
                    ack(passed, failed)
                    # Between two Jobs the Batch still holds the PPU.
                    assert await asyncio.to_thread(clean) is False and store.closed() == []
                    owner, _, token = stack._reservation
                    status, answer = await stack.api("POST", "/api/resource-reservations", {
                        "action": "release", "owner_id": owner, "token": token})
                    assert status == 200, answer
                    stack._reservation = None
                    for _ in range(100):
                        if await asyncio.to_thread(clean) is None:
                            break
                        await asyncio.sleep(0.02)
                    assert len(store.closed()) == 1  # the OpenOCD record left as well
                    assert [path.name for path in adapter.evidence_dir.glob("closed/*/*.json")] == [
                        f"site2-{passed}-r1.json"]
                    kept = records()
                    assert {(r["job_id"], r["result"]) for r in kept.values()} == {
                        (silent, "PASS"), (failed, "FAIL")}
                    assert all(r["schema"] == "plasma.ppu.native-evidence.v2" for r in kept.values())

                    # No proof of SAFE_OFF: never removed, not even with a PASS line.
                    chip.fault("no-safe-off")
                    unknown = await job("failed", "error")
                    ack(unknown)
                    with contextlib.nullcontext(lambda: True) as held:
                        stack.core.maintain_evidence(
                            store.acks, lambda: contextlib.nullcontext(held))
                    kept = records()
                    assert (unknown, "UNKNOWN") in {(r["job_id"], r["result"]) for r in kept.values()}
                    assert len(kept) == 3 and stack.sim.argvs == []
                finally:
                    await stack.control.close()
    run(scenario())


# ---------------------------------------------------------------- no fallback

def test_without_the_program_the_route_is_refused_and_openocd_is_not_used(chip, program_file):
    [(_, job)], argvs, _ = native_jobs(
        program_file, lambda r: ops_body(r, EPV, FW_A), installed=False, openocd=True)
    assert "MISSING:plasma-stm32f1" in job["result"]["error"]["message"], job["result"]["error"]["message"]
    assert argvs == [] and chip.memory == OLD


def test_the_worker_takes_exactly_the_named_programmer(chip, program_file, tmp_path):
    """The Worker decides again, whatever the Runtime asked for."""
    asked = []
    real = worker.SiteWorkerCore.handle

    def record(core, request, *peer, **options):
        if request.get("op") == "open_job_session":
            asked.append(dict(request))
        return real(core, request, *peer, **options)

    with patch.object(worker.SiteWorkerCore, "handle", record):
        [(_, job)], argvs, _ = native_jobs(program_file, lambda r: ops_body(r, EPV, FW_A))
    assert job["state"] == "success" and len(argvs) == 1
    [request] = asked
    request["deadline_monotonic"] = time.monotonic() + request["max_runtime_s"] - 1
    engine_sha = request["expected_engine_selection_sha256"]
    assert engine_sha == site_engine._sha256(program_file)

    def opened(*adapters, **change):
        """(error, chosen adapter, default adapter) of a fresh Worker."""
        default, _, _ = direct(Path(tempfile.mkdtemp(dir=tmp_path)), FW_A)
        default.engine_selection_sha256 = engine_sha  # even then it must not be taken
        core = worker.SiteWorkerCore(default, runtime_pid=os.getpid, lease_verifier=lambda *_: True,
                                     seal_dir=Path(tempfile.mkdtemp(dir=tmp_path)),
                                     image_root=tmp_path, provider_adapters=adapters)
        core.engine_selection_sha256 = engine_sha
        reply = core.handle({**request, **change}, (os.getpid(), os.getuid(), os.getgid()), "control")
        if not reply["ok"]:
            return reply["error"], None, default
        return None, core._sessions[reply["result"]["session_id"]].adapter, default

    adapter, _, _ = make_adapter(tmp_path, program_file)
    assert opened()[:2] == ("PROVIDER_ADAPTER_MISMATCH", None)
    assert opened(adapter)[:2] == (None, adapter)
    assert opened(adapter, expected_engine_selection_sha256="0" * 64)[0] == \
        "WORKER_ENGINE_SELECTION_MISMATCH"
    for provider in ("openocd-platform-reference", "some-provider"):
        route = {**request["provider_route"], "provider_package": provider}
        error, chosen, default = opened(adapter, provider_route=route)
        assert error is None and chosen is default
        # An OpenOCD without this target file refuses such a Route on its own.
        with pytest.raises(worker.TransportDenied):
            default._target_config(bind(FW_A))
    adapter.not_ready = "X"
    assert opened(adapter)[0] == "ENGINE_NOT_READY:X"


@pytest.mark.parametrize("iic_fails", [False, True])
@pytest.mark.parametrize("ready", [False, True])
def test_the_service_installs_it_from_the_verified_release_only(tmp_path, monkeypatch, capsys,
                                                                program_file, ready, iic_fails):
    import ppu_site_worker_service as service
    from plasma_interfaces import pin_router
    release = tmp_path / "releases/one"
    helper = release / "runtime/control-plane/z2" / site_engine.ADMISSION_NAME
    program = release / "runtime/ppu/native" / site_engine.NATIVE_PROGRAM
    for path in (helper, program):
        path.parent.mkdir(parents=True)
    helper.write_text("# test\n")
    helper.chmod(0o644)
    (tmp_path / "current").symlink_to("releases/one")
    if ready:
        shutil.copy2(program_file, program)
        program.chmod(0o755)
    real = site_engine.native_engine
    monkeypatch.setattr(service, "native_engine", lambda root: real(root, require_root=False))
    monkeypatch.setattr(service, "verified_iic_release", lambda *_: (release, tmp_path / "lib"))
    monkeypatch.setattr(service.sys, "path", list(sys.path))
    monkeypatch.setattr(pin_router, "validate_armv7_library", lambda path: None)

    def load(path):
        if iic_fails:
            raise ValueError("no library")
        return object()
    monkeypatch.setattr(pin_router, "load_library", load)
    adapters = service.installed_iic_adapters(tmp_path, tmp_path)
    names = [adapter.name for adapter in adapters]
    assert (native.NativeStm32f1Adapter.name in names) is ready
    assert len(names) == ready + (not iic_fails)
    assert ("NATIVE_SWD_NOT_READY" in capsys.readouterr().err) is not ready
    monkeypatch.setattr(service, "verified_iic_release", lambda *_: None)
    assert service.installed_iic_adapters(tmp_path, tmp_path) == ()


@pytest.mark.parametrize("native_ready", [True, False])
def test_the_fpga_plan_needs_no_openocd_engine(tmp_path, monkeypatch, native_ready):
    from types import SimpleNamespace
    from .test_ppu_active_fpga_handoff_gate1 import REQ, _switch_fixture
    co, _, _, options = _switch_fixture(tmp_path, monkeypatch, loaded_image="same")

    def engine(*_args, **_kwargs):
        if not native_ready:
            raise site_engine.EngineNotReady("NATIVE_PROGRAM_NOT_INSTALLED")
        return site_engine.NativeEngine(tmp_path, tmp_path, "plasma_swd", 5, 2000, "0" * 64)
    co._site_engine = lambda: SimpleNamespace(
        selected_identity=lambda **_k: {"selection": "MISSING"}, native_engine=engine)
    assert (co.plan_job_fpga(REQ, **options)["decision"] == "reuse") is native_ready


@pytest.mark.parametrize("break_it,code", [
    (lambda p: p.unlink(), "."), (lambda p: p.chmod(0o644), "NATIVE_PROGRAM_NOT_EXECUTABLE"),
    (lambda p: (p.unlink(), p.symlink_to("/bin/true")), "."), (lambda p: p.chmod(0o777), ".")])
def test_a_missing_or_untrusted_program_is_not_ready(tmp_path, break_it, code):
    release = tmp_path / "releases/one/runtime"
    program = release / "ppu/native" / site_engine.NATIVE_PROGRAM
    admission = release / "control-plane/z2" / site_engine.ADMISSION_NAME
    for path in (program, admission):
        path.parent.mkdir(parents=True)
        path.write_text("x")
        path.chmod(0o755)
    with pytest.raises(site_engine.EngineNotReady, match="NATIVE_PROGRAM_NOT_INSTALLED"):
        site_engine.native_engine(tmp_path, require_root=False)
    (tmp_path / "current").symlink_to("releases/one")
    assert site_engine.native_engine(tmp_path, require_root=False).record_sha256 == \
        site_engine._sha256(program)
    break_it(program)
    with pytest.raises(site_engine.EngineNotReady, match=code):
        site_engine.native_engine(tmp_path, require_root=False)


@pytest.mark.parametrize("row,proven", [
    ({}, True), ({"not_ready": "X"}, False), ({"driver_abi": "plasma_iic:1"}, False),
    ({"supported_sites": [1]}, False)])
def test_a_ppu_without_openocd_still_proves_its_sites(tmp_path, row, proven):
    from .test_reservation_worker_proof import CLEAN, isolate, physical
    manager, _, _ = isolate(tmp_path)
    physical(manager, {**CLEAN, "not_ready": "ENGINE_SELECTION_MISSING", "provider_adapters": [
        {"provider_package": worker.NATIVE_PROVIDER, "driver_abi": "plasma_swd:5",
         "supported_sites": [1, 2], "not_ready": None, **row}]})
    assert (manager._site_worker_proof(1.0) is not None) is proven
