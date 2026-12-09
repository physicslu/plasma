#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import importlib.util
import json
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = ROOT / "data/ic-support/validate_stm32f103_openocd_real_binary.py"
WORKFLOW = ROOT / ".github/workflows/openocd-route-qualification.yml"
spec = importlib.util.spec_from_file_location("stm32f103_openocd_real_binary", MODULE_PATH)
assert spec and spec.loader
acceptance = importlib.util.module_from_spec(spec)
spec.loader.exec_module(acceptance)


def _marker_output(*, size: int = 65536, driver: str = "stm32f1x") -> str:
    return "\n".join(
        [
            "PLASMA_FLASH_NAME=stm32f1x.flash",
            f"PLASMA_FLASH_DRIVER={driver}",
            "PLASMA_FLASH_BASE=134217728",
            f"PLASMA_FLASH_SIZE={size}",
            "PLASMA_FLASH_TARGET=stm32f1x.cpu",
            "PLASMA_CONFIG_ONLY_NOINIT=1",
        ]
    )


class STM32F103RealOpenOCDSoftwareAcceptanceTests(unittest.TestCase):
    def test_contract_preserves_exact_c8_identity_and_closed_hardware_gate(self) -> None:
        contract = acceptance.load_contract()
        self.assertEqual(contract["icpn"], "STM32F103C8T6")
        self.assertEqual(contract["flash_start"], 0x08000000)
        self.assertEqual(contract["flash_size_bytes"], 64 * 1024)
        self.assertEqual(contract["interface_config"], "interface/dummy.cfg")
        self.assertEqual(contract["target_config"], "target/stm32f1x.cfg")
        self.assertEqual(contract["upstream_commit"], "5088db4c9154ca833c6d558381074b33672e127a")
        self.assertRegex(contract["target_config_git_blob"], r"^[0-9a-f]{40}$")
        self.assertNotIn("openocd_version", contract)
        self.assertFalse(contract["hardware_runtime_ready"])

    def test_argv_is_noinit_config_only_and_uses_exact_c8_flash_size(self) -> None:
        contract = acceptance.load_contract()
        argv = acceptance.build_openocd_argv(
            openocd=Path("/opt/test/openocd"),
            scripts_root=Path("/opt/test/scripts"),
            contract=contract,
        )
        commands = [argv[i + 1] for i, value in enumerate(argv[:-1]) if value == "-c"]
        files = [argv[i + 1] for i, value in enumerate(argv[:-1]) if value == "-f"]

        self.assertEqual(commands[0], "noinit")
        self.assertEqual(commands[-1], "shutdown")
        self.assertIn("transport select jtag", commands)
        self.assertIn("set FLASH_SIZE 0x10000", commands)
        self.assertIn("interface/dummy.cfg", files)
        self.assertIn("target/stm32f1x.cfg", files)
        self.assertFalse(any("board/" in value for value in files))
        self.assertFalse(any("blue_pill" in value.lower() for value in argv))

        forbidden_exact = {"init", "reset", "halt", "resume"}
        self.assertTrue(forbidden_exact.isdisjoint(command.strip().lower() for command in commands))

    def test_safe_argv_rejects_hardware_init(self) -> None:
        contract = acceptance.load_contract()
        argv = acceptance.build_openocd_argv(
            openocd=Path("/opt/test/openocd"),
            scripts_root=Path("/opt/test/scripts"),
            contract=contract,
        )
        shutdown_index = len(argv) - 1
        mutated = argv[:shutdown_index - 1] + ["-c", "init"] + argv[shutdown_index - 1 :]
        with self.assertRaises(acceptance.OpenOCDSoftwareAcceptanceError):
            acceptance.validate_safe_argv(mutated)

    def test_safe_argv_rejects_blue_pill_board_config(self) -> None:
        contract = acceptance.load_contract()
        argv = acceptance.build_openocd_argv(
            openocd=Path("/opt/test/openocd"),
            scripts_root=Path("/opt/test/scripts"),
            contract=contract,
        )
        target_index = argv.index("target/stm32f1x.cfg")
        mutated = list(argv)
        mutated[target_index] = "board/stm32f103c8_blue_pill.cfg"
        with self.assertRaises(acceptance.OpenOCDSoftwareAcceptanceError):
            acceptance.validate_safe_argv(mutated)

    def test_marker_validation_accepts_real_stm32f1_driver_registration(self) -> None:
        contract = acceptance.load_contract()
        observed = acceptance.validate_markers(_marker_output(), contract)
        self.assertEqual(observed["flash_driver"], "stm32f1x")
        self.assertEqual(observed["flash_size_bytes"], 64 * 1024)

    def test_marker_validation_rejects_blue_pill_128k_override(self) -> None:
        contract = acceptance.load_contract()
        with self.assertRaises(acceptance.OpenOCDSoftwareAcceptanceError):
            acceptance.validate_markers(_marker_output(size=128 * 1024), contract)

    def test_marker_validation_rejects_wrong_flash_driver(self) -> None:
        contract = acceptance.load_contract()
        with self.assertRaises(acceptance.OpenOCDSoftwareAcceptanceError):
            acceptance.validate_markers(_marker_output(driver="not-stm32f1x"), contract)

    def test_ci_runs_real_binary_acceptance_on_production_armv7(self) -> None:
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("architecture: [armv7l]", workflow)
        self.assertNotIn("architecture: [x86_64, armv7l]", workflow)
        self.assertIn("check-pin", workflow)
        self.assertIn("catalog/tools/openocd-route-qualification.py --engine-root", workflow)
        self.assertIn("needs.route-plan.outputs.required", workflow)
        planner = (ROOT / "catalog/tools/openocd-route-qualification.py").read_text(encoding="utf-8")
        self.assertIn('"validate_stm32f103_openocd_real_binary.py"', planner)
        self.assertIn('"validate_nxp_kl25_runtime_readiness.py"', planner)
        self.assertIn('"--engine-root"', planner)
        consumer = (ROOT / ".github/workflows/ic-support-validation.yml").read_text(encoding="utf-8")
        self.assertNotIn("  unified-engine-software-qualification:", consumer)
        self.assertIn('"release/plasma-openocd-engine-artifacts.json"', workflow)

    def test_acceptance_evidence_keeps_process_and_hardware_boundaries_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine_id = "0.12.0+dev-5088db4c9154-0123456789abcdef"
            root = Path(tmp) / engine_id
            binary = root / "bin" / "openocd"
            scripts = root / "share" / "openocd" / "scripts"
            dummy = scripts / "interface" / "dummy.cfg"
            target = scripts / "target" / "stm32f1x.cfg"
            binary.parent.mkdir(parents=True)
            dummy.parent.mkdir(parents=True)
            target.parent.mkdir(parents=True)
            header = bytearray(64)
            header[:4], header[4], header[5] = b"\x7fELF", 2, 1
            struct.pack_into("<H", header, 18, 62)
            binary.write_bytes(bytes(header))
            digest = hashlib.sha256(bytes(header)).hexdigest()
            (root / "plasma-runtime.json").write_text(json.dumps({
                "schema_version": 3, "role": "plasma-openocd-engine", "engine_id": engine_id,
                "target_arch": "x86_64", "upstream_version": "0.12.0+dev",
                "upstream_commit": "5088db4c9154ca833c6d558381074b33672e127a",
                "binary": "payload/bin/openocd", "scripts_root": "payload/share/openocd/scripts",
                "binary_sha256": digest, "payload_sha256": "b" * 64}), encoding="utf-8")
            pins = Path(tmp) / "pins.json"
            pins.write_text(json.dumps({"artifacts": {"x86_64": {
                "engine_id": engine_id, "binary_sha256": digest, "payload_sha256": "b" * 64,
                "artifact_sha256": "a" * 64}}}), encoding="utf-8")
            dummy.write_text("# Dummy interface\nadapter driver dummy\n", encoding="utf-8")
            target.write_text(
                "\n".join(
                    [
                        "if { [info exists FLASH_SIZE] } {",
                        "    set _FLASH_SIZE $FLASH_SIZE",
                        "}",
                        "flash bank $_FLASHNAME stm32f1x 0x08000000 $_FLASH_SIZE 0 0 $_TARGETNAME",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            calls: list[list[str]] = []

            def runner(argv, **_kwargs):
                calls.append(list(argv))
                if "--version" in argv:
                    return subprocess.CompletedProcess(
                        argv,
                        0,
                        stdout="Open On-Chip Debugger 0.12.0+dev-g5088db4-dirty (x)\n",
                        stderr="",
                    )
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=_marker_output() + "\n",
                    stderr="",
                )

            unlocked = {**acceptance.load_contract()}
            real_target = target.read_bytes()
            original = acceptance.load_contract
            acceptance.load_contract = lambda: {
                **unlocked, "target_config_git_blob": acceptance.git_blob_sha1(real_target)}
            try:
                evidence = acceptance.run_acceptance(engine_root=root, runner=runner, pins=pins)
                target.write_bytes(real_target + b"# drift\n")
                with self.assertRaisesRegex(acceptance.OpenOCDSoftwareAcceptanceError, "source lock"):
                    acceptance.run_acceptance(engine_root=root, runner=runner, pins=pins)
                target.write_bytes(real_target)
                bad = json.loads(pins.read_text())
                bad["artifacts"]["x86_64"]["binary_sha256"] = "0" * 64
                pins.write_text(json.dumps(bad))
                with self.assertRaisesRegex(acceptance.OpenOCDSoftwareAcceptanceError, "pinned formal"):
                    acceptance.run_acceptance(engine_root=root, runner=runner, pins=pins)
            finally:
                acceptance.load_contract = original

        self.assertEqual(len(calls), 2)
        self.assertEqual(evidence["result"], "PASS")
        self.assertEqual(evidence["engine"]["engine_id"], engine_id)
        self.assertEqual(evidence["engine"]["artifact_sha256"], "a" * 64)
        self.assertEqual(evidence["scope"], "real_openocd_configuration_parse_only_noinit")
        self.assertEqual(evidence["flash_driver"], "stm32f1x")
        self.assertEqual(evidence["flash_size_bytes"], 64 * 1024)
        self.assertTrue(evidence["automatic_init_disabled"])
        self.assertFalse(evidence["board_config_loaded"])
        self.assertFalse(evidence["adapter_initialization_requested"])
        self.assertFalse(evidence["target_examination_requested"])
        self.assertFalse(evidence["flash_operation_requested"])
        self.assertFalse(evidence["hardware_runtime_ready"])
        self.assertFalse(evidence["physical_programming_qualified"])


if __name__ == "__main__":
    unittest.main()
