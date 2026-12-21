#!/usr/bin/env python3
"""Host-only adversarial tests for trusted CI artifact handoff."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock
import zipfile

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "plasma_trusted_z2_ci_artifact", ROOT / "scripts/plasma_trusted_z2_ci_artifact.py")
assert spec and spec.loader
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
spec.loader.exec_module(mod)

SOURCE = "e949d1bcbf0941eb034c76e842bd90cc943152dc"
RUN_ID = 42064496761
ARTIFACT_NAME = "plasma-z2-ps-kit-0.2.1-e949d1bcbf09"


def fixtures():
    run = {
        "id": RUN_ID, "status": "completed", "conclusion": "success",
        "event": "push", "head_branch": "main", "head_sha": SOURCE,
        "path": ".github/workflows/z2-ps-release.yml",
        "repository": {"full_name": "physicslu/plasma", "id": 1007530655},
        "head_repository": {"full_name": "physicslu/plasma"},
    }
    artifact = {
        "id": 13433061529, "name": ARTIFACT_NAME, "expired": False,
        "size_in_bytes": 118163764,
        "digest": "sha256:" + "a" * 64,
        "workflow_run": {
            "id": RUN_ID, "head_sha": SOURCE, "head_branch": "main",
            "repository_id": 1007530655,
        },
    }
    return run, {"total_count": 1, "artifacts": [artifact]}


class MetadataTests(unittest.TestCase):
    def test_admit_source_pinned_successful_main_run(self):
        run, listing = fixtures()
        record = mod.admit(run, listing, source_sha=SOURCE, run_id=RUN_ID)
        self.assertEqual(record["artifact_id"], 13433061529)
        self.assertEqual(record["source_sha"], SOURCE)
        self.assertEqual(record["zip_sha256"], "a" * 64)

    def test_fail_closed_for_untrusted_metadata(self):
        for key, value in (
            ("conclusion", "failure"), ("status", "in_progress"),
            ("event", "pull_request"), ("head_branch", "agent/branch"),
            ("head_sha", "0" * 40), ("path", ".github/workflows/other.yml"),
            ("id", RUN_ID + 1),
        ):
            run, listing = fixtures()
            run[key] = value
            with self.subTest(field=key), self.assertRaises(mod.ArtifactDenied):
                mod.admit(run, listing, source_sha=SOURCE, run_id=RUN_ID)
        for key, value in (
            ("expired", True), ("digest", "sha256:" + "0" * 63),
            ("size_in_bytes", 0), ("name", "arbitrary.zip"),
            ("id", 0),
        ):
            run, listing = fixtures()
            listing["artifacts"][0][key] = value
            with self.subTest(field=key), self.assertRaises(mod.ArtifactDenied):
                mod.admit(run, listing, source_sha=SOURCE, run_id=RUN_ID)
        for key, value in (
            ("head_sha", "0" * 40), ("repository_id", 1),
            ("id", RUN_ID + 1), ("head_branch", "feature"),
        ):
            run, listing = fixtures()
            listing["artifacts"][0]["workflow_run"][key] = value
            with self.subTest(producer=key), self.assertRaises(mod.ArtifactDenied):
                mod.admit(run, listing, source_sha=SOURCE, run_id=RUN_ID)

    def test_missing_ambiguous_or_paginated_artifacts(self):
        run, listing = fixtures()
        listing["artifacts"].append(dict(listing["artifacts"][0]))
        listing["total_count"] = 2
        with self.assertRaisesRegex(mod.ArtifactDenied, "KIT_ARTIFACT_NOT_UNIQUE"):
            mod.admit(run, listing, source_sha=SOURCE, run_id=RUN_ID)
        listing["artifacts"].pop()
        with self.assertRaisesRegex(mod.ArtifactDenied, "ARTIFACT_LIST_INCOMPLETE"):
            mod.admit(run, listing, source_sha=SOURCE, run_id=RUN_ID)

    def test_bad_source_and_run_type(self):
        run, listing = fixtures()
        for source, run_id in ((SOURCE[:12], RUN_ID), (SOURCE, True), (SOURCE, 0)):
            with self.subTest(source=source, run_id=run_id), self.assertRaises(mod.ArtifactDenied):
                mod.admit(run, listing, source_sha=source, run_id=run_id)


class CandidateBuildInputTests(unittest.TestCase):
    head = "1" * 40
    base = "2" * 40
    build = "3" * 40

    def records(self):
        repo = {"full_name": mod.REPOSITORY}
        return {
            "number": 42, "state": "open", "merged": False,
            "head": {"sha": self.head, "repo": dict(repo)},
            "base": {"sha": self.base, "ref": "main", "repo": dict(repo)},
            "merge_commit_sha": self.build,
        }, {"sha": self.build, "parents": [{"sha": self.base}, {"sha": self.head}]}

    def check(self, pr, commit, *, build=None):
        return mod.verify_candidate_build_input(
            pr, commit, pr_number=42, head_sha=self.head,
            base_sha=self.base, build_sha=build or self.build)

    def test_input_matches_ordered_merge_parents_or_exact_head(self):
        pr, commit = self.records()
        self.assertIsNone(self.check(pr, commit))
        self.assertIsNone(self.check(pr, {"sha": self.head}, build=self.head))

    def test_stale_fork_or_noncanonical_pr_is_rejected(self):
        for ref, field, value, reason in (
            ("head", "sha", "4" * 40, "CANDIDATE_LIVE_REF_MISMATCH"),
            ("base", "sha", "4" * 40, "CANDIDATE_LIVE_REF_MISMATCH"),
            ("base", "ref", "preview", "CANDIDATE_LIVE_REF_MISMATCH"),
            ("head", "repo", {"full_name": "other/plasma"}, "CANDIDATE_REPOSITORY_DENIED"),
            ("base", "repo", None, "CANDIDATE_REPOSITORY_DENIED"),
        ):
            pr, commit = self.records()
            pr[ref][field] = value
            with self.subTest(ref=ref, field=field), self.assertRaisesRegex(mod.ArtifactDenied, reason):
                self.check(pr, commit)
        for key, value in (("number", 43), ("state", "closed"), ("merged", True)):
            pr, commit = self.records()
            pr[key] = value
            with self.subTest(key=key), self.assertRaisesRegex(mod.ArtifactDenied, "CANDIDATE_PR_DENIED"):
                self.check(pr, commit)

    def test_wrong_build_or_merge_parent_is_rejected(self):
        pr, commit = self.records()
        with self.assertRaisesRegex(mod.ArtifactDenied, "CANDIDATE_BUILD_SHA_MISMATCH"):
            self.check(pr, {**commit, "sha": "4" * 40})
        for parents in ([], commit["parents"][::-1], [{"sha": self.base}, None],
                        [{"sha": self.base}, {"sha": "4" * 40}]):
            with self.subTest(parents=parents), self.assertRaisesRegex(
                mod.ArtifactDenied, "CANDIDATE_MERGE_PARENTS_MISMATCH"
            ):
                self.check(pr, {**commit, "parents": parents})
        with self.assertRaisesRegex(mod.ArtifactDenied, "CANDIDATE_MERGE_PARENTS_MISMATCH"):
            self.check({**pr, "merge_commit_sha": None}, commit)

    def test_verified_build_input_does_not_admit_pr_artifact(self):
        self.check(*self.records())
        run, listing = fixtures()
        run.update(event="pull_request", head_branch="agent/candidate", head_sha=self.head)
        with self.assertRaisesRegex(mod.ArtifactDenied, "RUN_PROVENANCE_DENIED"):
            mod.admit(run, listing, source_sha=self.head, run_id=RUN_ID)


class CandidateDeliveryBindingTests(unittest.TestCase):
    def records(self):
        identities = CandidateBuildInputTests()
        pr, commit = identities.records()
        owner = {
            "repository": mod.REPOSITORY, "target_ppu": "test-ppu", "pr_number": 42,
            "head_sha": identities.head, "base_sha": identities.base, "build_sha": identities.build,
            "run_id": RUN_ID, "artifact_id": 13433061529, "zip_sha256": "a" * 64,
        }
        acceptance = {**owner, "result": "PASS", "kit_sha256": "b" * 64}
        kit = {
            "repository": mod.REPOSITORY, "status": "TRUSTED_CI_ARTIFACT_VERIFIED",
            "source_sha": identities.build, "run_id": owner["run_id"],
            "artifact_id": owner["artifact_id"], "zip_sha256": "a" * 64,
            "kit_sha256": "b" * 64,
        }
        return dict(owner=owner, acceptance=acceptance, kit=kit, pr=pr,
                    commit=commit, target_ppu="test-ppu")

    def test_matching_delivery_binding(self):
        self.assertIsNone(mod.verify_candidate_delivery_binding(**self.records()))

    def test_missing_independent_acceptance_or_wrong_target_is_denied(self):
        for source, key, value, reason in (
            ("acceptance", "result", "FAIL", "CANDIDATE_ACCEPTANCE_REQUIRED"),
            ("acceptance", "target_ppu", "other-ppu", "CANDIDATE_TARGET_DENIED"),
            ("owner", "target_ppu", None, "CANDIDATE_TARGET_DENIED"),
            ("kit", "status", "TRUSTED_CI_ARTIFACT_ADMITTED", "CANDIDATE_ACCEPTANCE_REQUIRED"),
        ):
            args = self.records()
            args[source][key] = value
            with self.subTest(source=source, key=key), self.assertRaisesRegex(mod.ArtifactDenied, reason):
                mod.verify_candidate_delivery_binding(**args)
        with self.assertRaisesRegex(mod.ArtifactDenied, "CANDIDATE_TARGET_DENIED"):
            mod.verify_candidate_delivery_binding(**{**self.records(), "target_ppu": "other-ppu"})

    def test_proof_and_kit_cannot_drift_from_owner_request(self):
        for source, key, value, reason in (
            ("acceptance", "artifact_id", 1, "CANDIDATE_ACCEPTANCE_BINDING_MISMATCH"),
            ("acceptance", "run_id", True, "CANDIDATE_ACCEPTANCE_BINDING_MISMATCH"),
            ("acceptance", "zip_sha256", "c" * 64, "CANDIDATE_ACCEPTANCE_BINDING_MISMATCH"),
            ("kit", "run_id", 1, "CANDIDATE_KIT_BINDING_MISMATCH"),
            ("kit", "kit_sha256", "c" * 64, "CANDIDATE_KIT_BINDING_MISMATCH"),
            ("kit", "zip_sha256", "c" * 64, "CANDIDATE_KIT_BINDING_MISMATCH"),
            ("kit", "source_sha", "4" * 40, "CANDIDATE_KIT_BINDING_MISMATCH"),
        ):
            args = self.records()
            args[source][key] = value
            with self.subTest(source=source, key=key), self.assertRaisesRegex(mod.ArtifactDenied, reason):
                mod.verify_candidate_delivery_binding(**args)

    def test_live_head_must_still_match_after_kit_verification(self):
        args = self.records()
        args["pr"]["head"]["sha"] = "4" * 40
        with self.assertRaisesRegex(mod.ArtifactDenied, "CANDIDATE_LIVE_REF_MISMATCH"):
            mod.verify_candidate_delivery_binding(**args)


class PayloadTests(unittest.TestCase):
    @staticmethod
    def create_zip(path: Path, *, content: bytes = b"test kit payload",
                   sidecar: bytes | None = None, extra: bool = False,
                   symlink: bool = False):
        name = ARTIFACT_NAME + ".tar.gz"
        if sidecar is None:
            sidecar = f"{hashlib.sha256(content).hexdigest()}  {name}\n".encode()
        with zipfile.ZipFile(path, "w") as archive:
            if symlink:
                info = zipfile.ZipInfo(name)
                info.create_system = 3
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                archive.writestr(info, content)
            else:
                archive.writestr(name, content)
            archive.writestr(name + ".sha256", sidecar)
            if extra:
                archive.writestr("../outside", b"unsafe")

    @staticmethod
    def admission(path: Path):
        run, listing = fixtures()
        listing["artifacts"][0]["digest"] = "sha256:" + mod.sha256(path)
        return mod.admit(run, listing, source_sha=SOURCE, run_id=RUN_ID)

    def test_verified_zip_only_passes_expected_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            zip_path = base / "artifact.zip"
            self.create_zip(zip_path)
            admission = self.admission(zip_path)
            with mock.patch.object(mod, "verify_kit_source") as check:
                record = mod.verify_download(zip_path, admission, base / "verified",
                                             helper=base / "fake.py")
            check.assert_called_once()
            self.assertEqual(record["status"], "TRUSTED_CI_ARTIFACT_VERIFIED")
            self.assertEqual(record["kit_sha256"], hashlib.sha256(b"test kit payload").hexdigest())
            self.assertTrue(Path(record["kit_path"]).is_file())
            self.assertTrue(Path(record["sidecar_path"]).is_file())

    def test_tampered_zip_fails_even_if_sidecar_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            path = base / "artifact.zip"
            self.create_zip(path)
            admission = self.admission(path)
            self.create_zip(path, content=b"modified")
            with self.assertRaisesRegex(mod.ArtifactDenied, "ARTIFACT_ZIP_SHA256_MISMATCH"):
                mod.verify_download(path, admission, base / "verified",
                                    helper=base / "fake.py")
            self.assertFalse((base / "verified").exists())

    def test_missing_sidecar_extra_path_symlink_and_wrong_digest_fail(self):
        for variation in ("bad-sidecar", "extra-path", "symlink", "missing-sidecar"):
            with self.subTest(variation=variation), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                zip_path = base / "artifact.zip"
                if variation == "missing-sidecar":
                    with zipfile.ZipFile(zip_path, "w") as archive:
                        archive.writestr(ARTIFACT_NAME + ".tar.gz", b"test")
                else:
                    self.create_zip(
                        zip_path,
                        sidecar=b"0" * 64 + b"  wrong.tar.gz\n"
                        if variation == "bad-sidecar" else None,
                        extra=variation == "extra-path",
                        symlink=variation == "symlink")
                admission = self.admission(zip_path)
                with self.assertRaises(mod.ArtifactDenied):
                    mod.verify_download(zip_path, admission, base / "verified",
                                        helper=base / "fake.py")

    def test_forged_admission_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            zip_path = base / "artifact.zip"
            self.create_zip(zip_path)
            receipt = self.admission(zip_path)
            receipt["artifact_name"] = "arbitrary"
            with self.assertRaisesRegex(mod.ArtifactDenied, "ARTIFACT_ADMISSION_INVALID"):
                mod.verify_download(zip_path, receipt, base / "verified",
                                    helper=base / "fake.py")


    def test_nested_ppu_manifest_binds_full_source_sha_and_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_helper = base / "fake-kit-verifier.py"
            release = base / "ppu.tar.gz"
            fake_helper.write_text(
                "from pathlib import Path\n"
                "from types import SimpleNamespace\n"
                "def verify_kit(artifact, *, sidecar, extract_to):\n"
                f"    return SimpleNamespace(root=Path({ARTIFACT_NAME!r}), "
                f"ppu_artifact=Path({str(release)!r}))\n",
                encoding="utf-8")
            for variant in ("pass", "wrong-source", "wrong-version", "wrong-target"):
                manifest = {
                    "git_sha": SOURCE, "role": "ppu",
                    "target": "linux-armv7l", "product_version": "0.2.1",
                }
                if variant == "wrong-source":
                    manifest["git_sha"] = "0" * 40
                elif variant == "wrong-version":
                    manifest["product_version"] = "0.9.9"
                elif variant == "wrong-target":
                    manifest["target"] = "linux-x86_64"
                payload = json.dumps(manifest).encode()
                with tarfile.open(release, "w:gz") as archive:
                    info = tarfile.TarInfo("plasma-release/release.json")
                    info.size = len(payload)
                    archive.addfile(info, io.BytesIO(payload))
                kwargs = dict(
                    artifact=base / "fake-kit.tar.gz",
                    sidecar=base / "fake-kit.tar.gz.sha256",
                    source_sha=SOURCE,
                    artifact_name=ARTIFACT_NAME,
                    helper=fake_helper,
                )
                if variant == "pass":
                    mod.verify_kit_source(**kwargs)
                else:
                    with self.subTest(variant=variant), self.assertRaises(mod.ArtifactDenied):
                        mod.verify_kit_source(**kwargs)


    @staticmethod
    def make_offline_kit(path: Path, name: str, manifest_sha: str) -> str:
        """Create inert bytes in the real Kit layout; nothing is executable."""
        manifest = json.dumps(dict(git_sha=manifest_sha, role="ppu",
                                   target="linux-armv7l", product_version="0.2.1")).encode()

        def pack(files):
            out = io.BytesIO()
            with tarfile.open(fileobj=out, mode="w:gz") as tar:
                for filename, data in sorted(files.items()):
                    info = tarfile.TarInfo(filename)
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
            return out.getvalue()

        files = {f"scripts/{p}": b"inert fixture" for p in (
            "plasmactl", "plasmactl-z2-ps", "ppu-bootstrap-deployment.py",
            "ppu-z2-installer.py", "z2-python-runtime.py", "openocd-runtime.py",
            "ppu_runtime_local_readiness.py",
        )}
        files["utilities/plasmactl/src/plasma_cli/main.py"] = b"inert fixture"
        for label, payload in (
            ("ppu", pack({"plasma-release/release.json": manifest})),
            ("python", b"not a runtime"), ("openocd", b"not an engine"),
        ):
            filename = f"plasma-{label}-fixture-linux-armv7l.tar.gz"
            files[f"artifacts/{filename}"] = payload
            files[f"artifacts/{filename}.sha256"] = (
                f"{hashlib.sha256(payload).hexdigest()}  {filename}\n".encode())
        files["SHA256SUMS"] = "".join(
            f"{hashlib.sha256(data).hexdigest()}  {file}\n"
            for file, data in sorted(files.items())).encode()
        inner = pack({f"{name}/{file}": data for file, data in files.items()})
        digest = hashlib.sha256(inner).hexdigest()
        filename = name + ".tar.gz"
        with zipfile.ZipFile(path, "w") as outer:
            outer.writestr(filename, inner)
            outer.writestr(filename + ".sha256", f"{digest}  {filename}\n")
        return digest

    def test_offline_real_kit_verifier_and_candidate_binding(self):
        """Integrated bytes-to-binding test, not protected producer evidence."""
        for scenario in ("valid", "manifest", "digest", "withdrawn-head", "target"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                args = CandidateDeliveryBindingTests().records()
                owner, acceptance = args["owner"], args["acceptance"]
                build = owner["build_sha"]
                name = f"plasma-z2-ps-kit-0.2.1-{build[:12]}"
                zipped = root / "source.zip"
                inner = self.make_offline_kit(zipped, name, "5" * 40 if scenario == "manifest" else build)
                digest = "f" * 64 if scenario == "digest" else mod.sha256(zipped)
                owner["zip_sha256"] = acceptance["zip_sha256"] = digest
                acceptance["kit_sha256"] = inner
                metadata = {key: owner[key] for key in ("run_id", "artifact_id", "repository", "zip_sha256")}
                metadata.update(status="TRUSTED_CI_ARTIFACT_ADMITTED", source_sha=build, artifact_name=name)
                admission = root / "admission.json"
                receipt = root / "verified.json"
                output_env = root / "output-env"
                admission.write_text(json.dumps(metadata), encoding="utf-8")
                result = subprocess.run(
                    [sys.executable, str(ROOT / "scripts/plasma_trusted_z2_ci_artifact.py"),
                     "verify", "--admission", str(admission), "--zip", str(zipped),
                     "--destination", str(root / "private"), "--helper",
                     str(ROOT / "ps/bootstrap/ppu-bootstrap-kit.py"),
                     "--receipt", str(receipt), "--github-env", str(output_env)],
                    capture_output=True, text=True, timeout=30)
                if scenario in ("manifest", "digest"):
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertFalse(receipt.exists())
                    self.assertFalse(output_env.exists())
                    self.assertIn("PPU_SOURCE_IDENTITY_MISMATCH" if scenario == "manifest"
                                  else "ARTIFACT_ZIP_SHA256_MISMATCH", result.stderr)
                    continue
                self.assertEqual(result.returncode, 0, result.stderr)
                args["kit"] = json.loads(receipt.read_text(encoding="utf-8"))
                if scenario == "withdrawn-head":
                    args["pr"]["head"]["sha"] = "4" * 40
                    with self.assertRaisesRegex(mod.ArtifactDenied, "CANDIDATE_LIVE_REF_MISMATCH"):
                        mod.verify_candidate_delivery_binding(**args)
                elif scenario == "target":
                    with self.assertRaisesRegex(mod.ArtifactDenied, "CANDIDATE_TARGET_DENIED"):
                        mod.verify_candidate_delivery_binding(**{**args, "target_ppu": "different-ppu"})
                else:
                    self.assertIsNone(mod.verify_candidate_delivery_binding(**args))

    def test_protected_static_inspection_returns_no_delivery_paths(self):
        args = CandidateDeliveryBindingTests().records()
        owner, pr, commit = args["owner"], args["pr"], args["commit"]
        pr["head"]["ref"] = "candidate-branch"
        repo = dict(full_name=mod.REPOSITORY, id=1007530655)
        run = dict(repository=repo, head_repository=repo, event="pull_request",
                   status="completed", conclusion="success", path=mod.WORKFLOW,
                   id=owner["run_id"], head_sha=owner["head_sha"], head_branch=pr["head"]["ref"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "input.zip"
            name = f"plasma-z2-ps-kit-0.2.1-{owner['build_sha'][:12]}"
            inner = self.make_offline_kit(path, name, owner["build_sha"])
            pin = {key: owner[key] for key in ("pr_number", "run_id", "artifact_id",
                                              "head_sha", "base_sha", "build_sha", "target_ppu")}
            pin["zip_sha256"] = mod.sha256(path)
            artifact = dict(id=pin["artifact_id"], expired=False, size_in_bytes=path.stat().st_size,
                            name=name, digest="sha256:" + pin["zip_sha256"],
                            workflow_run=dict(id=run["id"], head_sha=run["head_sha"],
                                              head_branch=run["head_branch"],
                                              repository_id=repo["id"], head_repository_id=repo["id"]))
            helper = ROOT / "ps/bootstrap/ppu-bootstrap-kit.py"
            observed = mod.inspect_candidate_kit(pin, pr, commit, run, artifact, path, helper=helper)
            self.assertEqual(observed["kit_sha256"], inner)
            self.assertEqual(observed["status"], "CANDIDATE_STATIC_INSPECTION_PASS")
            self.assertIs(observed["delivery_authorized"], False)
            self.assertNotIn("kit_path", observed)
            fixture = ROOT / "software/python/tests/z2_kit_clean_install.py"
            expected = {
                "result": "PASS", "scope": "ARMv7 offline kit installation/userspace",
                "release_id": name.removeprefix("plasma-z2-ps-kit-"),
                "os_packages": {"chrony": "4.2-2ubuntu2.1"},
                **dict.fromkeys(("systemd_activation", "gateway_health", "bootstrap_restart",
                                 "time_sync", "hardware"), "NOT_RUN"),
            }
            def run_clean_install(command, **kwargs):
                self.assertEqual(command[:3], ["docker", "run", "--rm"])
                self.assertIn("--network", command)
                self.assertEqual(command[command.index("--network") + 1], "none")
                self.assertNotIn("--privileged", command)
                self.assertNotIn("--env", command)
                self.assertNotIn("--device", command)
                mounts = [command[i + 1] for i, token in enumerate(command) if token == "--mount"]
                self.assertEqual(len(mounts), 4)
                self.assertTrue(all(mount.endswith(",readonly") for mount in mounts))
                self.assertTrue(any(str(fixture) in mount for mount in mounts))
                return subprocess.CompletedProcess(command, 0, json.dumps(expected).encode(), b"")
            with mock.patch.object(mod.subprocess, "run", side_effect=run_clean_install) as runner:
                accepted = mod.inspect_candidate_kit(pin, pr, commit, run, artifact, path,
                                                     helper=helper, functional_fixture=fixture)
                self.assertEqual(accepted["status"], "CANDIDATE_FUNCTIONAL_ACCEPTANCE_PASS")
                self.assertEqual(accepted["kit_sha256"], inner)
                self.assertIs(accepted["delivery_authorized"], False)
                self.assertEqual(accepted["functional_result"]["hardware"], "NOT_RUN")
                with self.assertRaisesRegex(mod.ArtifactDenied, "CANDIDATE_INSPECTION_RUN_DENIED"):
                    mod.inspect_candidate_kit(pin, pr, commit, {**run, "conclusion": "failure"},
                                              artifact, path, helper=helper,
                                              functional_fixture=fixture)
                self.assertEqual(runner.call_count, 1)
                expected["release_id"] = "wrong-release"
                with self.assertRaisesRegex(mod.ArtifactDenied, "CANDIDATE_FUNCTIONAL_ACCEPTANCE_DENIED"):
                    mod.inspect_candidate_kit(pin, pr, commit, run, artifact, path, helper=helper,
                                              functional_fixture=fixture)
            for key, value in (("path", ".github/workflows/untrusted.yml"),
                               ("event", "push"), ("conclusion", "failure")):
                with self.subTest(key=key), self.assertRaisesRegex(
                    mod.ArtifactDenied, "CANDIDATE_INSPECTION_RUN_DENIED"
                ):
                    mod.inspect_candidate_kit(pin, pr, commit, {**run, key: value},
                                              artifact, path, helper=helper)
            with self.assertRaisesRegex(mod.ArtifactDenied, "CANDIDATE_INSPECTION_ARTIFACT_DENIED"):
                mod.inspect_candidate_kit(pin, pr, commit, run, {**artifact, "digest": "sha256:" + "0" * 64},
                                          path, helper=helper)

    def test_owner_event_to_protected_proof_and_software_handoff(self):
        """Execute trusted dispatcher CLI; both ZIPs parsed by production verifiers."""
        scenarios = {
            "A02": None, "A03": "EVENT_OWNER_DENIED", "A04": "PR_HEAD_SHA_MISMATCH",
            "A05": "PR_REPOSITORY_OR_BASE_DENIED", "A06": "CANDIDATE_INSPECTION_ARTIFACT_DENIED",
            "A07": "PPU_SOURCE_IDENTITY_MISMATCH", "A08": "CANDIDATE_INSPECTION_RUN_DENIED",
            "A09": "CANDIDATE_TARGET_DENIED", "A10": "CANDIDATE_EVIDENCE_RUN_DENIED",
            "A11": "CANDIDATE_MERGE_PARENTS_MISMATCH", "A12": "CANDIDATE_EVIDENCE_RUN_DENIED",
            "functional": None, "functional-forged-delivery": "CANDIDATE_EVIDENCE_RESULT_DENIED",
            "functional-wrong-release": "CANDIDATE_EVIDENCE_FUNCTIONAL_RELEASE_MISMATCH",
            "functional-failed": "CANDIDATE_EVIDENCE_FUNCTIONAL_DENIED",
            "functional-protected": None,
            "functional-protected-wrong-job": "CANDIDATE_PRODUCER_JOB_DENIED",
            "functional-protected-false-producer": "CANDIDATE_PRODUCER_EVIDENCE_DENIED",
        }
        for case, denied in scenarios.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                args = CandidateDeliveryBindingTests().records()
                owner, pr, commit = args["owner"], args["pr"], args["commit"]
                owner["target_ppu"] = "z2"
                pr["head"]["ref"] = "candidate-branch"
                pr.update(user={"login": "physicslu"}, merged_at=None)
                if case == "A04":
                    pr["head"]["sha"] = "7" * 40
                if case == "A05":
                    pr["head"]["repo"]["full_name"] = "fork/plasma"
                if case == "A11":
                    commit["parents"].reverse()
                repo = dict(full_name=mod.REPOSITORY, id=1007530655)
                protected = case.startswith("functional-protected")
                main_sha = owner["base_sha"] if protected else "8" * 40
                proof_run_id, proof_item_id = RUN_ID + 1, 14433061529
                name = f"plasma-z2-ps-kit-0.2.1-{owner['build_sha'][:12]}"
                kit_zip = root / "kit.zip"
                inner = self.make_offline_kit(kit_zip, name, "5" * 40 if case == "A07" else owner["build_sha"])
                outer = mod.sha256(kit_zip)
                owner["zip_sha256"] = outer
                pin = {key: value for key, value in owner.items() if key != "repository"}
                proof_zip = root / "proof.zip"
                evidence_kind = "inspection"
                evidence = dict(pin, status="CANDIDATE_STATIC_INSPECTION_PASS",
                                delivery_authorized=False, kit_sha256=inner)
                if case.startswith("functional"):
                    evidence_kind = "functional-acceptance"
                    release = name.removeprefix("plasma-z2-ps-kit-")
                    if case == "functional-wrong-release":
                        release = "9.9.9-" + release.rsplit("-", 1)[1]
                    evidence.update(status="CANDIDATE_FUNCTIONAL_ACCEPTANCE_PASS",
                                    delivery_authorized=case == "functional-forged-delivery",
                                    functional_result={
                        "result": "FAIL" if case == "functional-failed" else "PASS",
                        "scope": "ARMv7 offline kit installation/userspace", "release_id": release,
                        "os_packages": {"chrony": "4.2-2ubuntu2.1"},
                        **dict.fromkeys(("systemd_activation", "gateway_health", "bootstrap_restart",
                                         "time_sync", "hardware"), "NOT_RUN"),
                    })
                if protected and case != "functional-protected-false-producer":
                    evidence["protected_producer"] = True
                with zipfile.ZipFile(proof_zip, "w") as archive:
                    archive.writestr(f"candidate-{evidence_kind}.json", json.dumps(evidence))
                digest = mod.sha256(proof_zip)
                kit_run = dict(repository=repo, head_repository=repo, id=owner["run_id"],
                               head_sha=owner["head_sha"], head_branch="candidate-branch",
                               path=mod.WORKFLOW, event="pull_request", status="completed",
                               conclusion="failure" if case == "A08" else "success")
                kit_jobs = {"total_count": 1, "jobs": [dict(
                    name="wrong-job" if case.endswith("wrong-job") else
                    "development-candidate-build / z2-ps-kit", run_id=kit_run["id"],
                    run_attempt=1, head_sha=main_sha, status="completed", conclusion="success")]}
                if protected:
                    kit_run.update(path=mod.DISPATCH_WORKFLOW, event="issue_comment",
                                   head_branch="main", head_sha=main_sha, run_attempt=1,
                                   actor={"login": "physicslu"}, triggering_actor={"login": "physicslu"})
                    with self.assertRaisesRegex(mod.ArtifactDenied, "RUN_PROVENANCE_DENIED"):
                        mod.admit(kit_run, {}, source_sha=main_sha, run_id=kit_run["id"])
                proof_run = dict(repository=repo, head_repository=repo, id=proof_run_id,
                                 head_sha=owner["head_sha"] if case == "A12" else main_sha,
                                 head_branch="candidate-branch" if case == "A12" else "main",
                                 path=".github/workflows/other.yml" if case == "A10" else mod.WORKFLOW,
                                 event="workflow_dispatch", run_attempt=1,
                                 actor={"login": "physicslu"}, triggering_actor={"login": "physicslu"},
                                 status="completed", conclusion="success")
                proof_jobs = {"total_count": 1, "jobs": [dict(name="inspect-candidate-kit",
                              run_id=proof_run_id, run_attempt=1, head_sha=main_sha,
                              status="completed", conclusion="success")]}
                def artifact_record(item, name, run, digest, size):
                    return dict(id=item, name=name, digest="sha256:" + digest, size_in_bytes=size,
                                expired=False, workflow_run=dict(
                                    id=run["id"], head_sha=run["head_sha"], head_branch=run["head_branch"],
                                    repository_id=repo["id"], head_repository_id=repo["id"]))
                principal = "someone-else" if case == "A03" else "physicslu"
                order = dict(
                    schema="plasma.development.work_order.v1", execution_path="path2-cli",
                    capability="cpu-only", scope="host-only", pr_number=owner["pr_number"],
                    source_sha=owner["head_sha"], verification="exit-code",
                    objective="Offline protected candidate handoff evidence fixture.",
                    acceptance="Validate the exact scope without contacting a device.",
                    script="scripts/plasma_trusted_z2_ci_artifact.py",
                    argv=["candidate-handoff-audit",
                          "different-ppu" if case == "A09" else owner["target_ppu"],
                          owner["base_sha"], owner["build_sha"], str(owner["run_id"]),
                          str(owner["artifact_id"]), "0" * 64 if case == "A06" else outer,
                          str(proof_run_id), str(proof_item_id), digest])
                event = dict(action="created", issue={"number": 981}, sender={"login": principal},
                             repository={"full_name": mod.REPOSITORY},
                             comment={"id": 101, "user": {"login": principal},
                                      "body": "/plasma-dispatch work-order 981\n" + json.dumps(order)})
                files = {"event": event, "pr": pr, "commit": commit, "kit-run": kit_run,
                         "proof-run": proof_run, "proof-jobs": proof_jobs, "kit-jobs": kit_jobs,
                         "kit-artifact": artifact_record(owner["artifact_id"], name, kit_run, outer,
                                                         kit_zip.stat().st_size),
                         "proof-artifact": artifact_record(proof_item_id, f"plasma-candidate-{evidence_kind}-{proof_run_id}",
                                                           proof_run, digest, proof_zip.stat().st_size)}
                for leaf, data in files.items():
                    (root / (leaf + ".json")).write_text(json.dumps(data), encoding="utf-8")
                env = {**os.environ, "GITHUB_EVENT_NAME": "issue_comment", "GITHUB_ACTOR": "physicslu",
                       "GITHUB_REPOSITORY": mod.REPOSITORY, "GITHUB_REF": "refs/heads/main",
                       "GITHUB_SHA": main_sha, "GITHUB_RUN_ATTEMPT": "1"}
                run = subprocess.run(
                    [sys.executable, str(ROOT / "scripts/plasma_development_dispatch.py"),
                     "candidate-handoff-audit", "--event", str(root / "event.json"),
                     "--evidence-dir", str(root)], env=env, capture_output=True,
                    text=True, timeout=20)
                payload = json.loads(run.stdout)
                if denied is None:
                    self.assertEqual(run.returncode, 0, payload)
                    self.assertEqual(payload["status"], "CANDIDATE_HANDOFF_SOFTWARE_VERIFIED")
                    self.assertIs(payload["delivery_authorized"], False)
                    self.assertEqual(payload["kit_sha256"], inner)
                    self.assertNotIn("kit_path", payload)
                    self.assertEqual(payload.get("evidence_kind"),
                                     "functional" if case.startswith("functional") else None)
                else:
                    self.assertEqual(run.returncode, 2, payload)
                    self.assertEqual(payload["reason"], denied)
                if case in {"functional", "functional-protected", "A02"}:
                    from datetime import datetime, timezone
                    now = int(datetime.now(timezone.utc).timestamp())
                    order.update(capability="operator-cli", scope="guarded-hardware",
                                 execution_identity="owner", pr_number=0)
                    order.pop("source_sha")
                    order.pop("verification")
                    order["argv"][0] = "candidate-handoff-deliver"
                    order["argv"][1] = "z2"
                    order["argv"][2] = main_sha
                    order["argv"].extend(
                        [str(pin["pr_number"]), pin["head_sha"], "ppu-device-" + "a" * 24,
                         inner, str(now + 180)])
                    event["comment"].update(
                        body="/plasma-dispatch work-order 981\n" + json.dumps(order),
                        created_at=datetime.fromtimestamp(now - 10, timezone.utc).isoformat())
                    end = root / "event.json"
                    end.write_text(json.dumps(event), encoding="utf-8")
                    args = [sys.executable, str(ROOT / "scripts/plasma_development_dispatch.py")]
                    parsed = subprocess.run(args + ["request", "--event", str(end)], env=env,
                                            capture_output=True, text=True, timeout=20)
                    request = json.loads(parsed.stdout)
                    self.assertEqual(parsed.returncode, 0, request)
                    self.assertTrue(request["claim_ref"].endswith(
                        "-" + request["work_order_sha256"][:16] + "-r1"))
                    no_claim = subprocess.run(
                        args + ["candidate-handoff-deliver", "--event", str(end),
                                "--evidence-dir", str(root)], env=env, capture_output=True,
                        text=True, timeout=20)
                    self.assertEqual(json.loads(no_claim.stdout)["reason"],
                                     "CANDIDATE_DELIVERY_WORKER_DENIED")
                    if case == "functional-protected":
                        with mock.patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
                            import plasma_development_dispatch as dispatch
                        worker = {**env, "GITHUB_JOB": "development-execute",
                                  "RUNNER_NAME": dispatch.EXPECTED_RUNNER,
                                  "RUNNER_ENVIRONMENT": "self-hosted",
                                  "PLASMA_CANDIDATE_CLAIM_REF": request["claim_ref"],
                                  "PLASMA_CANDIDATE_CLAIM_DIGEST": request["work_order_sha256"]}
                        live_comment = {**event["comment"],
                                        "issue_url": "https://api.github.com/repos/physicslu/plasma/issues/981"}
                        with mock.patch.object(dispatch.os, "geteuid", return_value=1000), \
                                mock.patch.object(dispatch, "verify_trusted_source"), \
                                mock.patch.object(dispatch, "live_pr_metadata", return_value=pr), \
                                mock.patch.object(dispatch, "live_repo_json", return_value=live_comment), \
                                mock.patch.object(dispatch, "owner_operator_command", return_value=(ROOT, [])), \
                                mock.patch.object(dispatch, "observe_ppu") as observe:
                            fpga = {"required": False, "result": "NOT_VERIFIED"}
                            before = {"verified": True, "observed_at": 1, "transaction_id": "prior",
                                      "fpga_status": fpga}
                            after = {**before, "observed_at": 2, "transaction_id": "new",
                                     "release": release, "bootstrap_release": release, "kit_sha256": inner}
                            # Correlate the same Runtime archive as the trusted Kit extractor.
                            receipt = mod.verify_download(
                                kit_zip, {**pin, "repository": mod.REPOSITORY,
                                          "status": "TRUSTED_CI_ARTIFACT_ADMITTED",
                                          "source_sha": owner["build_sha"], "artifact_name": name},
                                root / "expected", helper=ROOT / "ps/bootstrap/ppu-bootstrap-kit.py")
                            after["runtime_archive_sha256"] = receipt["runtime_archive_sha256"]
                            observe.side_effect = [before, {"verified": True, "transaction_id": "new"}, after]
                            delivered = dispatch.candidate_handoff_deliver(event, worker, root)
                            self.assertTrue(delivered["verified"], delivered)
                            self.assertEqual([call.args[2]["action"] for call in observe.call_args_list],
                                             ["status", "update", "status"])
                            update = observe.call_args_list[1].args[2]
                            self.assertEqual(update["device_id"], order["argv"][-3])
                            self.assertEqual(update["sha256"], inner)
                    order["argv"][-1] = str(now - 1)
                    event["comment"]["body"] = "/plasma-dispatch work-order 981\n" + json.dumps(order)
                    end.write_text(json.dumps(event), encoding="utf-8")
                    expired = subprocess.run(args + ["request", "--event", str(end)], env=env,
                                             capture_output=True, text=True, timeout=20)
                    self.assertEqual(json.loads(expired.stdout)["reason"],
                                     "CANDIDATE_AUTHORIZATION_EXPIRED")

    def test_release_inspector_separates_candidate_bytes_from_main_release_jobs(self):
        workflow = (ROOT / ".github/workflows/z2-ps-release.yml").read_text()
        inspection, release = workflow.split("  inspect-candidate-kit:", 1)[1].split("  scope-ps-kit:", 1)
        self.assertIn("runs-on: ubuntu-latest", inspection)
        self.assertIn("refs/heads/main", inspection)
        self.assertIn("persist-credentials: false", inspection)
        self.assertNotIn("self-hosted", inspection)
        self.assertNotIn("${{ secrets.", inspection)
        self.assertNotIn("ppu update", inspection)
        self.assertNotIn("--github-env", inspection)
        self.assertNotIn("artifact_source", inspection)
        self.assertIn("inspect-candidate", inspection)
        self.assertGreaterEqual(release.count("inputs.candidate_kit_inspection == ''"), 2)

    def test_dispatcher_candidate_audit_cannot_select_a_worker(self):
        workflow = (ROOT / ".github/workflows/plasma-engineering-runtime-dispatch.yml").read_text()
        audit = workflow.split("- name: Audit protected candidate handoff without delivery", 1)[1]
        step, remaining = audit.split("- name: Read live PR metadata", 1)
        self.assertIn("candidate_audit == 'true'", step)
        self.assertIn("candidate-handoff-audit", step)
        self.assertNotIn("GH_TOKEN:", step)
        self.assertNotIn("plasmactl", step)
        ordinary = remaining.split("  development-claim:", 1)[0]
        self.assertIn("candidate_audit != 'true'", ordinary.split("uses: actions/checkout", 1)[0])
        normal_approve = ordinary.split("- name: Approve candidate contract with trusted main code", 1)[1]
        self.assertIn("candidate_audit != 'true'", normal_approve.split("run: |", 1)[0])

    def test_path2_shares_main_only_ci_kit_verification_without_cli_secrets(self):
        workflow = (ROOT / ".github/workflows/plasma-engineering-runtime-dispatch.yml").read_text()
        self.assertIn("Admit owner-pinned Z2 Runtime CI Kit (trusted Path 2)", workflow)
        self.assertIn("Verify owner-pinned Z2 Runtime CI Kit (trusted Path 2)", workflow)
        self.assertIn("trusted/scripts/plasma_trusted_z2_ci_artifact.py admit", workflow)
        self.assertIn("trusted/scripts/plasma_trusted_z2_ci_artifact.py verify", workflow)
        self.assertIn("outputs.pr_number == '0'", workflow)
        self.assertIn('PLASMA_Z2_KIT_SOURCE_SHA=$ARTIFACT_SOURCE_SHA', workflow)
        self.assertNotIn("outputs.pr_number == '1299'", workflow)
        stage = workflow.split(
            "- name: Execute candidate CLI using trusted dispatcher", 1)[1].split(
            "        run: |", 1)[0]
        self.assertNotIn("GH_TOKEN:", stage)
        self.assertNotIn("GITHUB_TOKEN:", stage)
        self.assertNotIn("secrets.", stage)


if __name__ == "__main__":
    unittest.main()
