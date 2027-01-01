"""Site adapter of the native STM32F1 Programmer (no OpenOCD).

Everything around the program is the existing ABI-v5 Site session: Root Site
admission, one child process, cancel, timeout, raw evidence, revoke and the
SAFE_OFF observation. This file only writes the command line of
``plasma-stm32f1`` and proves its result. A Route selects it by its
``provider.id``; nothing here falls back to OpenOCD, and OpenOCD never runs a
Route of this provider.
"""
from __future__ import annotations

import base64
import hashlib
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from ppu_site_adapter_abi5 import (_FINAL_MARK, NO_RESET, PROGRAMMING_SESSION_MAX_S,
                                    Abi5OpenocdAdapter, hex_sections)
from ppu_site_engine import NativeEngine
from ppu_site_worker import (NATIVE_PROVIDER, PROGRAMMING, FlashImage, FlashRange,
                             TransportDenied)

#: No OpenOCD engine ships this name, so a PPU without this adapter refuses the
#: Route (TARGET_CONFIG_NOT_FOUND) before it touches the Site.
NATIVE_TARGET = "target/plasma_native_stm32f1.cfg"
_DID = re.compile(r"^(erased|wrote|read) (0x[0-9a-f]{8}) (\d+)(?: padding \d+)?$", re.MULTILINE)
_ERROR = re.compile(r"^PLASMA_ERROR=([A-Z0-9_]{1,64})$", re.MULTILINE)
_TARGET = re.compile(r"^PLASMA_TARGET idcode=(0x[0-9a-f]{8}) flash_kib=(\d+) ", re.MULTILINE)
_PROGRAMMING = re.compile(
    r"^PLASMA_PROGRAMMING pacing_us=(\d+) busy_check=([01]) wait_extra=(\d+)$", re.MULTILINE)
_WAITS = re.compile(
    r"^PLASMA_FLASH_WAITS program_ms=(\d+) erase_ms=(\d+) poll_us=(\d+)$", re.MULTILINE)
_WAIT_KEYS = ("program_unit_timeout_ms", "erase_unit_timeout_ms", "busy_poll_us")
_STEP_OF = {"erase": "erased", "program": "wrote", "verify": "read", "read": "read"}


