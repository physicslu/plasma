"""Host-only: one Intel HEX Job through REST -> Runtime -> C-3 -> OpenOCD argv.

The Programmer decodes the file before any Site access, writes only bytes that
are inside the allowed window, and drops bytes only for the exact plan an
operator accepted. The Flash is simulated; the decoder tests also run against a
real OpenOCD when ``PLASMA_TEST_OPENOCD`` names one. No hardware is used.
"""
from __future__ import annotations

import base64
import hashlib
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from plasma_opf import bundle_v3

from .test_c3_programming_operations import commands, ops_route, ops_stack
from .test_c3_rest_flash_cycle import FlashSim, make_engine, run, short_tmp
from .test_ofe1b_resource_reuse_job_image import PPU_ID, execution_intent, submit

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "ps/runtime"), str(ROOT / "scripts")]
import ppu_site_adapter_abi5 as abi5  # noqa: E402
import ppu_site_worker as worker  # noqa: E402

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"),
                                reason="Linux AF_UNIX + SO_PEERCRED")
BASE, SIZE, PAGE = 0x08000000, 0x10000, 1024
EPV = ["erase", "program", "verify"]
INSIDE = [(BASE, bytes(range(1, 101))), (BASE + 5 * PAGE + 7, b"odd" * 7)]
CROSSING = [(BASE + SIZE - 32, bytes(range(64))), (0x1FFFF800, b"\x5a\xa5")]


def rec(address, kind, data=b""):
    raw = bytes((len(data), address >> 8 & 255, address & 255, kind)) + data
    return b":" + (raw + bytes((-sum(raw) & 255,))).hex().upper().encode() + b"\n"


EOF = rec(0, 1)


def hexfile(*sections):
    return abi5.hex_file(sorted(sections))


def body(resource, image, operations=EPV, approval=None, finalization="NO_RESET"):
    asset = bundle_v3.image_asset_descriptor(resource, image, image_format="intel_hex")
    binding = bundle_v3.job_image_binding(
        resource, asset, ppu_id=PPU_ID, site_id=2, operation=bundle_v3.PROGRAMMING,
        operations=operations, truncation_approval=approval)
    kinds = {p["kind"]: p["id"] for p in resource["packages"]}
    return {"site_id": 2, "operations": list(operations),
            "target": resource["constraints"]["icpn"],
            "provider": kinds["platform-provider"], "profile": kinds["programming-profile"],
            "job_binding": binding, "execution_intent": execution_intent(resource, finalization),
            "image_asset": asset, "asset_base64": base64.b64encode(image).decode()}


def plan_of(resource, image, sections):
    c = resource["constraints"]
    return bundle_v3.image_plan(
        sections, image_sha256=hashlib.sha256(image).hexdigest(), icpn=c["icpn"],
        resource_set_sha256=bundle_v3.sha256_hex(bundle_v3.canonical_json(resource)),
        window=(BASE, SIZE), erase_unit=PAGE)[0]


def sha(document):
    return bundle_v3.sha256_hex(bundle_v3.canonical_json(document))


def jobs(*requests, old=b"\x11" * SIZE, completion=None, tamper=None):
    """Terminal Jobs of ``requests`` (functions of the Resource Set), and the sim."""
    async def scenario():
        with short_tmp() as folder:
            stack, resource = ops_stack(folder, completion=completion)
            async with stack:
                stack.sim.memory[:] = old
                if tamper:
                    tamper(stack)
                done = [await submit(stack, request(resource)) for request in requests]
                return done, stack.sim, resource
    return run(scenario())


def safety(job):
    assert "site_worker_safety" in job["result"]["error"]["context"], repr(job["result"]["error"])
    return job["result"]["error"]["context"]["site_worker_safety"]


# ------------------------------------------------------------- whole file inside

@pytest.mark.parametrize("operations", [["program"], ["verify"], ["erase", "program"],
                                        ["program", "verify"], EPV])
