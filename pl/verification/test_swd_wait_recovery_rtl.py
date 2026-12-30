"""Runner of the #2039 tests: WAIT/FAULT data phase, retry, write completion.

Every mutation removes one protection from a temporary copy of the RTL or of
the C core. The named test must then fail, so none of them is vacuous.
"""
import logging
import re
import subprocess
from pathlib import Path

import pytest
from cocotb_test.simulator import run

PL = Path(__file__).resolve().parents[1]
NATIVE = PL.parent / "software/native"
ENGINE = PL / "rtl/swd/plasma_swd_transaction_engine.sv"
SITE = PL / "rtl/swd/plasma_swd_site_axi_lite.sv"
CORE = NATIVE / "swd/plasma_swd_fifo_core.c"
MODULE = "test_swd_wait_recovery"
TESTS = re.findall(r"^async def (\w+)\(dut\)", (
    PL / f"verification/cocotb/{MODULE}.py").read_text(), re.M)
RANDOM = "random_traffic_never_reports_a_false_ok"

MUTATIONS = {
    "no_data_phase": (SITE, ".cmd_error_data_phase(orun_detect_q)",
                      ".cmd_error_data_phase(1'b0)",
                      "refused_transfers_have_the_exact_wire_shape"),
    "always_data_phase": (SITE, ".cmd_error_data_phase(orun_detect_q)",
                          ".cmd_error_data_phase(1'b1)",
                          "refused_transfers_without_orundetect_have_no_data_phase"),
    "refused_read_checks_parity": (
        ENGINE, "enter_phase(PH_DRAIN, 8'd33);\n                                    else begin",
        "enter_phase(PH_DATA, 8'd32);\n                                    else begin",
        "refused_transfers_have_the_exact_wire_shape"),
    "refused_write_sends_payload": (
        ENGINE, "write_q <= 32'd0;\n                                        enter",
        "enter", "refused_transfers_have_the_exact_wire_shape"),
    "refused_ctrl_stat_counts": (
        SITE, "if (resp_status == 4'd0) begin", "if (1'b1) begin",
        "data_phase_follows_only_accepted_ctrl_stat_accesses"),
    "bank_is_ignored": (
        SITE, "dp_bank0_q <= active_data_q == 4'd0;", "dp_bank0_q <= 1'b1;",
        "data_phase_follows_only_accepted_ctrl_stat_accesses"),
    "ctrl_stat_read_is_ignored": (
        SITE, "orun_detect_q <= resp_data[0];", ";",
        "data_phase_survives_a_new_owner_and_an_fpga_reset"),
    "fpga_reset_assumes_off": (
        SITE, "orun_detect_q <= 1'b1; dp_bank0_q", "orun_detect_q <= 1'b0; dp_bank0_q",
        "data_phase_survives_a_new_owner_and_an_fpga_reset"),
    "abort_clears_all_flags": (CORE, ".value = 0x10u", ".value = 0x1Eu",
                               "dropped_write_is_reported_and_stays_visible"),
    "write_is_not_confirmed": (CORE, "    if (!s->ap_write_open)\n",
                               "    if (s)\n",
                               "ok_means_that_buffered_writes_are_finished"),
    "lost_read_is_ignored": (CORE, "    if (!s->posted_read)\n", "    if (s)\n",
                             "posted_reads_are_matched_or_reported"),
    "replay_past_a_wait": (CORE, "        if (later_ok)\n", "        if (0)\n",
                           "transfer_executed_past_a_wait_is_never_replayed"),
    "read_overtakes_writes": (CORE, "if (tail > head && op_never_waits(next)",
                              "if (0 && op_never_waits(next)",
                              "ok_means_that_buffered_writes_are_finished"),
    "mode_is_not_learned": (CORE, "    if (s->mode_known)\n", "    if (s)\n",
                            "mode_is_learned_before_the_first_refusal"),
    "last_write_gets_no_time": (CORE, "s->write_buffered ? drain_writes(",
                                "0 ? drain_writes(",
                                "last_write_behind_a_wait_is_not_lost"),
    "client_may_repeat_after_the_limit": (
        CORE, "return fault(s, PLASMA_SWD_ACK_WAIT);",
        "return PLASMA_SWD_ACK_WAIT;", "the_last_allowed_repeat_still_succeeds"),
    "no_retry_limit": (CORE, "retries[head]++ == PLASMA_SWD_WAIT_RETRIES",
                       "retries[head]++ == 80u",
                       "endless_wait_stops_at_the_retry_limit"),
}


def simulate(tmp_path, module, testcase=None, mutation=None,
             top="swd_c_core_site_tb", **env):
    sources = {}
    for path in (ENGINE, SITE, CORE):
        text = path.read_text()
        if mutation and mutation[0] == path:
            assert text.count(mutation[1]) == 1, "source changed: re-review mutation"
            text = text.replace(mutation[1], mutation[2])
        sources[path] = tmp_path / path.name
        sources[path].write_text(text)
    library = tmp_path / "libplasma_swd_fifo_core.so"
    # A mutation may leave a function or variable without a user.
    subprocess.run(
        ["gcc", "-std=c11", "-Wall", "-Wextra", "-pedantic", "-O1", "-fPIC",
         *([] if mutation else ["-Werror"]), "-shared",
         f"-I{NATIVE / 'swd'}", f"-I{NATIVE / 'pin_router'}",
         str(sources[CORE]), str(PL / "verification/cocotb/swd_c_core_abi.c"),
         "-o", str(library)], check=True)
    bench = [PL / "sim/swd_c_core_site_tb.sv"]
    if top == "swd_eight_site_tb":
        bench.append(PL / "sim/swd_eight_site_tb.sv")
    run(simulator="icarus",
        verilog_sources=[str(x) for x in (
            sources[ENGINE], sources[SITE], *bench, PL / "sim/IOBUF.sv",
            PL / "sim/mpe_obuf_stub.sv",
            PL / "verification/sva/plasma_swd_site_checks.sv")],
        toplevel=top, module=module, testcase=testcase,
        compile_args=["-g2012"], timescale="1ns/1ps",
        python_search=[str(PL / "verification/cocotb")],
        extra_env={"PLASMA_SWD_C_CORE_SO": str(library), **env},
        sim_build=str(tmp_path / "sim"))


@pytest.mark.parametrize("testcase", [x for x in TESTS if x != RANDOM])
def test_wait_recovery(testcase, tmp_path):
    simulate(tmp_path, MODULE, testcase)


@pytest.mark.parametrize("seed", ["2039", "2040", "2041", "2042"])
def test_random_traffic(seed, tmp_path):
    simulate(tmp_path, MODULE, RANDOM, PLASMA_SWD_SEED=seed)


def test_eight_sites(tmp_path):
    simulate(tmp_path, "test_swd_eight_sites", top="swd_eight_site_tb")


@pytest.mark.parametrize("name", sorted(MUTATIONS))
def test_mutation_is_detected(name, tmp_path, caplog):
    *mutation, testcase = MUTATIONS[name]
    assert testcase in TESTS
    caplog.set_level(logging.INFO)
    with pytest.raises(SystemExit):
        simulate(tmp_path, MODULE, testcase, mutation)
    assert f"{testcase} failed" in caplog.text