class NativeStm32f1Adapter(Abi5OpenocdAdapter):
    name = "z2-abi5-swd-native-stm32f1"
    tool = "native"
    operations = frozenset({PROGRAMMING, "read"})
    provider_bindings = ((NATIVE_PROVIDER, "fpga", "plasma_swd:5"),)

    def __init__(self, *, engine: NativeEngine, python: Path, **session: Any) -> None:
        super().__init__(openocd_root=engine.program.parent, python=python,
                         adapter_khz=engine.adapter_khz, adapter_driver=engine.adapter_driver,
                         **session)
        self.engine = engine
        self.engine_selection_sha256 = engine.record_sha256

    @property
    def admission(self) -> Path:
        return self.engine.admission

    def _command(self, site: int, khz: int) -> list[str]:
        return [str(self.engine.program), f"site={site}", f"khz={khz}"]

    def _argv(self, site: int) -> list[str]:
        return self._command(site, self.adapter_khz)

    def _routed(self, argv: list[str], site: int, route: str | None) -> list[str]:
        return argv if route is None else [*argv, f"route={route}"]

    def _decode(self, path: Path) -> list[tuple[int, bytes]]:
        return hex_sections(path.read_bytes())  # the program gets sections, never a file

    def _run_operations(self, site: int, operations: tuple[str, ...], *, deadline: float,
                        cancel: threading.Event, image: FlashImage | None,
                        flash_range: FlashRange | None,
                        stage_event: Callable[[str, str], None] | None = None,
                        finalization: str = NO_RESET,
                        expected_identity: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        bound, address, length, erase_address, erase_length = self._bound(
            operations, image, flash_range)
        profile = bound.profile
        if ((profile.target_config, profile.flash_base, profile.erase_granularity)
                != (NATIVE_TARGET, 0x08000000, 1024) or profile.flash_size > 128 * 1024):
            raise TransportDenied("FLASH_PROFILE_TARGET_MISMATCH")
        base: dict[str, Any] = {"icpn": bound.icpn, "target_config": profile.target_config,
                                **self._clock_evidence(profile)}

        def emit(stage: str, event: str) -> None:
            if stage_event is not None:
                try:
                    stage_event(stage, event)
                except Exception:
                    pass  # Observation cannot alter a completed Flash operation.

        with tempfile.TemporaryDirectory(prefix="plasma-c3-op-") as directory:
            data, readback = Path(directory) / "data.bin", Path(directory) / "readback.bin"
            plan, kept, pages = None, [], [(erase_address, erase_length)]
            reads = [(address, length)]
            if image is not None and image.hex_image is not None:
                plan, kept, pages = self._stage_hex(image, Path(directory) / "image.hex")
                base["image_plan"], reads = plan, pages
            elif image is not None:
                kept = [(address, image.payload)]
            argv = [*self._command(site, self._clock_khz(profile)), f"size={profile.flash_size}",
                    f"readback={readback}"]
            wanted_settings = profile.programming_settings or {"pacing_us": 0, "busy_check": True}
            if profile.programming_settings is not None:
                argv += [f"pacing_us={wanted_settings['pacing_us']}",
                         f"busy_check={int(wanted_settings['busy_check'])}",
                         *(f"{option}={wanted_settings[key]}" for option, key in zip(
                             ("program_ms", "erase_ms", "poll_us"), _WAIT_KEYS))]
                half_words = sum((start + len(part) + 1) // 2 - start // 2 for start, part in kept)
                if ("program" in operations and half_words * wanted_settings["pacing_us"] / 1e6
                        > min(deadline - time.monotonic(), PROGRAMMING_SESSION_MAX_S)):
                    raise TransportDenied("PACING_EXCEEDS_JOB_TIME")  # nothing was touched
            if kept:
                data.write_bytes(b"".join(part for _, part in kept))
                data.chmod(0o600)
                argv.append(f"data={data}")

            def steps(kind: str, ranges: list[tuple[int, int]]) -> list[str]:
                return [f"{kind}=0x{start:08x},{size}" for start, size in ranges]

            writes = [(start, len(part)) for start, part in kept]
            did = {"erased": pages if "erase" in operations else [],
                   "wrote": writes if "program" in operations else [],
                   "read": reads if operations[-1] != "program" else []}
            for operation in operations:
                if operation != "read":
                    argv.append(f"echo=PLASMA_STAGE_STARTED_{operation}")
                if operation == "erase":
                    argv += steps("erase", pages)
                elif operation == "program":
                    argv += steps("write", writes)
                elif operation == "verify" and "program" not in operations:
                    argv += steps("expect", writes)
                if operation == operations[-1]:
                    argv += steps("read", did["read"])
                else:
                    argv.append(f"echo=PLASMA_STAGE_COMPLETED_{operation}")
            if finalization != NO_RESET:
                argv.append(f"final={finalization}")

            log, rc, safe_off = self._session(site, deadline=deadline, cancel=cancel, argv=argv,
                                              max_duration_s=PROGRAMMING_SESSION_MAX_S, stage_event=emit,
                                              expected_identity=expected_identity)
            timing = self._session_timing.pop(site, None)
            if timing is not None:
                base["timing_ms"] = timing
            chip = _TARGET.search(log)
            if chip:
                base["target"] = {"idcode": chip[1], "flash_size": int(chip[2]) * 1024}
            ran = _PROGRAMMING.findall(log)
            if ran:
                base["flash_write"] = {"pacing_us": int(ran[0][0]), "busy_check": ran[0][1] == "1",
                                       "wait_extra_transfers": sum(int(row[2]) for row in ran)}
            waits = _WAITS.search(log)
            if waits:
                base["flash_waits"] = dict(zip(_WAIT_KEYS, map(int, waits.groups())))
            marks = set(_FINAL_MARK.findall(log))
            final = {"requested": finalization, "observed_target_state": "NOT_OBSERVED",
                     "execution": ("NOT_REQUESTED" if finalization == NO_RESET
                                   else "SUCCEEDED" if marks == {"STARTED", "COMPLETED"}
                                   else "FAILED" if marks == {"STARTED"} else "NOT_EXECUTED")}

            def result(verdict: str, **extra: Any) -> dict[str, Any]:
                if extra.get("failed_step") in operations:
                    emit(extra["failed_step"], "failed")
                return {"result": verdict, **base, "native_rc": rc, "finalization": final,
                        **safe_off.receipt(), **extra}

            seen: dict[str, list[tuple[int, int]]] = {"erased": [], "wrote": [], "read": []}
            for word, start, size in _DID.findall(log):
                seen[word].append((int(start, 16), int(size)))
            open_step = next((op for op in operations if seen[_STEP_OF[op]] != did[_STEP_OF[op]]),
                             operations[-1])
            error = _ERROR.search(log)
            if (rc != 0 or error) and final["execution"] != "FAILED":
                code = error[1] if error else "NATIVE_PROGRAM_FAILED"
                if code == "VERIFY_MISMATCH":
                    open_step = operations[-1]
                    code = "ERASE_NOT_BLANK" if operations == ("erase",) else code
                return result("FAIL", code=code, failed_step=open_step)
            if seen != did:
                return result("FAIL", code=f"{open_step.upper()}_RANGE_NOT_OBSERVED",
                              failed_step=open_step)
            ran_with = {**base.get("flash_write", {}), **base.get("flash_waits", {})}
            must_show = ({"pacing_us", "busy_check"} if did["wrote"] else set()) | (
                set(_WAIT_KEYS) if profile.programming_settings is not None else set())
            if any(ran_with.get(key) != wanted_settings[key] for key in must_show):
                return result("FAIL", code="PROGRAMMING_SETTINGS_NOT_OBSERVED",
                              failed_step="program" if did["wrote"] else operations[0])
            # The program compared already; its files are the independent proof.
            raw = readback.read_bytes()
            if len(raw) != sum(size for _, size in did["read"]):
                return result("FAIL", code="READBACK_LENGTH_MISMATCH", failed_step=operations[-1])
            at = 0
            for start, size in did["read"]:
                observed, at = raw[at:at + size], at + size
                wanted = bytearray(b"\xff" * size if "erase" in operations else observed)
                for first, part in kept:
                    if start <= first < start + size:
                        wanted[first - start:first - start + len(part)] = part
                if observed != wanted:
                    return result("FAIL", failed_step=operations[-1],
                                  code=("ERASE_NOT_BLANK" if operations == ("erase",)
                                        else "VERIFY_MISMATCH"))
            digest = hashlib.sha256(raw).hexdigest()
            if operations == ("read",):
                return result("PASS", read_address=address, read_length=length, bytes_read=length,
                              sha256=digest, data_base64=base64.b64encode(raw).decode("ascii"))
            if plan is not None:
                from plasma_opf import bundle_v3
                proven = bundle_v3.image_plan_steps(plan, operations)
            else:
                every = {"erase": {"erase_address": erase_address, "erase_length": erase_length,
                                   **({"blank_verified": True, "bytes_verified": length,
                                       "readback_sha256": digest}
                                      if operations == ("erase",) else {})},
                         "program": {"write_address": address, "bytes_written": length,
                                     "image_sha256": image.sha256 if image else None},
                         "verify": {"verify_address": address, "bytes_verified": length,
                                    "readback_sha256": digest}}
                proven = {operation: every[operation] for operation in operations}
            emit(operations[-1], "completed")
            done = {"operations": list(operations), "steps": proven, "load_address": address}
            if final["execution"] == "FAILED":
                return result("FAIL", code="FINALIZATION_FAILED", flash_steps_passed=True, **done)
            return result("PASS", **done)
