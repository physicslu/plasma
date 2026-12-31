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
READY = '''        if (flash_ready(100, "FLASH_PROGRAM_ERROR"))
            return -1;
    }
'''
UNCHECKED = "    }\n" + READY.replace("        if", "    if").replace("            r", "        r")[:-6]


@pytest.mark.parametrize("nth,size", [(1, 4), (1, 1500), (2, 1500), (300, 1500)])  # (1, 4): the last one
def test_the_model_catches_a_program_that_does_not_wait(tmp_path, chip, program_file, nth,
                                                             size):
    """The chip loses one half-word that arrives while it is busy, and reports no error."""
    source = (C_ROOT / "stm32f1/plasma_stm32f1.c").read_text()
    assert source.count(READY) == 1
    (tmp_path / "old.c").write_text(source.replace(READY, UNCHECKED))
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
def native_stack(program: Path, *, installed=True, openocd=False):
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
        built = bundle_v3.build_user_image_bundle(native_route(), FW_A)
        stack = Stack(root, bundle_options={"programming_bundle": built},
                      provider_adapters=(adapter,) if installed else ())
        stack.native_argvs = argvs
        real = site_engine.native_engine
        with patch.object(site_engine, "native_engine",
                          lambda *_a, **_k: real(product, require_root=False)):
            yield stack, bundle_v3.resource_set_descriptor(native_route()), openocd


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
