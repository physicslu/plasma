"""Host-only admission tests for project-owned Vivado build contracts."""
from __future__ import annotations

import json
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import plasma_vivado_host_build as build


ROOT = Path(__file__).resolve().parents[2]
SHA = "a" * 40


def task(project: str) -> dict:
    return {"execution_path": "path2-cli", "capability": "vivado-host-build",
            "project": project, "toolchain": "2026.1", "board_repo_sha": SHA}


APPROVAL = {"task_id": "path2-work-order", "execution_path": "path2-cli",
            "execution_capability": "vivado-host-build", "pinned_sha": SHA,
            "work_order_sha256": "b" * 64}


class GenericVivadoContracts(unittest.TestCase):
    def test_paired_image_is_bound_to_receipt_source_and_upload_contract(self):
        workflow = (ROOT / ".github/workflows/plasma-engineering-runtime-dispatch.yml").read_text()
        self.assertIn("candidate/pl/build/**/artifacts/system_wrapper.bin", workflow)
        self.assertIn("candidate/pl/build/**/artifacts/plasma-image-manifest.json", workflow)
        with tempfile.TemporaryDirectory() as temporary:
            build_dir = Path(temporary) / "vivado-build"
            artifacts = build_dir / "artifacts"
            artifacts.mkdir(parents=True)
            firmware = artifacts / "system_wrapper.bin"
            manifest_path = artifacts / "plasma-image-manifest.json"
            firmware.write_bytes(b"host-only-firmware")
            bin_sha = hashlib.sha256(firmware.read_bytes()).hexdigest()
            image_id = "z2-swd-opp-v1-" + SHA[:12]
            manifest = {"firmware_name": firmware.name,
                        "firmware_sha256": bin_sha, "image_id": image_id}

            def write_manifest():
                manifest_path.write_text(json.dumps(manifest))
                return hashlib.sha256(manifest_path.read_bytes()).hexdigest()

            receipt = {"source_sha": SHA, "bin_sha256": bin_sha,
                       "manifest_sha256": write_manifest(),
                       "manifest_path": str(manifest_path), "image_id": image_id}
            build.verify_paired_image_outputs(build_dir, receipt, SHA)
            for changed, error in (
                    ({"source_sha": "b" * 40}, "SOURCE_OR_MANIFEST_MISMATCH"),
                    ({"bin_sha256": "0" * 64}, "SHA_MISMATCH"),
                    ({"manifest_sha256": "0" * 64}, "SHA_MISMATCH"),
                    ({"manifest_path": str(build_dir / "other.json")}, "FILES_MISSING_OR_UNSAFE"),
                    ({"image_id": "other"}, "SOURCE_OR_MANIFEST_MISMATCH")):
                with self.subTest(changed=changed), self.assertRaisesRegex(
                        build.BuildDenied, error):
                    build.verify_paired_image_outputs(build_dir, {**receipt, **changed}, SHA)
            # A unique on-device firmware name is bound by SHA, not filename.
            manifest["firmware_name"] = "plasma-swd-opp-" + SHA[:12] + ".bin"
            receipt["manifest_sha256"] = write_manifest()
            build.verify_paired_image_outputs(build_dir, receipt, SHA)
            for unsafe in ("../escape.bin", "image.bit", "a b.bin", ""):
                manifest["firmware_name"] = unsafe
                receipt["manifest_sha256"] = write_manifest()
                with self.subTest(unsafe=unsafe), self.assertRaisesRegex(
                        build.BuildDenied, "SOURCE_OR_MANIFEST_MISMATCH"):
                    build.verify_paired_image_outputs(build_dir, receipt, SHA)
            manifest["firmware_name"] = firmware.name
            manifest["firmware_sha256"] = "0" * 64
            receipt["manifest_sha256"] = write_manifest()
            with self.assertRaisesRegex(build.BuildDenied, "SOURCE_OR_MANIFEST_MISMATCH"):
                build.verify_paired_image_outputs(build_dir, receipt, SHA)
            manifest["firmware_sha256"] = bin_sha
            receipt["manifest_sha256"] = write_manifest()
            firmware.unlink()
            with self.assertRaisesRegex(build.BuildDenied, "FILES_MISSING_OR_UNSAFE"):
                build.verify_paired_image_outputs(build_dir, receipt, SHA)
            firmware.write_bytes(b"host-only-firmware")
            manifest_path.unlink()
            with self.assertRaisesRegex(build.BuildDenied, "FILES_MISSING_OR_UNSAFE"):
                build.verify_paired_image_outputs(build_dir, receipt, SHA)

    def test_two_projects_supply_the_same_interface(self):
        for name, expected in (("z2-identity", "z2_identity"),
                               ("z2-control-waveform", "z2_control_waveform")):
            with self.subTest(project=name):
                plan = build.generic_project_contract(
                    task("pl/projects/" + name), workspace=ROOT,
                    approval=APPROVAL)
                self.assertEqual(plan["vivado_project"], expected)
                self.assertEqual(plan["success_marker"], "BITSTREAM_BUILD_PASS")
                self.assertTrue(plan["prepare_artifact"])

    def test_independent_swd_uses_generic_project_contract_without_deploy(self):
        plan = build.generic_project_contract(
            task("pl/projects/z2-swd-independent"), workspace=ROOT,
            approval=APPROVAL)
        self.assertEqual(plan["vivado_project"], "z2_swd_independent")
        self.assertEqual(plan["build_env"], "PLASMA_SWD_BUILD")
        self.assertEqual(plan["success_marker"],
                         "OPP_COMMON_SWD5_HOST_BUILD_EVIDENCE_READY_REVIEW_REQUIRED")
        self.assertEqual(set(plan["reports"]), {
            "timing_summary.rpt", "drc.rpt", "methodology.rpt",
            "utilization.rpt", "check_timing.rpt", "datasheet_io.rpt",
            "io_pad_configuration.rpt"})
        self.assertFalse(plan["prepare_artifact"])

    def test_swd_without_reviewed_generic_contract_is_denied(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "pl/projects/z2-swd-independent"
            project.mkdir(parents=True)
            source = ROOT / "pl/projects/z2-swd-independent"
            for name in ("create_project.tcl", "create_block_design.tcl",
                         "build_bitstream.tcl", "verify_hwh.py"):
                (project / name).write_bytes((source / name).read_bytes())
            with self.assertRaises(build.BuildDenied):
                build.generic_project_contract(
                    task("pl/projects/z2-swd-independent"), workspace=root,
                    approval=APPROVAL)

    def test_retired_f1b_project_has_no_build_contract(self):
        with self.assertRaises(build.BuildDenied):
            build.generic_project_contract(
                task("pl/projects/z2-fixed-unified-site1"),
                workspace=ROOT, approval=APPROVAL)

    def test_bad_or_missing_contract_stops_before_build(self):
        for project in ("pl/projects/does-not-exist", "../other"):
            with self.subTest(project=project), self.assertRaises(build.BuildDenied):
                build.generic_project_contract(task(project), workspace=ROOT,
                                               approval=APPROVAL)

    def test_duplicate_json_key_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "pl/projects/example"
            project.mkdir(parents=True)
            source = ROOT / "pl/projects/z2-identity"
            for name in ("create_project.tcl", "create_block_design.tcl",
                         "build_bitstream.tcl", "verify_hwh.py", "artifact.py"):
                (project / name).write_bytes((source / name).read_bytes())
            contract = json.loads((source / "host-build.json").read_text())
            text = json.dumps(contract).replace('"schema":',
                                                '"schema": "duplicate", "schema":', 1)
            (project / "host-build.json").write_text(text)
            with self.assertRaisesRegex(build.BuildDenied,
                                        "BUILD_GENERIC_CONTRACT_DUPLICATE"):
                build.generic_project_contract(task("pl/projects/example"),
                                               workspace=root, approval=APPROVAL)

    def test_hardware_command_in_project_tcl_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "pl/projects/example"
            project.mkdir(parents=True)
            source = ROOT / "pl/projects/z2-identity"
            for name in ("host-build.json", "create_project.tcl",
                         "create_block_design.tcl", "build_bitstream.tcl",
                         "verify_hwh.py", "artifact.py"):
                (project / name).write_bytes((source / name).read_bytes())
            with (project / "create_project.tcl").open("a") as stream:
                stream.write("\nprogram_hw_devices [current_hw_device]\n")
            with self.assertRaisesRegex(build.BuildDenied,
                                        "BUILD_GENERIC_TCL_DENIED"):
                build.generic_project_contract(task("pl/projects/example"),
                                               workspace=root, approval=APPROVAL)

    def test_dynamic_work_order_selects_generic_runner(self):
        for project in ("z2-identity", "z2-control-waveform"):
            with self.subTest(project=project), patch.object(
                    build, "run_generic", return_value={"status": "observed"}) as runner:
                result = build.run(task("pl/projects/" + project),
                                   workspace=ROOT, approval=APPROVAL)
                self.assertEqual(result["status"], "observed")
                runner.assert_called_once()

    def test_fixed_path2_task_ids_cannot_reenter_legacy_engine(self):
        for obsolete in ("fixed-site1-vivado-host-build", "z2-path2-build"):
            with self.subTest(obsolete=obsolete), patch.object(
                    build, "run_generic") as generic:
                with self.assertRaisesRegex(build.BuildDenied,
                                            "BUILD_LEGACY_PATH_RETIRED"):
                    build.run(task("pl/projects/z2-identity"),
                              workspace=ROOT,
                              approval={**APPROVAL, "task_id": obsolete})
                generic.assert_not_called()

    def test_runtime_requires_dispatcher_source_binding_before_tool_access(self):
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(build.BuildDenied,
                                        "BUILD_GENERIC_SOURCE_BINDING_DENIED"):
                build.run_generic(task("pl/projects/z2-identity"),
                                  workspace=ROOT, approval=APPROVAL,
                                  evidence_dir=Path(temporary),
                                  executor=lambda *_a, **_kw: self.fail("tool launched"))


    def test_host_cache_contract_preserves_source_bound_image_and_receipt(self):
        identity = {"schema": "plasma.pl-host-component.v1",
                    "project": "pl/projects/z2-swd-independent",
                    "source_sha": SHA, "closure_sha256": "c"*64, "build_inputs_sha256": "d"*64}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            result = build.check_host_component_candidate(
                expected={**identity, "source_sha": "b"*40}, producer=identity, receipt={}, build_dir=root)
            self.assertEqual(result["reason"], "SOURCE_BOUND_PL_IMAGE")
            result = build.check_host_component_candidate(
                expected={**identity, "build_inputs_sha256": "e"*64}, producer=identity,
                receipt={}, build_dir=root)
            self.assertEqual(result["reason"], "BUILD_INPUT_IDENTITY_CHANGED")
            stem = "z2_swd_independent"
            bit = root / "project" / (stem + ".runs/impl_1/system_wrapper.bit")
            hwh = root / "project" / (stem + ".gen/sources_1/bd/system/hw_handoff/system.hwh")
            reports = root / "reports"
            reports.mkdir()
            def write(path, content):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
                return hashlib.sha256(content).hexdigest()
            receipt = {"status": "HOST_BUILD_EVIDENCE_READY_REVIEW_REQUIRED",
                       "execution_path": "path2-cli", "execution_capability": "vivado-host-build",
                       "project": identity["project"], "source_sha": SHA,
                       "physical_load": "NOT_RUN", "z2_hil": "NOT_RUN",
                       "bit_sha256": write(bit, b"synthetic bit bytes"),
                       "hwh_sha256": write(hwh, b"synthetic hwh bytes"),
                       "report_sha256": {name: write(reports / name, b"synthetic report")
                                         for name in build.GENERIC_REPORTS},
                       "vivado_stdout_sha256": write(root / "vivado-stdout.log", b"fixture only"),
                       "vivado_stderr_sha256": write(root / "vivado-stderr.log", b"")}
            result = build.check_host_component_candidate(expected=identity, producer=identity,
                                                           receipt=receipt, build_dir=root)
            self.assertEqual(result["status"], "HOST_BYTES_MATCH_REVIEW_REQUIRED")
            self.assertEqual(result["physical_load"], "NOT_RUN")
            bit.write_bytes(b"corrupt")
            with self.assertRaisesRegex(build.BuildDenied, "BUILD_CACHE_ARTIFACT_MISMATCH"):
                build.check_host_component_candidate(expected=identity, producer=identity,
                                                     receipt=receipt, build_dir=root)
            with self.assertRaisesRegex(build.BuildDenied, "BUILD_CACHE_RECEIPT_IDENTITY_MISMATCH"):
                build.check_host_component_candidate(expected=identity, producer=identity,
                    receipt={**receipt, "source_sha": "b"*40}, build_dir=root)

    def test_host_cache_inventory_requires_full_observed_toolchain(self):
        with patch.object(build, "authenticate_host_inputs",
                          return_value={"pinned_sha": SHA, "files_sha256": {"pl/fixture": "f"*64}}):
            with self.assertRaisesRegex(build.BuildDenied, "BUILD_CACHE_TOOLCHAIN_IDENTITY_MISSING"):
                build.host_component_input_identity(task("pl/projects/z2-swd-independent"),
                    workspace=ROOT, approval=APPROVAL, observed_toolchain={"vivado_version": "2026.1"})


if __name__ == "__main__":
    unittest.main()
