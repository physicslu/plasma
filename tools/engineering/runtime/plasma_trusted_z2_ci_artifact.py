#!/usr/bin/env python3
"""Trusted GitHub Actions -> Z2 PS Kit handoff (no token enters Path 3).

Only the trusted Dispatcher calls this helper. An owner-authenticated Work
Order supplies a source commit and successful CI run ID, never a download URL
or arbitrary artifact filename. Both the GitHub ZIP and its payload are
verified before publishing any local paths to a Codex child.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile

REPOSITORY = "physicslu/plasma"
WORKFLOW = ".github/workflows/z2-ps-release.yml"
DISPATCH_WORKFLOW = ".github/workflows/plasma-engineering-runtime-dispatch.yml"
SHA40 = re.compile(r"[0-9a-f]{40}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
KIT_NAME = re.compile(
    r"plasma-z2-ps-kit-(?P<version>[0-9]+\.[0-9]+\.[0-9]+"
    r"(?:-[A-Za-z0-9.-]+)?(?:\+[A-Za-z0-9.-]+)?)-(?P<prefix>[0-9a-f]{12})\Z"
)
MAX_ZIP_BYTES = 512 * 1024 * 1024
MAX_KIT_BYTES = 512 * 1024 * 1024
ACCEPT_IMAGE = "plasma/pynq-z2-base:3.1-60b569989161"
ACCEPT_IMAGE_ID = "sha256:d66d26007c7150bad03ddc4c6f23dacefc412ab3ad0cde4e668911ba9e2dda57"


class ArtifactDenied(ValueError):
    pass


def need(condition: bool, reason: str) -> None:
    if not condition:
        raise ArtifactDenied(reason)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def read_json(path: Path) -> dict:
    need(path.is_file() and not path.is_symlink() and
         path.stat().st_size <= 1024 * 1024, "METADATA_FILE_INVALID")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError, UnicodeError) as exc:
        raise ArtifactDenied("METADATA_JSON_INVALID") from exc
    need(type(value) is dict, "METADATA_OBJECT_DENIED")
    return value


def admit(run: dict, listing: dict, *, source_sha: str, run_id: int) -> dict:
    need(type(source_sha) is str and SHA40.fullmatch(source_sha) is not None,
         "SOURCE_SHA_INVALID")
    need(type(run_id) is int and run_id > 0, "RUN_ID_INVALID")
    need(type(run) is dict and type(listing) is dict, "RUN_METADATA_INVALID")
    repo = run.get("repository")
    head_repo = run.get("head_repository")
    need(type(repo) is dict and repo.get("full_name") == REPOSITORY and
         type(repo.get("id")) is int and type(head_repo) is dict and
         head_repo.get("full_name") == REPOSITORY, "RUN_REPOSITORY_DENIED")
    # Trusted main push OR a first-attempt main-only manual release actually
    # initiated by the repository owner. Keep identical repository, exact
    # workflow path, branch/SHA, success and artifact digest verification.
    need(type(run.get("id")) is int and run["id"] == run_id and
         run.get("head_sha") == source_sha and
         run.get("head_branch") == "main" and
         (
             run.get("event") == "push" or
             (run.get("event") == "workflow_dispatch"
              and type(run.get("actor")) is dict
              and run["actor"].get("login") == "physicslu"
              and type(run.get("triggering_actor")) is dict
              and run["triggering_actor"].get("login") == "physicslu"
              and type(run.get("run_attempt")) is int
              and run["run_attempt"] == 1)
         ) and
         run.get("path") == WORKFLOW and
         run.get("status") == "completed" and
         run.get("conclusion") == "success", "RUN_PROVENANCE_DENIED")
    records = listing.get("artifacts")
    need(type(listing.get("total_count")) is int and
         0 <= listing["total_count"] <= 100 and
         type(records) is list and
         len(records) == listing["total_count"], "ARTIFACT_LIST_INCOMPLETE")
    matches = []
    for item in records:
        if type(item) is not dict or type(item.get("name")) is not str:
            continue
        name_match = KIT_NAME.fullmatch(item["name"])
        if name_match is not None and name_match["prefix"] == source_sha[:12]:
            matches.append(item)
    need(len(matches) == 1, "KIT_ARTIFACT_NOT_UNIQUE")
    item = matches[0]
    producer = item.get("workflow_run")
    digest = item.get("digest")
    need(item.get("expired") is False and type(item.get("id")) is int and
         item["id"] > 0 and type(item.get("size_in_bytes")) is int and
         0 < item["size_in_bytes"] <= MAX_ZIP_BYTES and
         type(digest) is str and digest.startswith("sha256:") and
         SHA256.fullmatch(digest[7:]) is not None and
         type(producer) is dict and producer.get("id") == run_id and
         producer.get("head_sha") == source_sha and
         producer.get("head_branch") == "main" and
         producer.get("repository_id") == repo["id"],
         "KIT_ARTIFACT_PROVENANCE_DENIED")
    return {
        "status": "TRUSTED_CI_ARTIFACT_ADMITTED",
        "repository": REPOSITORY,
        "source_sha": source_sha,
        "run_id": run_id,
        "artifact_id": item["id"],
        "artifact_name": item["name"],
        "zip_sha256": digest[7:],
    }


def verify_candidate_build_input(pr: dict, commit: dict, *, pr_number: int,
                                 head_sha: str, base_sha: str,
                                 build_sha: str) -> None:
    """Check canonical live PR and commit metadata before an isolated build.

    The protected caller must authenticate the owner request and fetch both
    records directly from GitHub. This check issues no artifact admission,
    proof of build, delivery path, or permission to deploy.
    """
    need(type(pr_number) is int and pr_number > 0 and all(
        type(value) is str and SHA40.fullmatch(value) is not None
        for value in (head_sha, base_sha, build_sha)
    ) and head_sha != base_sha, "CANDIDATE_BUILD_PIN_INVALID")
    need(type(pr) is dict and type(commit) is dict, "CANDIDATE_METADATA_INVALID")
    head, base = pr.get("head"), pr.get("base")
    need(type(pr.get("number")) is int and pr["number"] == pr_number
         and pr.get("state") == "open" and pr.get("merged") is False
         and type(head) is dict and type(base) is dict,
         "CANDIDATE_PR_DENIED")
    for ref in (head, base):
        repo = ref.get("repo")
        need(type(repo) is dict and repo.get("full_name") == REPOSITORY,
             "CANDIDATE_REPOSITORY_DENIED")
    need(base.get("ref") == "main" and base.get("sha") == base_sha and
         head.get("sha") == head_sha, "CANDIDATE_LIVE_REF_MISMATCH")
    need(commit.get("sha") == build_sha, "CANDIDATE_BUILD_SHA_MISMATCH")
    if build_sha != head_sha:
        parents = commit.get("parents")
        need(pr.get("merge_commit_sha") == build_sha and type(parents) is list
             and len(parents) == 2 and all(type(parent) is dict for parent in parents)
             and [parent.get("sha") for parent in parents] == [base_sha, head_sha],
             "CANDIDATE_MERGE_PARENTS_MISMATCH")


def verify_candidate_delivery_binding(
    *, owner: dict, acceptance: dict, kit: dict, pr: dict, commit: dict,
    target_ppu: str,
) -> None:
    """Check binding immediately before handoff, without granting authority.

    The trusted caller must authenticate the Work Order, obtain acceptance
    from the protected producer (never from the candidate ZIP), verify Kit
    bytes with the canonical verifier, and fetch live canonical GitHub
    metadata. Nothing here authenticates a caller or executes deployment.
    """
    need(all(type(record) is dict for record in (owner, acceptance, kit)),
         "CANDIDATE_DELIVERY_RECORD_INVALID")
    need(type(target_ppu) is str and
         re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", target_ppu) is not None and
         target_ppu == owner.get("target_ppu") == acceptance.get("target_ppu"),
         "CANDIDATE_TARGET_DENIED")
    need(owner.get("repository") == acceptance.get("repository") ==
         kit.get("repository") == REPOSITORY and
         acceptance.get("result") == "PASS" and
         kit.get("status") == "TRUSTED_CI_ARTIFACT_VERIFIED",
         "CANDIDATE_ACCEPTANCE_REQUIRED")
    for key in ("pr_number", "run_id", "artifact_id"):
        value = owner.get(key)
        need(type(value) is int and value > 0 and
             type(acceptance.get(key)) is int and acceptance[key] == value,
             "CANDIDATE_ACCEPTANCE_BINDING_MISMATCH")
    for key in ("head_sha", "base_sha", "build_sha", "zip_sha256"):
        value = owner.get(key)
        pattern = SHA256 if key == "zip_sha256" else SHA40
        need(type(value) is str and pattern.fullmatch(value) is not None and
             acceptance.get(key) == value, "CANDIDATE_ACCEPTANCE_BINDING_MISMATCH")
    for key in ("run_id", "artifact_id"):
        need(type(kit.get(key)) is int and kit[key] == owner[key],
             "CANDIDATE_KIT_BINDING_MISMATCH")
    inner = kit.get("kit_sha256")
    need(kit.get("source_sha") == owner["build_sha"] and
         kit.get("zip_sha256") == owner["zip_sha256"] and
         type(inner) is str and SHA256.fullmatch(inner) is not None and
         acceptance.get("kit_sha256") == inner, "CANDIDATE_KIT_BINDING_MISMATCH")
    verify_candidate_build_input(
        pr, commit, pr_number=owner["pr_number"], head_sha=owner["head_sha"],
        base_sha=owner["base_sha"], build_sha=owner["build_sha"])


def candidate_inspection_input(value: dict) -> dict:
    need(type(value) is dict and set(value) == {
        "pr_number", "head_sha", "base_sha", "build_sha", "run_id",
        "artifact_id", "zip_sha256", "target_ppu",
    }, "CANDIDATE_INSPECTION_FIELDS_DENIED")
    need(all(type(value[key]) is int and 0 < value[key] < 10**15
             for key in ("pr_number", "run_id", "artifact_id")) and
         all(type(value[key]) is str and SHA40.fullmatch(value[key]) is not None
             for key in ("head_sha", "base_sha", "build_sha")) and
         type(value["zip_sha256"]) is str and
         SHA256.fullmatch(value["zip_sha256"]) is not None and
         type(value["target_ppu"]) is str and
         re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", value["target_ppu"]) is not None,
         "CANDIDATE_INSPECTION_PIN_INVALID")
    return value


def verify_candidate_artifact(pin: dict, pr: dict, commit: dict, run: dict, artifact: dict,
                              jobs: dict | None = None) -> tuple[dict, bool]:
    verify_candidate_build_input(
        pr, commit, pr_number=pin["pr_number"], head_sha=pin["head_sha"],
        base_sha=pin["base_sha"], build_sha=pin["build_sha"])
    run_repo, head_repo = run.get("repository"), run.get("head_repository")
    need(type(run_repo) is dict and type(head_repo) is dict and
         run_repo.get("full_name") == head_repo.get("full_name") == REPOSITORY and
         type(run_repo.get("id")) is int and head_repo.get("id") == run_repo["id"] and
         run.get("id") == pin["run_id"] and run.get("status") == "completed" and
         run.get("conclusion") == "success", "CANDIDATE_INSPECTION_RUN_DENIED")
    protected = run.get("event") == "issue_comment"
    if protected:
        need(run.get("head_branch") == "main" and run.get("head_sha") == pin["base_sha"] and
             run.get("path") == DISPATCH_WORKFLOW and run.get("run_attempt") == 1 and
             all(type(run.get(field)) is dict and run[field].get("login") == "physicslu"
                 for field in ("actor", "triggering_actor")),
             "CANDIDATE_PRODUCER_RUN_DENIED")
        verify_protected_job(jobs, "development-candidate-build / z2-ps-kit",
                             pin["run_id"], pin["base_sha"], "CANDIDATE_PRODUCER_JOB_DENIED")
    else:
        branch = pr["head"].get("ref")
        need(type(branch) is str and bool(branch) and run.get("head_branch") == branch and
             run.get("head_sha") == pin["head_sha"] and run.get("path") == WORKFLOW and
             run.get("event") == "pull_request", "CANDIDATE_INSPECTION_RUN_DENIED")
    producer = artifact.get("workflow_run")
    name = artifact.get("name")
    need(type(name) is str and KIT_NAME.fullmatch(name) is not None and
         name.endswith(pin["build_sha"][:12]) and artifact.get("id") == pin["artifact_id"] and
         artifact.get("expired") is False and type(artifact.get("size_in_bytes")) is int and
         0 < artifact["size_in_bytes"] <= MAX_ZIP_BYTES and
         artifact.get("digest") == "sha256:" + pin["zip_sha256"] and
         type(producer) is dict and producer.get("id") == pin["run_id"] and
         producer.get("head_sha") == run["head_sha"] and producer.get("head_branch") == run["head_branch"] and
         producer.get("repository_id") == producer.get("head_repository_id") == run_repo["id"],
         "CANDIDATE_INSPECTION_ARTIFACT_DENIED")
    return dict(pin, status="TRUSTED_CI_ARTIFACT_ADMITTED",
                repository=REPOSITORY, source_sha=pin["build_sha"], artifact_name=name), protected


def inspect_candidate_kit(
    pin: dict, pr: dict, commit: dict, run: dict, artifact: dict,
    zip_path: Path, *, helper: Path, functional_fixture: Path | None = None,
    jobs: dict | None = None,
) -> dict:
    """Inspect the bytes and optionally run the trusted fixture; never grant delivery."""
    pin = candidate_inspection_input(pin)
    admission, protected = verify_candidate_artifact(pin, pr, commit, run, artifact, jobs)
    provenance = {"protected_producer": True} if protected else {}
    with tempfile.TemporaryDirectory(prefix="plasma-pr-kit-inspection-") as scratch:
        kit = verify_download(zip_path, admission, Path(scratch) / "kit", helper=helper)
        if functional_fixture is not None:
            try:
                _, result = _clean_kit_install(
                    Path(kit["kit_path"]), Path(kit["sidecar_path"]),
                    helper.resolve(strict=True), functional_fixture.resolve(strict=True),
                    image="plasma-z2-os-baseline", owner_prefix=[],
                    executor=subprocess.run, hosted_candidate=True)
            except (OSError, subprocess.SubprocessError):
                raise ArtifactDenied("CANDIDATE_FUNCTIONAL_ACCEPTANCE_NOT_RUN") from None
            need(result["result"] == "PASS", "CANDIDATE_FUNCTIONAL_ACCEPTANCE_DENIED")
            return {**pin, **provenance, "status": "CANDIDATE_FUNCTIONAL_ACCEPTANCE_PASS",
                    "kit_sha256": kit["kit_sha256"], "delivery_authorized": False,
                    "functional_result": result}
    return {
        **pin, **provenance, "status": "CANDIDATE_STATIC_INSPECTION_PASS",
        "kit_sha256": kit["kit_sha256"], "delivery_authorized": False,
    }


def verify_protected_job(jobs: dict | None, name: str, run_id: int,
                         source_sha: str, reason: str) -> None:
    entries = jobs.get("jobs") if type(jobs) is dict else None
    need(type(entries) is list and jobs.get("total_count") == len(entries) <= 100, reason)
    checks = [entry for entry in entries if type(entry) is dict and entry.get("name") == name]
    need(len(checks) == 1 and checks[0].get("status") == "completed" and
         checks[0].get("conclusion") == "success" and checks[0].get("run_id") == run_id and
         checks[0].get("head_sha") == source_sha and checks[0].get("run_attempt") == 1, reason)


def read_protected_candidate_evidence(
    run: dict, jobs: dict, artifact: dict, path: Path, *,
    trusted_sha: str, run_id: int, artifact_id: int, zip_sha256: str,
) -> dict:
    """Verify the separate evidence artifact, rooted in pinned protected main."""
    repo, head_repo = run.get("repository"), run.get("head_repository")
    need(type(repo) is dict and type(head_repo) is dict and
         repo.get("full_name") == head_repo.get("full_name") == REPOSITORY and
         type(repo.get("id")) is int and repo["id"] == head_repo.get("id") and
         run.get("id") == run_id and run.get("head_sha") == trusted_sha and
         run.get("head_branch") == "main" and run.get("path") == WORKFLOW and
         run.get("event") == "workflow_dispatch" and run.get("run_attempt") == 1 and
         run.get("status") == "completed" and run.get("conclusion") == "success" and
         all(type(run.get(field)) is dict and run[field].get("login") == "physicslu"
             for field in ("actor", "triggering_actor")),
         "CANDIDATE_EVIDENCE_RUN_DENIED")
    verify_protected_job(jobs, "inspect-candidate-kit", run_id, trusted_sha,
                         "CANDIDATE_EVIDENCE_JOB_DENIED")
    name = artifact.get("name")
    functional = name == f"plasma-candidate-functional-acceptance-{run_id}"
    leaf = "candidate-functional-acceptance.json" if functional else "candidate-inspection.json"
    expected_status = ("CANDIDATE_FUNCTIONAL_ACCEPTANCE_PASS" if functional
                       else "CANDIDATE_STATIC_INSPECTION_PASS")
    producer = artifact.get("workflow_run")
    need(artifact.get("id") == artifact_id and artifact.get("expired") is False and
         (functional or name == f"plasma-candidate-inspection-{run_id}") and
         artifact.get("digest") == "sha256:" + zip_sha256 and
         type(producer) is dict and producer.get("id") == run_id and
         producer.get("head_sha") == trusted_sha and producer.get("head_branch") == "main" and
         producer.get("repository_id") == producer.get("head_repository_id") == repo["id"],
         "CANDIDATE_EVIDENCE_ARTIFACT_DENIED")
    need(path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= 65536 and
         sha256(path) == zip_sha256, "CANDIDATE_EVIDENCE_ZIP_DENIED")
    with zipfile.ZipFile(path) as outer:
        items = outer.infolist()
        need(len(items) == 1 and items[0].filename == leaf and
             0 < items[0].file_size <= 8192 and not items[0].is_dir() and
             not stat.S_ISLNK(items[0].external_attr >> 16),
             "CANDIDATE_EVIDENCE_FILE_DENIED")
        evidence = json.loads(outer.read(items[0]))
    need(type(evidence) is dict and evidence.get("status") == expected_status and
         evidence.get("delivery_authorized") is False and
         type(evidence.get("kit_sha256")) is str and SHA256.fullmatch(evidence["kit_sha256"]) is not None,
         "CANDIDATE_EVIDENCE_RESULT_DENIED")
    fields = {"status", "delivery_authorized", "kit_sha256"}
    if "protected_producer" in evidence:
        need(evidence["protected_producer"] is True, "CANDIDATE_PRODUCER_EVIDENCE_DENIED")
        fields.add("protected_producer")
    if functional:
        result = evidence.get("functional_result")
        release = result.get("release_id") if type(result) is dict else None
        need(type(release) is str and KIT_NAME.fullmatch("plasma-z2-ps-kit-" + release)
             is not None and type(evidence.get("build_sha")) is str and
             release.endswith("-" + evidence["build_sha"][:12]) and
             _clean_install_passed(result, release), "CANDIDATE_EVIDENCE_FUNCTIONAL_DENIED")
        fields.add("functional_result")
    pin = {key: value for key, value in evidence.items() if key not in fields}
    return {**candidate_inspection_input(pin), "kit_sha256": evidence["kit_sha256"],
            "repository": REPOSITORY, "result": "PASS",
            "evidence_kind": "functional" if functional else "static",
            "protected_producer": evidence.get("protected_producer", False),
            **({"release_id": release} if functional else {})}


def extract_verified_zip(path: Path, admission: dict, destination: Path) -> tuple[Path, Path, str]:
    need(path.is_file() and not path.is_symlink() and
         0 < path.stat().st_size <= MAX_ZIP_BYTES, "ARTIFACT_ZIP_INVALID")
    need(sha256(path) == admission["zip_sha256"], "ARTIFACT_ZIP_SHA256_MISMATCH")
    name = admission["artifact_name"] + ".tar.gz"
    expected = {name, name + ".sha256"}
    need(not destination.exists() and not destination.is_symlink(),
         "ARTIFACT_DESTINATION_EXISTS")
    destination.mkdir(mode=0o700, parents=True)
    try:
        with zipfile.ZipFile(path, "r") as archive:
            infos = archive.infolist()
            need(len(infos) == 2 and {i.filename for i in infos} == expected,
                 "ARTIFACT_ZIP_FILE_SET_DENIED")
            for info in infos:
                filetype = stat.S_IFMT(info.external_attr >> 16)
                need(not info.is_dir() and filetype in (0, stat.S_IFREG) and
                     0 < info.file_size <= MAX_KIT_BYTES and
                     not (info.flag_bits & 0x1), "ARTIFACT_ZIP_MEMBER_DENIED")
                if info.filename.endswith(".sha256"):
                    need(info.file_size <= 256, "KIT_SIDECAR_TOO_LARGE")
                with archive.open(info) as source, (destination / info.filename).open("xb") as output:
                    while chunk := source.read(1024 * 1024):
                        output.write(chunk)
    except (OSError, ValueError, zipfile.BadZipFile, EOFError) as exc:
        if isinstance(exc, ArtifactDenied):
            raise
        raise ArtifactDenied("ARTIFACT_ZIP_EXTRACT_DENIED") from exc
    artifact = destination / name
    sidecar = destination / (name + ".sha256")
    need(artifact.stat().st_size <= MAX_KIT_BYTES, "KIT_TOO_LARGE")
    try:
        sidecar_text = sidecar.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError) as exc:
        raise ArtifactDenied("KIT_SIDECAR_INVALID") from exc
    kit_sha = sha256(artifact)
    need(sidecar_text == f"{kit_sha}  {name}", "KIT_SIDECAR_MISMATCH")
    return artifact, sidecar, kit_sha


def verify_kit_source(artifact: Path, sidecar: Path,
                      source_sha: str, artifact_name: str,
                      *, helper: Path) -> str:
    # Reuse existing trusted full kit verifier (safe tar extraction, SHA256SUMS,
    # inner artifact file set). A sidecar alone is not sufficient provenance.
    spec = importlib.util.spec_from_file_location("plasma_ci_kit_verifier", helper)
    need(spec is not None and spec.loader is not None and helper.is_file(),
         "KIT_VERIFIER_NOT_FOUND")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    with tempfile.TemporaryDirectory(prefix="plasma-trusted-kit-") as scratch:
        verified = module.verify_kit(
            artifact, sidecar=sidecar, extract_to=Path(scratch) / "extract"
        )
        need(verified.root.name == artifact_name, "KIT_IDENTITY_MISMATCH")
        # Bind the exact full commit, not merely the 12-char release prefix.
        with tarfile.open(verified.ppu_artifact, "r:gz") as release:
            member = release.getmember("plasma-release/release.json")
            need(member.isfile() and 0 < member.size <= 8192,
                 "PPU_RELEASE_MANIFEST_DENIED")
            stream = release.extractfile(member)
            need(stream is not None, "PPU_RELEASE_MANIFEST_DENIED")
            with stream:
                manifest = json.loads(stream.read(8193))
        need(type(manifest) is dict and
             manifest.get("git_sha") == source_sha and
             manifest.get("role") == "ppu" and
             manifest.get("target") == "linux-armv7l",
             "PPU_SOURCE_IDENTITY_MISMATCH")
        name_match = KIT_NAME.fullmatch(artifact_name)
        need(name_match is not None and
             manifest.get("product_version") == name_match["version"],
             "PPU_RELEASE_VERSION_MISMATCH")
        return sha256(verified.ppu_artifact)


def verify_download(zip_path: Path, admission: dict, destination: Path,
                    *, helper: Path) -> dict:
    need(admission.get("status") == "TRUSTED_CI_ARTIFACT_ADMITTED" and
         admission.get("repository") == REPOSITORY and
         type(admission.get("source_sha")) is str and
         SHA40.fullmatch(admission["source_sha"]) is not None and
         type(admission.get("run_id")) is int and admission["run_id"] > 0 and
         type(admission.get("artifact_id")) is int and admission["artifact_id"] > 0 and
         type(admission.get("artifact_name")) is str and
         KIT_NAME.fullmatch(admission["artifact_name"]) is not None and
         admission["artifact_name"].endswith(admission["source_sha"][:12]) and
         type(admission.get("zip_sha256")) is str and
         SHA256.fullmatch(admission["zip_sha256"]) is not None,
         "ARTIFACT_ADMISSION_INVALID")
    artifact, sidecar, kit_sha = extract_verified_zip(zip_path, admission, destination)
    runtime_sha = verify_kit_source(artifact, sidecar, admission["source_sha"],
                                    admission["artifact_name"], helper=helper)
    return {
        **admission,
        "status": "TRUSTED_CI_ARTIFACT_VERIFIED",
        "kit_sha256": kit_sha,
        "runtime_archive_sha256": runtime_sha,
        "kit_path": str(artifact.resolve(strict=True)),
        "sidecar_path": str(sidecar.resolve(strict=True)),
    }


def _clean_install_passed(result: object, expected_release: str) -> bool:
    return (
        type(result) is dict and
        set(result) == {"result", "scope", "release_id", "os_packages",
                        "systemd_activation", "gateway_health",
                        "bootstrap_restart", "time_sync", "hardware"} and
        result.get("result") == "PASS" and
        result.get("scope") == "ARMv7 offline kit installation/userspace" and
        result.get("release_id") == expected_release and
        type(result.get("os_packages")) is dict and
        1 <= len(result["os_packages"]) <= 32 and
        type(result["os_packages"].get("chrony")) is str and
        all(type(name) is str and type(version) is str and
            re.fullmatch(r"[a-z0-9.+-]{1,64}", name) and
            re.fullmatch(r"[A-Za-z0-9.+:~_-]{1,128}", version)
            for name, version in result["os_packages"].items()) and
        all(result.get(key) == "NOT_RUN" for key in
            ("systemd_activation", "gateway_health",
             "bootstrap_restart", "time_sync", "hardware"))
    )


def _clean_kit_install(kit: Path, sidecar: Path, helper: Path, fixture: Path, *,
                       image: str, owner_prefix: list[str], executor,
                       hosted_candidate: bool = False):
    """Use read-only Kit and trusted fixture mounts in offline ARMv7 Docker."""
    mounts = ((kit, f"/input/{kit.name}"), (sidecar, f"/input/{kit.name}.sha256"),
              (helper, "/test/ppu-bootstrap-kit.py"),
              (fixture, "/test/z2_kit_clean_install.py"))
    need(all("," not in str(path) and ":" not in str(path)
             for path, _ in mounts), "Z2_DOCKER_MOUNT_DENIED")
    command = [*owner_prefix, "docker", "run", "--rm", "--network", "none",
               "--platform", "linux/arm/v7", "--cap-add=NET_ADMIN"]
    if hosted_candidate:
        command += ["--cap-add=SYS_PTRACE", "--security-opt=no-new-privileges",
                    "--memory=2g", "--pids-limit=256"]
    for path, target in mounts:
        command += ["--mount", f"type=bind,src={path},dst={target},readonly"]
    command += [image, "python3", "/test/z2_kit_clean_install.py",
                f"/input/{kit.name}"]
    proc = executor(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    timeout=1800, check=False)
    reason = None
    result = None
    if proc.returncode != 0:
        reason = "Z2_DOCKER_PROCESS_FAILED"
    else:
        try:
            lines = proc.stdout.decode("utf-8").splitlines()
            result = json.loads(lines[-1]) if lines else None
        except (UnicodeError, ValueError):
            pass
        expected_release = kit.name.removesuffix(".tar.gz").removeprefix("plasma-z2-ps-kit-")
        if not _clean_install_passed(result, expected_release):
            reason = "Z2_DOCKER_RESULT_CONTRACT_DENIED"
    return proc, result if reason is None else {"result": "FAIL", "reason": reason}


def accept_verified_kit(*, receipt_path: Path, receipt_sha: str,
                        source_sha: str, run_id: int, fixture_root: Path,
                        evidence_path: Path | None, owner_prefix: list[str],
                        executor=subprocess.run) -> dict:
    """Use the existing verified Kit and clean-install fixture in one offline run."""
    need(SHA256.fullmatch(receipt_sha) is not None and
         receipt_path.is_file() and not receipt_path.is_symlink() and
         sha256(receipt_path) == receipt_sha, "Z2_DOCKER_RECEIPT_INTEGRITY_DENIED")
    record = read_json(receipt_path)
    need(record.get("status") == "TRUSTED_CI_ARTIFACT_VERIFIED" and
         record.get("source_sha") == source_sha and
         record.get("run_id") == run_id and
         all(type(record.get(key)) is str for key in
             ("kit_path", "sidecar_path", "kit_sha256", "artifact_name")) and
         SHA256.fullmatch(record["kit_sha256"]) is not None,
         "Z2_DOCKER_ARTIFACT_SOURCE_DENIED")
    kit = Path(record["kit_path"]).resolve(strict=True)
    sidecar = Path(record["sidecar_path"]).resolve(strict=True)
    need(kit.is_file() and sidecar.is_file() and
         sha256(kit) == record["kit_sha256"] and
         sidecar.read_text(encoding="ascii").strip() ==
            f"{record['kit_sha256']}  {kit.name}",
         "Z2_DOCKER_ARTIFACT_INTEGRITY_DENIED")
    verify_kit_source(kit, sidecar, source_sha, record["artifact_name"],
                      helper=fixture_root / "ps/bootstrap/ppu-bootstrap-kit.py")
    fixtures = (fixture_root / "ps/bootstrap/ppu-bootstrap-kit.py",
                fixture_root / "software/python/tests/z2_kit_clean_install.py")
    try:
        image = subprocess.check_output(
            [*owner_prefix, "docker", "image", "inspect",
             ACCEPT_IMAGE, "--format", "{{.Id}}"], text=True,
            stderr=subprocess.DEVNULL, timeout=30).strip()
    except (OSError, subprocess.SubprocessError):
        raise ArtifactDenied("Z2_DOCKER_PREFLIGHT_NOT_RUN") from None
    need(image == ACCEPT_IMAGE_ID, "Z2_DOCKER_IMAGE_DENIED")
    proc, result = _clean_kit_install(
        kit, sidecar, *fixtures, image=ACCEPT_IMAGE_ID,
        owner_prefix=owner_prefix, executor=executor)
    reason = result.get("reason")
    if evidence_path is not None:
        evidence_path.write_text(json.dumps({
            "exit_code": proc.returncode,
            "stdout_sha256": hashlib.sha256(proc.stdout).hexdigest(),
            "stderr_sha256": hashlib.sha256(proc.stderr).hexdigest(),
            "source_sha": source_sha, "kit_sha256": record["kit_sha256"],
            "image_id": image, "functional_result": result,
        }, sort_keys=True) + "\n", encoding="utf-8")
    need(reason is None, reason or "Z2_DOCKER_RESULT_CONTRACT_DENIED")
    return {"status": "Z2_DOCKER_ACCEPTANCE_PASS",
            "execution_identity": "owner", "kit_sha256": record["kit_sha256"],
            "source_sha": source_sha, "artifact_run_id": run_id,
            "image_id": image, "functional_result": result,
            "physical_hil": "NOT_RUN"}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    metadata = sub.add_parser("admit")
    metadata.add_argument("--run-json", type=Path, required=True)
    metadata.add_argument("--artifacts-json", type=Path, required=True)
    metadata.add_argument("--source-sha", required=True)
    metadata.add_argument("--run-id", type=int, required=True)
    metadata.add_argument("--receipt", type=Path, required=True)
    metadata.add_argument("--github-output", type=Path, required=True)
    verify = sub.add_parser("verify")
    verify.add_argument("--admission", type=Path, required=True)
    verify.add_argument("--zip", type=Path, required=True)
    verify.add_argument("--destination", type=Path, required=True)
    verify.add_argument("--helper", type=Path, required=True)
    verify.add_argument("--receipt", type=Path, required=True)
    verify.add_argument("--github-env", type=Path, required=True)
    pin = sub.add_parser("inspect-pin")
    pin.add_argument("--pin", type=Path, required=True)
    inspect = sub.add_parser("inspect-candidate")
    for option in ("pin", "pr", "commit", "run", "artifact", "zip", "helper"):
        inspect.add_argument("--" + option, type=Path, required=True)
    inspect.add_argument("--functional-fixture", type=Path)
    inspect.add_argument("--jobs", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "inspect-pin":
            record = candidate_inspection_input(read_json(args.pin))
        elif args.command == "inspect-candidate":
            record = inspect_candidate_kit(
                read_json(args.pin), read_json(args.pr), read_json(args.commit),
                read_json(args.run), read_json(args.artifact), args.zip, helper=args.helper,
                functional_fixture=args.functional_fixture,
                jobs=read_json(args.jobs) if args.jobs else None)
        elif args.command == "admit":
            record = admit(read_json(args.run_json), read_json(args.artifacts_json),
                           source_sha=args.source_sha, run_id=args.run_id)
            args.receipt.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
            with args.github_output.open("a", encoding="utf-8") as output:
                output.write(f"artifact_id={record['artifact_id']}\n")
        else:
            record = verify_download(args.zip, read_json(args.admission),
                                     args.destination, helper=args.helper)
            args.receipt.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
            with args.github_env.open("a", encoding="utf-8") as env:
                env.write(f"PLASMA_Z2_KIT_ARTIFACT_PATH={record['kit_path']}\n")
                env.write(f"PLASMA_Z2_KIT_SIDECAR_PATH={record['sidecar_path']}\n")
    except (ArtifactDenied, OSError, ValueError, KeyError, tarfile.TarError) as exc:
        reason = str(exc) if isinstance(exc, ArtifactDenied) else "ARTIFACT_VERIFICATION_FAILED"
        print(json.dumps({"status": "TRUSTED_CI_ARTIFACT_BLOCKED", "reason": reason}),
              file=sys.stderr)
        return 2
    print(json.dumps(record, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
