"""Host-only KL25 parse acceptance on the Unified engine: deterministic negative gates."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "data/ic-support/validate_nxp_kl25_runtime_readiness.py"
SPEC = importlib.util.spec_from_file_location("kl25_runtime_readiness", SCRIPT)
assert SPEC and SPEC.loader
M = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = M
SPEC.loader.exec_module(M)

ENGINE_ID = "0.12.0+dev-5088db4c9154-0123456789abcdef"
COMMIT = "5088db4c9154ca833c6d558381074b33672e127a"
BANK = "PLASMA_KL25_BANK=kl25.pflash:kinetis:0x00000000:0x0:kl25.cpu"


def make_engine(root: Path, engine_id: str = ENGINE_ID) -> tuple[Path, Path]:
    """A fake installed v3 engine plus a pins file naming it (x86_64)."""
    engine = root / "programming-engines/openocd" / engine_id
    binary = engine / "bin/openocd"
    binary.parent.mkdir(parents=True)
    header = bytearray(64)
    header[:4], header[4], header[5] = b"\x7fELF", 2, 1
    struct.pack_into("<H", header, 18, 62)
    binary.write_bytes(bytes(header))
    digest = hashlib.sha256(bytes(header)).hexdigest()
    (engine / "plasma-runtime.json").write_text(json.dumps({
        "schema_version": 3, "role": "plasma-openocd-engine", "engine_id": engine_id,
        "target_arch": "x86_64", "upstream_version": "0.12.0+dev", "upstream_commit": COMMIT,
        "binary": "payload/bin/openocd", "scripts_root": "payload/share/openocd/scripts",
        "binary_sha256": digest, "payload_sha256": "b" * 64, "build_inputs_sha256": "c" * 64,
    }), encoding="utf-8")
    (engine / "share/openocd/scripts").mkdir(parents=True)
    pins = root / "pins.json"
    pins.write_text(json.dumps({"artifacts": {"x86_64": {
        "engine_id": engine_id, "binary_sha256": digest, "payload_sha256": "b" * 64,
        "artifact_sha256": "a" * 64}}}), encoding="utf-8")
    return engine, pins


class Kl25RuntimeReadinessTests(unittest.TestCase):
    def setUp(self):
        self.context = tempfile.TemporaryDirectory()
        self.addCleanup(self.context.cleanup)
        self.root = Path(self.context.name)
        self.engine, self.pins = make_engine(self.root)
        self.binary = self.engine / "bin/openocd"
        self.scripts = self.engine / "share/openocd/scripts"
        lock = json.loads(M.CFG_LOCK.read_text(encoding="utf-8"))
        review = json.loads(M.SOURCE_REVIEW.read_text(encoding="utf-8"))
        for rel in M.SCRIPT_PATHS:
            value = ("# host fixture: " + rel + "\n").encode("utf-8")
            file = self.scripts / rel.removeprefix("tcl/")
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(value)
            lock["target_configs"][rel].update(
                git_blob_sha1=M.git_blob_sha1(value), bytes=len(value),
                sha256=hashlib.sha256(value).hexdigest())
        self.lock = self.root / "lock.json"
        self.lock.write_text(json.dumps(lock), encoding="utf-8")
        self.review = self.root / "review.json"
        self.review.write_text(json.dumps(review), encoding="utf-8")
        for name, value in (("CFG_LOCK", self.lock), ("SOURCE_REVIEW", self.review)):
            patcher = patch.object(M, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.calls: list[list[str]] = []

    def mutate(self, file: Path, fn):
        data = json.loads(file.read_text(encoding="utf-8"))
        fn(data)
        file.write_text(json.dumps(data), encoding="utf-8")

    def fake_runner(self, args, **kwargs):
        self.assertFalse(kwargs.get("shell", False))
        self.assertTrue(kwargs.get("capture_output"))
        self.calls.append(list(args))
        if args[-1] == "--version":
            return subprocess.CompletedProcess(
                args, 0, "", "Open On-Chip Debugger 0.12.0+dev-g5088db4-dirty (x)\n")
        M.validate_argv(args, self.binary, self.scripts)
        if "interface/dummy.cfg" in args:
            return subprocess.CompletedProcess(
                args, 1, "", "Error: Can't change session's transport after the initial selection was made\n")
        return subprocess.CompletedProcess(args, 0, "\n".join([
            "PLASMA_KL25_TRANSPORT=swd", "PLASMA_KL25_TARGETS=kl25.cpu", "PLASMA_KL25_BANKS=1",
            BANK, "PLASMA_KL25_NOINIT_CONFIG_ONLY=1"]) + "\n", "")

    def accept(self, runner=None):
        return M.run_acceptance(self.engine, runner=runner or self.fake_runner, pins=self.pins)

    def test_unified_engine_swd_parse_is_host_only_and_does_not_promote(self):
        data = self.accept()
        self.assertEqual(data["engine"]["engine_id"], ENGINE_ID)
        self.assertEqual(data["engine"]["upstream_commit"], COMMIT)
        self.assertEqual(data["engine"]["artifact_sha256"], "a" * 64)
        self.assertEqual(data["parser_adapter"], "remote_bitbang")
        self.assertEqual(data["parser_transport"], "swd")
        self.assertEqual(data["dummy_jtag_negative_control"], "REFUSED")
        self.assertFalse(data["adapter_initialized"])
        self.assertFalse(data["swd_session_qualified"])
        self.assertFalse(data["real_silicon_observed"])
        self.assertEqual(data["qualification"]["admission"], "BLOCKED")
        self.assertEqual(data["catalog_level"], 1)
        self.assertEqual(set(data["operations"].values()), {"UNKNOWN"})
        self.assertEqual(set(data["script_identity"]), set(M.SCRIPT_PATHS))
        self.assertEqual([c[-1] for c in self.calls[1:]], ["shutdown", "shutdown"])

    def test_installed_cfg_drift_fails_closed(self):
        (self.scripts / "target/klx.cfg").write_text("# replaced Tcl\n", encoding="utf-8")
        with self.assertRaisesRegex(M.Kl25ReadinessError, "Git blob mismatch"):
            self.accept()

    def test_lock_must_bind_this_engine_and_chain_to_review(self):
        self.mutate(self.lock, lambda x: x.update(source_commit="0" * 40))
        with self.assertRaisesRegex(M.Kl25ReadinessError, "not bound"):
            self.accept()
        self.mutate(self.lock, lambda x: x.update(source_commit=COMMIT))
        self.mutate(self.lock, lambda x: x["target_configs"]["tcl/target/kl25.cfg"].update(
            v0_12_0_git_blob_sha1="0" * 40))
        with self.assertRaisesRegex(M.Kl25ReadinessError, "chain"):
            self.accept()

    def test_unpinned_or_tampered_engine_is_rejected(self):
        self.mutate(self.pins, lambda x: x["artifacts"]["x86_64"].update(engine_id="other"))
        with self.assertRaisesRegex(M.Kl25ReadinessError, "pinned formal"):
            self.accept()
        self.binary.write_bytes(self.binary.read_bytes() + b"x")
        with self.assertRaisesRegex(M.Kl25ReadinessError, "differs from its manifest"):
            self.accept()

    def test_dummy_parsing_the_swd_only_cfg_is_not_accepted(self):
        def runner(args, **kwargs):
            if "interface/dummy.cfg" in args:
                return subprocess.CompletedProcess(args, 0, "", "")
            return self.fake_runner(args, **kwargs)
        with self.assertRaisesRegex(M.Kl25ReadinessError, "unexpectedly parsed"):
            self.accept(runner)

    def test_parse_markers_must_match_lock_contract(self):
        def runner(args, **kwargs):
            done = self.fake_runner(args, **kwargs)
            done.stdout = done.stdout.replace("PLASMA_KL25_TRANSPORT=swd", "PLASMA_KL25_TRANSPORT=jtag")
            return done
        with self.assertRaisesRegex(M.Kl25ReadinessError, "parse mismatch"):
            self.accept(runner)

    def test_unqualified_evidence_cannot_be_injected_as_supported(self):
        proof = self.accept()
        cases = [
            lambda x: x.update(software_state="SUPPORTED", catalog_level=2, job_selectable=True),
            lambda x: x.update(execution_authorized=True),
            lambda x: x.update(installed_runtime_attested=True),
            lambda x: x.update(swd_session_qualified=True),
            lambda x: x.update(adapter_initialized=True),
            lambda x: x.update(real_silicon_observed=True),
            lambda x: x.update(parser_adapter="plasma_swd"),
            lambda x: x["operations"].update(PROGRAM="SUPPORTED"),
            lambda x: x.update(missing_gates=[]),
        ]
        for mutate in cases:
            altered = json.loads(json.dumps(proof))
            mutate(altered)
            with self.subTest(mutate=mutate.__code__.co_firstlineno):
                with self.assertRaises(M.Kl25ReadinessError):
                    M.qualification_boundary_claim(altered)

    def test_parser_refuses_any_other_argv(self):
        safe = M.build_safe_argv(self.binary, self.scripts)
        self.assertEqual(safe[3:5], ["-c", "noinit"])
        self.assertIn(f"remote_bitbang host {M.NO_ADAPTER_SOCKET}", safe)
        for bad in (
            safe[:-2] + ["-c", "init", "-c", "shutdown"],
            safe[:-2] + ["-c", "flash erase_address 0 0x400", "-c", "shutdown"],
            [x.replace("remote_bitbang", "plasma_swd") for x in safe],
            [x for x in safe if "remote_bitbang host" not in x],
        ):
            with self.subTest(bad=bad[-4:]):
                with self.assertRaisesRegex(M.Kl25ReadinessError, "unapproved"):
                    M.validate_argv(bad, self.binary, self.scripts)

    def test_binary_version_must_match_manifest(self):
        def bad_runner(args, **kwargs):
            return subprocess.CompletedProcess(args, 0, "Open On-Chip Debugger 0.12.0\n", "")
        with self.assertRaisesRegex(M.Kl25ReadinessError, "banner"):
            self.accept(bad_runner)


if __name__ == "__main__":
    unittest.main()
