"""TEST BRANCH ONLY (issue 2039, H2 to H4), never merge.

The native Programmer without its pause and without its WAIT interception, over
the merged C core. The model holds one accepted write while the bus is busy and
drops it on ABORT, DPIDR and CTRL/STAT (ARM IHI 0031G B4.2.7). Not hardware evidence.
"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

C = Path(__file__).resolve().parents[3] / "software/native"
OLD = b"\x11" * 65536


def build(folder: Path, core: str) -> Path:
    (folder / "core.c").write_text(core)
    out = folder / "program"
    subprocess.run([shutil.which("cc"), "-std=c11", "-Wall", "-Wextra", "-O1", "-g",
                    "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                    "-I", C / "swd", "-I", C / "pin_router", C / "stm32f1/plasma_stm32f1.c",
                    C / "stm32f1/tests/plasma_stm32f1_sim.c", folder / "core.c", "-o", out],
                   check=True)
    return out


CORE = (C / "swd/plasma_swd_fifo_core.c").read_text()


@pytest.fixture(scope="module")
def program(tmp_path_factory):
    return build(tmp_path_factory.mktemp("p"), CORE)


def run(program, tmp_path, size, khz, fault=""):
    data = bytes((7 * i + 3) % 251 for i in range(size))
    for name, content in (("flash", OLD), ("data", data), ("trace", b"")):
        (tmp_path / name).write_bytes(content)
    done = subprocess.run(
        [program, "site=1", f"khz={khz}", "size=65536", f"readback={tmp_path / 'rb'}",
         f"data={tmp_path / 'data'}", "erase=0x08000000,1024", f"write=0x08000000,{size}",
         "read=0x08000000,1024"], capture_output=True, text=True, timeout=60,
        env={"PLASMA_SIM_FLASH": str(tmp_path / "flash"), "PLASMA_SIM_FAULT": fault,
             "PLASMA_SIM_TRACE": str(tmp_path / "trace")})
    trace = (tmp_path / "trace").read_text()
    assert "FORBIDDEN" not in trace and "PLASMA_TEST_BUILD=I2039" in done.stdout
    return done, trace, (tmp_path / "flash").read_bytes(), data


@pytest.mark.parametrize("khz", [2000, 5000])
@pytest.mark.parametrize("size", [8, 16, 32, 1024])  # 4, 8, 16 and 512 half-words
def test_every_write_arrives_once_after_real_waits(program, tmp_path, size, khz):
    done, trace, flash, data = run(program, tmp_path, size, khz)
    assert done.returncode == 0, done.stdout
    assert flash == data + b"\xff" * (1024 - size) + OLD[1024:]
    assert "\nwait " in trace and "dropped" not in trace
    writes = re.findall(r"^program (\S+)", trace, re.M)
    assert len(writes) == len(set(writes)) == size // 2
    assert "wdataerr=0 stickyerr=0 stickyorun=0" in done.stdout
    aborts = re.findall(r"^abort (\S+)", trace, re.M)
    assert set(aborts[1:]) <= {"0x00000010", "0x0000001e"} and "0x00000010" in aborts


@pytest.mark.parametrize("size", [8, 32])
def test_a_stall_longer_than_the_drain_is_a_fail_with_wdataerr(program, tmp_path, size):
    done, trace, flash, data = run(program, tmp_path, size, 5000, "slow-chip=3000")
    assert done.returncode == 1 and "PLASMA_ERROR=" in done.stdout
    assert "dropped" in trace and flash[:size] != data


def test_without_the_drain_the_last_write_is_lost_and_seen(tmp_path):
    call = "s->write_buffered ? drain_writes(s, tail - head) : PLASMA_SWD_OK"
    assert CORE.count(call) == 1
    program = build(tmp_path, CORE.replace(call, "s->write_buffered && !drain_writes ? -1 : PLASMA_SWD_OK"))
    done, trace, flash, data = run(program, tmp_path, 32, 5000)
    assert "dropped" in trace and flash[:32] != data and done.returncode == 1


def test_the_old_ip_still_fails(program, tmp_path):
    done, _, _, _ = run(program, tmp_path, 32, 2000, "old-ip")
    assert done.returncode == 1