def test_every_operation_list_touches_only_the_pages_of_the_file(operations):
    image = hexfile(*INSIDE)
    old = bytearray(b"\x11" * SIZE)
    if "erase" not in operations:
        for address, data in INSIDE:
            old[address - BASE:address - BASE + len(data)] = data
    [(status, job)], sim, resource = jobs(lambda r: body(r, image, operations), old=bytes(old))
    assert status == 202 and job["state"] == "success", job
    result = job["result"]["details"] if "details" in job["result"] else job["result"]
    plan = plan_of(resource, image, INSIDE)
    assert plan["dropped"] == []
    text = str(result)
    assert sha(plan) == sha(find(result, "image_plan"))
    assert find(result, "steps") == bundle_v3.image_plan_steps(plan, operations), text
    ran = commands(sim.argvs[-1])
    assert [c for c in ran if c.startswith("flash erase")] == ([
        f"flash erase_address 0x{BASE:08x} 0x00000400",
        f"flash erase_address 0x{BASE + 5 * PAGE:08x} 0x00000400"]
        if "erase" in operations else [])
    assert all(c.endswith(" 0 ihex") for c in ran if c.startswith("flash write"))
    for page in set(range(64)) - {0, 5}:
        assert sim.memory[page * PAGE:(page + 1) * PAGE] == b"\x11" * PAGE
    for address, data in INSIDE:
        assert sim.memory[address - BASE:address - BASE + len(data)] == data


def find(value, key):
    if isinstance(value, dict):
        if key in value:
            return value[key]
        value = value.values()
    elif not isinstance(value, list):
        return None
    return next((hit for hit in (find(item, key) for item in value) if hit is not None), None)


def test_reset_policy_is_gated_by_an_openocd_compare_of_the_same_bytes():
    image = hexfile(*INSIDE)
    [(_, job)], sim, _ = jobs(lambda r: body(r, image, finalization="RESET_RUN"),
                              completion=["NO_RESET", "RESET_RUN"])
    assert job["state"] == "success", job
    ran = commands(sim.argvs[-1])
    verify = next(i for i, c in enumerate(ran) if c.startswith("verify_image "))
    assert ran[verify].endswith(" 0 ihex") and verify < ran.index("reset run")


@pytest.mark.parametrize("fault", [
    lambda s: setattr(s.sim, "corrupt", True), lambda s: setattr(s.sim, "write_skew", 2)])
def test_wrong_readback_is_never_a_pass(fault):
    [(_, job)], _, _ = jobs(lambda r: body(r, hexfile(*INSIDE)), tamper=fault)
    assert job["state"] != "success" and "VERIFY_MISMATCH" in str(job["result"]["error"])


def d(size, seed=1):
    return bytes((i * 37 + seed) % 251 + 1 for i in range(size))


#: name: sections (offset, bytes) and the Flash the IC really has. The same 16
#: files were written by OpenOCD's own code (#2015, evidence i2015s2-hwplan).
PROGRAM_ONLY = {
    "sparse pages": ([(0, d(100)), (0x800, d(60)), (0xFC00, d(1024))], SIZE),
    "gap in one page": ([(0x10, d(16)), (0x200, d(16))], SIZE),
    "gap across neighbour pages": ([(0x3F0, d(5)), (0x404, d(7))], SIZE),
    "one untouched page between": ([(0x3FF, d(1)), (0x800, d(1))], SIZE),
    "last and first byte": ([(0x7FF, d(1)), (0xC00, d(1))], SIZE),
    "odd address": ([(0x101, d(8))], SIZE),
    "odd length": ([(0x100, d(7))], SIZE),
    "odd both": ([(0x101, d(1))], SIZE),
    "odd at both page edges": ([(0x401, d(1022))], SIZE),
    "last byte of Flash": ([(0xFFFF, d(1))], SIZE),
    "last bytes, odd start": ([(0xFFFD, d(3))], SIZE),
    "whole Flash": ([(0, d(SIZE))], SIZE),
    "33 sections": ([(i * 2048 + 1, d(3, i)) for i in range(32)] + [(0xFFFF, d(1))], SIZE),
    "smaller IC, cut": ([(0x7F00, d(512))], SIZE // 2),
    "smaller IC, cut, padding elsewhere":
        ([(0, d(16)), (0x300, d(16)), (0x7F00, d(512))], SIZE // 2),
    "smaller IC, skipped, padding elsewhere":
        ([(0, d(16)), (0x300, d(16)), (0x9000, d(512))], SIZE // 2),
}


@pytest.mark.parametrize("name", PROGRAM_ONLY)
def test_program_only_passes_only_when_every_byte_was_written(tmp_path, name):
    """Nothing is read back: OpenOCD's own count is the only proof (F1)."""
    sections, real = PROGRAM_ONLY[name]
    adapter, bound, sim = direct(tmp_path, hexfile(*((BASE + a, data) for a, data in sections)))
    sim.flash_size = real
    result = adapter.run(2, "programming", operations=("program",), image=bound, deadline=1e12,
                         cancel=threading.Event())
    written = all(sim.memory[a:a + len(data)] == data for a, data in sections)
    assert written is (real == SIZE)
    if written:
        assert result["result"] == "PASS", result
    else:
        assert (result["result"], result["code"]) == ("FAIL", "PROGRAM_RANGE_NOT_OBSERVED")


# ------------------------------------------------------------------- truncation

def test_dropped_bytes_need_the_exact_approval_and_are_never_written():
    image = hexfile(*CROSSING)
    seen = {}

    def accepted(resource):
        seen["plan"] = plan_of(resource, image, CROSSING)
        return body(resource, image, approval=sha(seen["plan"]))

    done, sim, _ = jobs(lambda r: body(r, image), lambda r: body(r, image, approval="0" * 64),
                        accepted)
    plan = seen["plan"]
    assert plan["dropped"] == [{"address": BASE + SIZE, "length": 32},
                               {"address": 0x1FFFF800, "length": 2}]
    for _, job in done[:2]:
        assert job["state"] != "success"
        statement = safety(job)
        assert statement["class"] == "PRE_HARDWARE_DENIED"
        assert statement["code"] == "TRUNCATION_REQUIRED"
        assert statement["hardware_touched"] is False and statement["image_plan"] == plan
    assert done[2][1]["state"] == "success", done[2][1]
    assert find(done[2][1]["result"], "image_plan") == plan
    assert len(sim.argvs) == 1  # neither refusal opened a programming session
    assert sim.memory[-32:] == bytes(range(32))
    assert sim.memory[:-PAGE] == b"\x11" * (SIZE - PAGE)
    assert sim.memory[-PAGE:-32] == b"\xff" * (PAGE - 32)


def test_an_approval_belongs_to_one_file_and_one_resource_set():
    image, other = hexfile(*CROSSING), hexfile(CROSSING[0], (0x1FFFF800, b"\x5a\xa4"))

    def stale(change):
        def request(resource):
            plan = {**plan_of(resource, image, CROSSING), **change}
            return body(resource, image, approval=sha(plan))
        return request

    def changed_file(resource):
        return body(resource, other, approval=sha(plan_of(resource, image, CROSSING)))

    def not_needed(resource):
        return body(resource, hexfile(*INSIDE), approval=sha(plan_of(resource, image, CROSSING)))

    done, sim, _ = jobs(changed_file, stale({"resource_set_sha256": "1" * 64}),
                        stale({"icpn": "STM32F103CBT6"}), not_needed)
    assert [safety(job)["code"] for _, job in done] == [
        *["TRUNCATION_REQUIRED"] * 3, "TRUNCATION_APPROVAL_UNEXPECTED"]
    assert sim.argvs == [] and sim.memory == b"\x11" * SIZE


# --------------------------------------------- refused whatever anybody accepted

BAD = {
    "empty": (EOF, "EMPTY"),
    "no eof": (rec(0, 4, b"\x08\x00") + rec(0, 0, b"abcd"), "EOF_MISSING"),
    "data after eof": (rec(0, 4, b"\x08\x00") + rec(0, 0, b"ab") + EOF + rec(2, 0, b"c") + EOF,
                       "DATA_AFTER_EOF"),
    "checksum": (rec(0, 0, b"abcd")[:-3] + b"00\n" + EOF, "CHECKSUM"),
    "short record": (b":10000000AABBCC\n" + EOF, "MALFORMED_RECORD"),
    "long record": (rec(0, 0, b"abcd").replace(b":04", b":02") + EOF, "MALFORMED_RECORD"),
    "odd digits": (rec(0, 0, b"abcd")[:-2] + b"\n" + EOF, "MALFORMED_RECORD"),
    "text": (b"hello\n" + EOF, "MALFORMED_RECORD"),
    "binary": (b"\x00\x01\x02", "MALFORMED_RECORD"),
    "leading space": (b" " + EOF, "MALFORMED_RECORD"),
    "unknown type": (rec(0, 6, b"ab") + EOF, "MALFORMED_RECORD"),
    "eof with data": (rec(0, 1, b"a"), "MALFORMED_RECORD"),
    "short base": (rec(0, 4, b"\x08") + EOF, "MALFORMED_RECORD"),
    "empty data": (rec(0, 0) + EOF, "MALFORMED_RECORD"),
    "64K wrap": (rec(0, 4, b"\x08\x00") + rec(0xFFFE, 0, b"abcd") + EOF, "MALFORMED_RECORD"),
    "overlap": (rec(0, 4, b"\x08\x00") + rec(0, 0, b"abcd") + rec(2, 0, b"cdef") + EOF, "OVERLAP"),
    "same twice": (rec(0, 4, b"\x08\x00") + rec(0, 0, b"ab") * 2 + EOF, "OVERLAP"),
    "all outside": (hexfile((BASE - 4, b"abcd"), (BASE + SIZE, b"x")), "OUTSIDE_FLASH_WINDOW"),
    "65 sections": (hexfile(*((BASE + i * 512, b"x") for i in range(65))), "TOO_MANY_SECTIONS"),
}


@pytest.mark.parametrize("name", BAD)
def test_bad_files_are_refused_before_any_site_access(name):
    image, code = BAD[name]
    done, sim, _ = jobs(lambda r: body(r, image), lambda r: body(r, image, approval="0" * 64),
                        lambda r: body(r, hexfile(*INSIDE)))
    for _, job in done[:2]:

        assert safety(job)["code"] == "IMAGE_HEX_REFUSED:" + code
        assert safety(job)["class"] == "PRE_HARDWARE_DENIED"
    assert done[2][1]["state"] == "success"  # the next Job on this Site is unaffected
    assert len(sim.argvs) == 1


def direct(tmp_path, image, *, window=SIZE, approval=None, unit=PAGE, sim=None, **tools):
    sim = sim or FlashSim(BASE, SIZE)
    engine = make_engine(tmp_path / "openocd", "0.12.0-x-plasma-swd-666666666666")
    adapter = abi5.Abi5OpenocdAdapter(
        openocd_root=Path(engine["openocd_root"]), python=Path(sys.executable), adapter_khz=500,
        journal=tmp_path / "j", record_dir=tmp_path / "rec",
        **{"run": sim.run, "popen": sim.popen, **tools},
        openocd_running=lambda: False, poll_s=0.01, evidence_dir=tmp_path / "evidence")
    (tmp_path / "rec").mkdir()
    bound = worker.FlashImage(worker.parse_flash_profile({
        "icpn": "STM32F103C8T6", "target_config": "target/stm32f1x.cfg",
        "flash_base": BASE, "flash_size": SIZE, "erase_granularity": unit}), image,
        hashlib.sha256(image).hexdigest(), BASE,
        {"window": window, "resource_set_sha256": "2" * 64, "truncation_approval": approval})
    return adapter, bound, sim


def program(adapter, bound):
    return adapter.run(2, "programming", operations=tuple(EPV), image=bound, deadline=1e12,
                       cancel=threading.Event())


def test_a_page_that_leaves_the_window_is_refused(tmp_path):
    adapter, bound, sim = direct(tmp_path, hexfile((BASE + 1024, b"abcd")), window=1500)
    with pytest.raises(worker.TransportDenied, match="PAGE_OUTSIDE_FLASH_WINDOW"):
        program(adapter, bound)
    assert sim.argvs == []


@pytest.mark.parametrize("answer", [
    subprocess.CompletedProcess([], 1, "", ""), subprocess.CompletedProcess([], 0, "", ""),
    subprocess.CompletedProcess([], 0, "address 0x08000000 length 0x00000005\n", "")])
def test_a_disagreeing_or_failing_openocd_refuses_the_file(tmp_path, answer):
    adapter, bound, sim = direct(tmp_path, hexfile((BASE, b"abcd")), run=lambda *a, **k: answer)
    with pytest.raises(worker.TransportDenied, match="OPENOCD_DISAGREES"):
        program(adapter, bound)
    assert sim.argvs == []


def test_64_sections_and_the_last_byte_of_flash_are_programmed(tmp_path):
    sections = [(BASE + i * PAGE, b"x") for i in range(63)] + [(BASE + SIZE - 1, b"z")]
    adapter, bound, sim = direct(tmp_path, hexfile(*sections))
    result = program(adapter, bound)
    assert result["result"] == "PASS", result
    assert worker.programming_receipt_error(tuple(EPV), result, image=bound,
                                            flash_range=None) is None
    assert sim.memory[-1:] == b"z" and len(result["image_plan"]["sections"]) == 64
    for change in ({"image_plan": None}, {"steps": {**result["steps"], "program": {}}},
                   {"image_plan": {**result["image_plan"], "icpn": "OTHER"}},
                   {"image_plan": {**result["image_plan"],
                                   "dropped": [{"address": 0, "length": 1}]}}):
        assert worker.programming_receipt_error(tuple(EPV), {**result, **change}, image=bound,
                                                flash_range=None) == "IMAGE_PLAN_NOT_VERIFIED"


# -------------------------------------------------------------------- real parser

def real_run(argv, **kw):
    """The adapter's own command line on the OpenOCD named by the environment."""
    binary = os.environ["PLASMA_TEST_OPENOCD"]
    words = [w.replace(" port ", "_port ") if w.endswith(" port disabled") else w for w in argv[3:]]
    return subprocess.run([binary, "-s", os.environ["PLASMA_TEST_OPENOCD_SCRIPTS"], *words], **kw)


@pytest.mark.skipif(not os.environ.get("PLASMA_TEST_OPENOCD"), reason="no real OpenOCD named")
@pytest.mark.parametrize("sections", [
    INSIDE, CROSSING[:1], [(BASE + 0xFFF0, b"q" * 64)],
    [(BASE + i * PAGE, bytes([i]) * 33) for i in range(64)]])
def test_real_openocd_reads_the_same_sections(tmp_path, sections):
    path = tmp_path / "a.hex"
    path.write_bytes(hexfile(*sections))
    adapter, _, _ = direct(tmp_path, b":", run=real_run)
    assert adapter._decode(path) == sections


# ---------------------------------------------------------------------- contract

def test_the_binding_names_the_window_the_format_and_the_approval():
    resource = bundle_v3.resource_set_descriptor(ops_route())
    image = hexfile(*INSIDE)
    plain, approved = body(resource, image), body(resource, image, approval="a" * 64)
    assert plain["job_binding"]["range"] == {"address": BASE, "length": SIZE}
    assert "truncation_approval" not in plain["job_binding"]
    assert approved["job_binding"] == {**plain["job_binding"], "truncation_approval": "a" * 64}
    raw = bundle_v3.image_asset_descriptor(resource, b"abc")
    assert raw["format"] == "binary" and raw["load_address"] == BASE
    for asset, approval in ((raw, "a" * 64), (plain["image_asset"], "A" * 64),
                            (plain["image_asset"], 1)):
        with pytest.raises(bundle_v3.BundleBuildError, match="TRUNCATION_APPROVAL_INVALID"):
            bundle_v3.job_image_binding(
                resource, asset, ppu_id=PPU_ID, site_id=2, operation="programming",
                operations=EPV, truncation_approval=approval)


def test_a_hex_bundle_declares_its_format_by_name():
    image = hexfile(*INSIDE)
    route = ops_route()
    built = bundle_v3.build_user_image_bundle(route, image, filename="fw.hex")
    assert built.image_filename == "fw.hex"
    asset = bundle_v3.image_asset_descriptor(
        bundle_v3.resource_set_descriptor(route), image, image_format="intel_hex")
    assert built.image_asset_sha256 == sha(asset)
    with pytest.raises(bundle_v3.BundleBuildError, match="IMAGE_FILENAME_INVALID"):
        bundle_v3.build_image_bundle(route, image, image_filename="fw.bin",
                                     asset_package_id="a", bundle_name="b",
                                     image_format="intel_hex")
    assert bundle_v3.safe_image_filename("a b.hex") == "image.hex"
    assert bundle_v3.safe_image_filename("a b.bin") == "image.bin"
