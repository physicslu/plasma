#!/usr/bin/env python3
"""Reuse completed PR validation for exact merges and reviewed same-PR tree deltas.

Read-only GitHub API; no PR code execution, cache publication or release authority.
An absent, ambiguous or invalid receipt means run the existing validation.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from urllib.parse import urlencode
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = "plasma.merged-validation.v1"
MAX_BYTES = 65536
SHA = re.compile(r"[0-9a-f]{40}\Z")
WORKFLOWS = {
    ".github/workflows/mock-cd.yml": {"full-stack-smoke"},
    ".github/workflows/web-tests.yml": {"test", "e2e", "integration-source"},
    ".github/workflows/python-icpn-sqlite.yml": {"icpn-sqlite"},
    ".github/workflows/python-tests.yml": {"test", "test-integration", "test-ps-ppu"},
    ".github/workflows/z2-ps-release.yml": {"build-ppu-release"},
}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args], text=True, timeout=30).strip()


def identity():
    checkout = git("rev-parse", "HEAD")
    tree = git("rev-parse", "HEAD^{tree}")
    parents = git("show", "-s", "--format=%P", "HEAD").split()
    return checkout, tree, parents


def is_ancestor(older, newer):
    # Unknown objects (shallow checkout) are unproven, never assumed related.
    try:
        git("merge-base", "--is-ancestor", older, newer)
    except subprocess.CalledProcessError:
        return False
    return True


def verify_pr_checkout(pr, checkout, parents):
    """Bind the checkout to GitHub's test merge of this exact PR head.

    The event's base SHA is a snapshot that may be older than the main commit
    GitHub actually merged. The tested base is the first Git parent; accept a
    newer one only when Git proves it descends from the snapshot and is on main.
    """
    require(checkout == os.environ["GITHUB_SHA"], "checkout is not GITHUB_SHA")
    head, snapshot = pr["head"]["sha"], pr["base"]["sha"]
    require(len(parents) == 2 and parents[1] == head,
            f"checkout parents {parents} do not merge PR head {head}")
    base = parents[0]
    require(base == snapshot or (is_ancestor(snapshot, base)
                                 and is_ancestor(base, "refs/remotes/origin/main")),
            f"tested base {base} is not proven main history after event base {snapshot}")


def workflow_path():
    ref = os.environ["GITHUB_WORKFLOW_REF"]
    prefix = os.environ["GITHUB_REPOSITORY"] + "/"
    require(ref.startswith(prefix), "unexpected workflow repository")
    path = ref[len(prefix):].split("@", 1)[0]
    require(path in WORKFLOWS, "workflow is not eligible")
    return path


class IncompleteDistributionEvidence(ValueError):
    """An installed distribution cannot prove its full source-test identity."""


COMPONENT_ONLY_WORKFLOWS = {
    ".github/workflows/python-tests.yml",
    ".github/workflows/z2-ps-release.yml",
}


def runner_identity(path, *, component_only=False):
    # Hosted image and platform must match. For mixed Python jobs also bind
    # installed package metadata (including wheel RECORD hashes) and the
    # interpreter; an external environment delta is a MISS, not assumed equal.
    env = {key: os.environ.get(key, "") for key in
           ("ImageOS", "ImageVersion", "RUNNER_OS", "RUNNER_ARCH")}
    require(all(env.values()), "hosted runner image identity is unavailable")
    if not component_only and path in (".github/workflows/python-tests.yml",
                ".github/workflows/python-icpn-sqlite.yml",
                ".github/workflows/z2-ps-release.yml"):
        rows = []
        for dist in importlib.metadata.distributions():
            name = dist.metadata.get("Name")
            require(isinstance(name, str) and name, "distribution identity is missing")
            record = dist.read_text("RECORD")
            if not isinstance(record, str):
                raise IncompleteDistributionEvidence(f"distribution RECORD is missing: {name}")
            rows.append((name.lower(), dist.version, hashlib.sha256(record.encode()).hexdigest()))
        require(rows, "Python dependency inventory missing")
        env["python"] = sys.version
        env["packages"] = hashlib.sha256(json.dumps(sorted(rows)).encode()).hexdigest()
    return env


def receipt_runner_identity(path):
    # Catalog family reuse relies on reviewed source/test dependencies and
    # current shared regression, not an identical hosted environment.
    # Retain full environment metadata when available for exact promotion.
    if path == CATALOG_WORKFLOW:
        try:
            return runner_identity(path)
        except ValueError:
            return {key: os.environ.get(key, "") for key in
                    ("ImageOS", "ImageVersion", "RUNNER_OS", "RUNNER_ARCH")}
    try:
        return runner_identity(path)
    except IncompleteDistributionEvidence as exc:
        # Controller/PPU candidate promotion verifies the canonical component
        # input key separately. Keep its job provenance even if full test
        # environment identity is unavailable. Never authorize test skipping
        # from this restricted receipt. Exact promotion still uses the
        # existing environment verification, including for Catalog.
        require(path in COMPONENT_ONLY_WORKFLOWS, str(exc))
        print(f"Validation evidence restricted to component promotion: {exc}")
        return {**runner_identity(path, component_only=True), "scope": "component-only"}


def verify_runner_identity(path, observed, *, component_only=False):
    current = runner_identity(path, component_only=component_only)
    require(isinstance(observed, dict)
            and all(observed.get(k) == v for k, v in current.items()),
            "validation runner identity mismatch")
    if component_only:
        require(path in COMPONENT_ONLY_WORKFLOWS, "component-only proof is ineligible")
        restricted = observed == {**current, "scope": "component-only"}
        full = (set(observed) == set(current) | {"python", "packages"}
                and isinstance(observed.get("python"), str)
                and isinstance(observed.get("packages"), str)
                and re.fullmatch(r"[0-9a-f]{64}", observed["packages"]))
        require(restricted or full, "component promotion runner evidence is invalid")
    else:
        require(observed == current, "validation environment mismatch")


def artifact_name(job, attempt):
    return f"plasma-merged-validation-v1-{job}-{attempt}"


CATALOG_WORKFLOW = ".github/workflows/python-icpn-sqlite.yml"


def full_catalog_plan(checkout, base):
    """Record full coverage only from this job's digest-bound prepared plan."""
    try:
        raw = Path(os.environ["CTD_PLAN_FILE"]).read_bytes()
        if hashlib.sha256(raw).hexdigest() != os.environ["CTD_PLAN_SHA256"]:
            return False
        plan = json.loads(raw)
        return (plan["checkout"] == checkout and plan["head"] == checkout
                and plan["base"] == base and plan["mode"] in ("all", "scoped")
                and plan["ignore"] == [] and plan["product_ignore"] == [])
    except (KeyError, ValueError, TypeError, OSError):
        return False


def record(output):
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    pr = event["pull_request"]
    repo = os.environ["GITHUB_REPOSITORY"]
    path, job = workflow_path(), os.environ["GITHUB_JOB"]
    checkout, tree, parents = identity()
    require(os.environ["GITHUB_EVENT_NAME"] == "pull_request" and
            pr["base"]["ref"] == "main" and pr["base"]["repo"]["full_name"] == repo and
            pr["head"]["repo"]["full_name"] == repo and
            job in WORKFLOWS[path], "not an eligible same-repository main PR job")
    verify_pr_checkout(pr, checkout, parents)
    receipt = {"schema": SCHEMA, "repository": repo, "pr": pr["number"],
               "head": parents[1], "base": parents[0], "checkout": checkout, "tree": tree,
               "workflow": path, "workflow_blob": git("rev-parse", "HEAD:" + path),
               "job": job, "run": int(os.environ["GITHUB_RUN_ID"]),
               "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]), "runner": receipt_runner_identity(path)}
    if path == CATALOG_WORKFLOW:
        receipt["catalog_full_regression"] = full_catalog_plan(checkout, parents[0])
    output.write_text(json.dumps(receipt, sort_keys=True) + "\n", encoding="utf-8")


def gh(path):
    return subprocess.check_output(["gh", "api", path], timeout=40)


def verify_zip(content, artifact):
    require(len(content) <= MAX_BYTES and artifact.get("digest") ==
            "sha256:" + hashlib.sha256(content).hexdigest(), "artifact digest mismatch")
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        members = z.infolist()
        require(len(members) == 1 and members[0].filename == "validation.json"
                and not members[0].is_dir() and members[0].file_size <= MAX_BYTES,
                "unexpected evidence members")
        return json.loads(z.read(members[0]))


def verify_run(api, *, repo, path, jobs, pr, base, head, tree, blob, run,
               component_only=False, require_catalog_full=False, previous_pr=False):
    require(run.get("event") == "pull_request" and run.get("status") == "completed"
            and run.get("conclusion") == "success" and run.get("run_attempt") == 1
            and run.get("head_sha") == head and run.get("head_branch") == pr["head"]["ref"]
            and (run.get("repository") or {}).get("full_name") == repo
            and (run.get("head_repository") or {}).get("full_name") == repo
            and str(run.get("path", "")).split("@", 1)[0] == path,
            "ineligible producer run")
    run_id = run["id"]
    require(type(run_id) is int and run_id > 0, "invalid producer run ID")
    root = f"repos/{repo}/actions/runs/{run_id}"
    results = api(root + "/attempts/1/jobs?per_page=100")
    artifacts = api(root + "/artifacts?per_page=100")
    require(results["total_count"] <= 100 and artifacts["total_count"] <= 100,
            "ambiguous producer inventory")
    verified = []
    for name in jobs:
        api_name = "ppu-release / build-ppu-release" if path.endswith("/z2-ps-release.yml") else name
        matching = [j for j in results["jobs"] if j.get("name") == api_name]
        require(len(matching) == 1, "missing or ambiguous producer job")
        j = matching[0]
        require(j.get("status") == "completed" and j.get("conclusion") == "success"
                and j.get("run_id") == run_id and j.get("run_attempt") == 1
                and j.get("head_sha") == head and type(j.get("id")) is int and j["id"] > 0
                and any(s.get("name") == "Upload exact validation evidence"
                        and s.get("conclusion") == "success" for s in j.get("steps", [])),
                "producer job did not pass evidence publication")
        found = [a for a in artifacts["artifacts"] if
                 a.get("name") == artifact_name(name, 1) and not a.get("expired")]
        require(len(found) == 1, "missing or ambiguous evidence artifact")
        artifact = found[0]
        aid = artifact["id"]
        require((artifact.get("workflow_run") or {}).get("id") == run_id
                and (artifact.get("workflow_run") or {}).get("head_sha") == head,
                "evidence artifact run identity mismatch")
        require(type(aid) is int and aid > 0 and
                type(artifact.get("size_in_bytes")) is int and
                0 < artifact["size_in_bytes"] <= MAX_BYTES, "invalid evidence artifact")
        receipt = verify_zip(api(f"repos/{repo}/actions/artifacts/{aid}/zip", binary=True), artifact)
        if previous_pr:
            execution_steps = {
                "full-stack-smoke": "Run ephemeral Plasma full-stack acceptance",
                "test": "Build and source/SSR tests",
                "e2e": "Playwright E2E",
                "integration-source": "Test integration backend Web source contract without building",
                "build-ppu-release": "Run PPU packaging regression tests",
            }
            if path == ".github/workflows/python-tests.yml":
                execution_steps = dict.fromkeys(
                    WORKFLOWS[path], "Run pytest (PS / Python only; PL covered by pl-*.yml)")
            require(name in execution_steps and any(
                s.get("name") == execution_steps[name] and s.get("conclusion") == "success"
                for s in j.get("steps", [])), "historical validation was not executed")
            # The sealed receipt names the historical checkout; verify its
            # tree and both parents against GitHub below, not today's PR base.
            require(isinstance(receipt, dict), "invalid historical receipt")
            base, tree = receipt.get("base"), receipt.get("tree")
            require(all(isinstance(v, str) and SHA.fullmatch(v) for v in (base, tree)),
                    "invalid historical tree identity")
        expected = {"schema": SCHEMA, "repository": repo, "pr": pr["number"],
                    "head": head, "base": base, "tree": tree, "workflow": path,
                    "workflow_blob": blob, "job": name, "run": run_id, "attempt": 1}
        require(isinstance(receipt, dict), "receipt is not an object")
        fields = set(expected) | {"checkout", "runner"}
        if path == CATALOG_WORKFLOW:
            fields.add("catalog_full_regression")
            require(type(receipt.get("catalog_full_regression")) is bool,
                    "Catalog coverage evidence missing")
        require(set(receipt) == fields and all(receipt.get(k) == v for k, v in expected.items()),
                "receipt identity mismatch")
        if require_catalog_full:
            require(path == CATALOG_WORKFLOW and receipt["catalog_full_regression"]
                    and all(any(s.get("name") == step and s.get("conclusion") == "success"
                                for s in j.get("steps", []))
                            for step in ("Run ICPN SQLite pytest suite",
                                         "Run Research and Qualification tests")),
                    "baseline full Catalog tests not accepted")
        if require_catalog_full:
            # Owner-approved CTD-01 scope: exact merged full acceptance plus
            # reviewed dependency/affected-projection checks in the planner.
            # Runner metadata is provenance, not a family-reuse prerequisite.
            # Current transaction/publication and shared Product tests remain.
            require(isinstance(receipt["runner"], dict), "invalid runner provenance")
        else:
            verify_runner_identity(path, receipt["runner"], component_only=component_only)
        checkout = receipt["checkout"]
        require(isinstance(checkout, str) and SHA.fullmatch(checkout), "invalid checkout identity")
        c = api(f"repos/{repo}/git/commits/{checkout}")
        require(c.get("sha") == checkout and c["tree"]["sha"] == tree
                and [p["sha"] for p in c["parents"]] == [base, head],
                "tested Git tree or parents mismatch")
        verified.append({"job": name, "job_id": j["id"], "run_id": run_id,
                         "artifact_id": aid, "digest": artifact["digest"], "checkout": checkout,
                         "pr": pr["number"], "head": head, "base": base, "tree": tree,
                         "workflow": path})
    return verified


def lookup(api, *, repo, path, jobs, checkout, tree, parents, before,
           component_only=False, require_catalog_full=False):
    require(len(parents) == 2 and parents[0] == before and all(SHA.fullmatch(x) for x in
            [checkout, tree, before, *parents]), "not a single PR merge push")
    require(path in WORKFLOWS and jobs and set(jobs) <= WORKFLOWS[path], "ineligible jobs")
    base, head = parents
    matches = api(f"repos/{repo}/commits/{checkout}/pulls?per_page=100")
    prs = [p for p in matches if p.get("merge_commit_sha") == checkout
           and p.get("merged_at") and p.get("base", {}).get("ref") == "main"
           and (p.get("base", {}).get("repo") or {}).get("full_name") == repo
           and (p.get("head", {}).get("repo") or {}).get("full_name") == repo
           and p.get("head", {}).get("sha") == head]
    require(len(matches) < 100 and len(prs) == 1, "no unique merged same-repository PR")
    pr = prs[0]
    # The associated PR list is checked against its authoritative full record.
    actual = api(f"repos/{repo}/pulls/{pr['number']}")
    require(actual.get("merged") is True and actual.get("merge_commit_sha") == checkout
            and actual["head"]["sha"] == head and actual["base"]["ref"] == "main"
            and actual["head"]["repo"]["full_name"] == repo
            and actual["base"]["repo"]["full_name"] == repo, "merged PR record mismatch")
    filename = path.rsplit("/", 1)[-1]
    listing = api(f"repos/{repo}/actions/workflows/{filename}/runs?event=pull_request&head_sha={head}&per_page=100")
    require(listing["total_count"] <= 100, "ambiguous PR run inventory")
    for run in listing["workflow_runs"]:
        try:
            return verify_run(api, repo=repo, path=path, jobs=jobs, pr=actual, base=base,
                              head=head, tree=tree, blob=git("rev-parse", "HEAD:" + path), run=run,
                              component_only=component_only, require_catalog_full=require_catalog_full)
        except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
            # stderr: component promotion callers capture stdout as the cache mode.
            print(f"PR validation run {run.get('id')} rejected: {exc}", file=sys.stderr)
            continue
    raise ValueError("no complete matching PR validation evidence")


def check(jobs, *, component_only=False):
    require(os.environ["GITHUB_EVENT_NAME"] == "push" and
            os.environ["GITHUB_REF"] == "refs/heads/main", "not a main push")
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    checkout, tree, parents = identity()
    require(checkout == os.environ["GITHUB_SHA"] == event["after"] and
            not event.get("forced") and not event.get("deleted"), "unexpected push identity")
    repo, path = os.environ["GITHUB_REPOSITORY"], workflow_path()
    def api(endpoint, binary=False):
        value = gh(endpoint)
        return value if binary else json.loads(value)
    return lookup(api, repo=repo, path=path, jobs=jobs, checkout=checkout, tree=tree,
                  parents=parents, before=event["before"], component_only=component_only)


def previous_pr_evidence(api, *, repo, path, jobs, pr, current, current_run):
    """Reuse original successful jobs only; never mint a new PASS receipt."""
    require(path in (".github/workflows/mock-cd.yml", ".github/workflows/web-tests.yml",
                     ".github/workflows/python-tests.yml", ".github/workflows/z2-ps-release.yml")
            and jobs and set(jobs) <= WORKFLOWS[path], "ineligible active jobs")
    require(pr["base"]["ref"] == "main" and pr["base"]["repo"]["full_name"] == repo
            and pr["head"]["repo"]["full_name"] == repo, "not a same-repository main PR")
    spec = importlib.util.spec_from_file_location(
        "cbo_active", ROOT / ".github/cbo-impact-shadow.py")
    cbo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cbo)
    filename = path.rsplit("/", 1)[-1]
    query = urlencode({"event": "pull_request", "branch": pr["head"]["ref"],
                       "status": "success", "per_page": 30})
    listing = api(f"repos/{repo}/actions/workflows/{filename}/runs?{query}")
    for run in listing["workflow_runs"][:30]:
        try:
            if run["id"] == current_run or not any(
                    p.get("number") == pr["number"] for p in run.get("pull_requests", [])):
                continue
            head = run["head_sha"]
            require(isinstance(head, str) and SHA.fullmatch(head), "invalid prior head")
            evidence = verify_run(api, repo=repo, path=path, jobs=jobs, pr=pr,
                                  base=None, head=head, tree=None,
                                  blob=git("rev-parse", "HEAD:" + path), run=run,
                                  previous_pr=True)
            previous = evidence[0]["checkout"]
            require(all(e["checkout"] == previous and e["tree"] == evidence[0]["tree"]
                        for e in evidence), "historical jobs tested different trees")
            try:
                git("cat-file", "-e", previous + "^{commit}")
            except subprocess.CalledProcessError:
                git("fetch", "--no-tags", "--depth=1", "origin", previous)
            require(git("rev-parse", previous + "^{tree}") == evidence[0]["tree"],
                    "local historical tree mismatch")
            if cbo.active_reuse(previous, current, path, jobs):
                return evidence
        except (ValueError, KeyError, TypeError, OSError, AttributeError,
                subprocess.SubprocessError, zipfile.BadZipFile):
            continue
    raise ValueError("no verified unchanged same-PR test evidence")


def check_previous_pr(jobs):
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    require(os.environ["GITHUB_EVENT_NAME"] == "pull_request"
            and event["action"] == "synchronize", "not a PR synchronize event")
    pr = event["pull_request"]
    checkout, _, parents = identity()
    verify_pr_checkout(pr, checkout, parents)
    repo, path = os.environ["GITHUB_REPOSITORY"], workflow_path()
    def api(endpoint, binary=False):
        raw = gh(endpoint)
        return raw if binary else json.loads(raw)
    return previous_pr_evidence(api, repo=repo, path=path, jobs=jobs, pr=pr,
                                current=checkout, current_run=int(os.environ["GITHUB_RUN_ID"]))


def self_test():
    import unittest
    from unittest.mock import patch

    class Contract(unittest.TestCase):
        def test_missing_distribution_record_restricts_proof_without_skipping_tests(self):
            from types import SimpleNamespace
            base = {"ImageOS": "ubuntu24", "ImageVersion": "fixture",
                    "RUNNER_OS": "Linux", "RUNNER_ARCH": "X64"}
            missing = SimpleNamespace(metadata={"Name": "fixture-no-record"},
                                      version="1", read_text=lambda _: None)
            complete = SimpleNamespace(metadata={"Name": "fixture-complete"},
                                       version="1", read_text=lambda _: "wheel-file,sha256=fixture,1")
            catalog = ".github/workflows/python-icpn-sqlite.yml"
            with patch.dict(os.environ, base), patch.object(
                    importlib.metadata, "distributions", return_value=[missing]):
                for path in COMPONENT_ONLY_WORKFLOWS:
                    receipt = receipt_runner_identity(path)
                    self.assertEqual(receipt, {**base, "scope": "component-only"})
                    verify_runner_identity(path, receipt, component_only=True)
                    with self.assertRaises(IncompleteDistributionEvidence):
                        verify_runner_identity(path, receipt)
                self.assertEqual(receipt_runner_identity(catalog), base)
                with self.assertRaises(IncompleteDistributionEvidence):
                    verify_runner_identity(catalog, base)
                with self.assertRaises(ValueError):
                    verify_runner_identity(catalog, {**base, "scope": "component-only"}, component_only=True)
            with patch.dict(os.environ, base), patch.object(
                    importlib.metadata, "distributions", return_value=[complete]):
                for path in COMPONENT_ONLY_WORKFLOWS:
                    full = receipt_runner_identity(path)
                    verify_runner_identity(path, full)
                    verify_runner_identity(path, full, component_only=True)
                    with self.assertRaises(ValueError):
                        verify_runner_identity(path, {**base, "scope": "component-only"})
                    with self.assertRaises(ValueError):
                        verify_runner_identity(path, {**base, "scope": "unknown"}, component_only=True)
                    with self.assertRaises(ValueError):
                        verify_runner_identity(path, {**full, "ImageVersion": "different"}, component_only=True)

        def test_exact_tree_and_failures(self):
            repo, path = "example/plasma", ".github/workflows/mock-cd.yml"
            base, head, tree, merged, tested, blob = (c * 40 for c in "abcdef")
            job = "full-stack-smoke"
            runner = {"ImageOS": "ubuntu24", "ImageVersion": "fixture", "RUNNER_OS": "Linux", "RUNNER_ARCH": "X64"}
            pr = {"number": 9, "merged": True, "merged_at": "observed", "merge_commit_sha": merged,
                  "base": {"ref": "main", "repo": {"full_name": repo}},
                  "head": {"ref": "agent/test", "sha": head, "repo": {"full_name": repo}}}
            run = {"id": 10, "event": "pull_request", "status": "completed", "conclusion": "success",
                   "run_attempt": 1, "head_sha": head, "head_branch": "agent/test",
                   "repository": {"full_name": repo}, "head_repository": {"full_name": repo}, "path": path}
            j = {"id": 11, "run_id": 10, "run_attempt": 1, "head_sha": head, "name": job, "status": "completed",
                 "conclusion": "success", "steps": [{"name": "Upload exact validation evidence", "conclusion": "success"}]}
            receipt = {"schema": SCHEMA, "repository": repo, "pr": 9, "head": head, "base": base,
                       "checkout": tested, "tree": tree, "workflow": path, "workflow_blob": blob,
                       "job": job, "run": 10, "attempt": 1, "runner": runner}
            out = io.BytesIO()
            with zipfile.ZipFile(out, "w") as z:
                z.writestr("validation.json", json.dumps(receipt))
            content = out.getvalue()
            artifact = {"id": 12, "name": artifact_name(job, 1), "expired": False,
                        "size_in_bytes": len(content), "digest": "sha256:" + hashlib.sha256(content).hexdigest(),
                        "workflow_run": {"id": 10, "head_sha": head}}
            commit = {"sha": tested, "tree": {"sha": tree}, "parents": [{"sha": base}, {"sha": head}]}
            def api(endpoint, binary=False):
                if "/commits/" in endpoint and endpoint.endswith("/pulls?per_page=100"):
                    return [pr]
                if endpoint.endswith("/pulls/9"):
                    return pr
                if "/workflows/" in endpoint:
                    return {"total_count": 1, "workflow_runs": [run]}
                if "/jobs?" in endpoint:
                    return {"total_count": 1, "jobs": [j]}
                if "/artifacts?" in endpoint:
                    return {"total_count": 1, "artifacts": [artifact]}
                if endpoint.endswith("/zip"):
                    return content
                if "/git/commits/" in endpoint:
                    return commit
                self.fail("unexpected API")
            args = dict(repo=repo, path=path, jobs=[job], checkout=merged, tree=tree,
                        parents=[base, head], before=base)
            with patch(__name__ + ".git", return_value=blob), patch(__name__ + ".runner_identity", return_value=runner):
                self.assertEqual(lookup(api, **args)[0]["artifact_id"], 12)
                j["steps"].insert(0, {"name": "Run ephemeral Plasma full-stack acceptance", "conclusion": "success"})
                historical = dict(repo=repo, path=path, jobs=[job], pr=pr, base=None,
                                  head=head, tree=None, blob=blob, run=run, previous_pr=True)
                self.assertEqual(verify_run(api, **historical)[0]["checkout"], tested)
                j["steps"][0]["conclusion"] = "skipped"
                with self.assertRaises(ValueError):
                    verify_run(api, **historical)
                j["steps"][0]["conclusion"] = "success"
                for obj, key, bad in ((run, "head_sha", "0"*40),
                                      (artifact, "name", "missing-evidence"),
                                      (artifact, "expired", True),
                                      (commit, "tree", {"sha": "0"*40}),
                                      (j, "conclusion", "skipped")):
                    old_value = obj[key]
                    obj[key] = bad
                    with self.assertRaises(ValueError):
                        verify_run(api, **historical)
                    obj[key] = old_value
                for obj, key, bad in (
                    (pr, "merged", False), (pr, "merge_commit_sha", "0"*40),
                    (run, "conclusion", "failure"), (run, "run_attempt", 2),
                    (run, "head_repository", {"full_name": "fork/plasma"}),
                    (run, "path", ".github/workflows/other.yml"),
                    (j, "conclusion", "skipped"), (j, "steps", []), (j, "head_sha", "0"*40),
                    (artifact, "workflow_run", {"id": 999, "head_sha": head}),
                    (artifact, "expired", True), (artifact, "digest", "sha256:"+"0"*64),
                    (commit, "tree", {"sha": "0"*40}), (commit, "parents", [{"sha": head}]),
                ):
                    old = obj[key]
                    obj[key] = bad
                    with self.assertRaises(ValueError):
                        lookup(api, **args)
                    obj[key] = old
                with patch(__name__ + ".runner_identity", return_value={**runner, "ImageVersion": "different"}):
                    with self.assertRaises(ValueError):
                        lookup(api, **args)
                for delta in ({"before": head}, {"parents": [base]}, {"tree": "0"*40}):
                    with self.assertRaises(ValueError):
                        lookup(api, **{**args, **delta})
                # Exercise the Catalog-specific coverage requirement with the
                # same verified merged-PR, artifact and runner identities.
                catalog, catalog_job = CATALOG_WORKFLOW, "icpn-sqlite"
                run["path"] = catalog
                j["name"] = catalog_job
                j["steps"] += [{"name": step, "conclusion": "success"} for step in
                               ("Run ICPN SQLite pytest suite", "Run Research and Qualification tests")]
                receipt.update(workflow=catalog, job=catalog_job, catalog_full_regression=True)
                artifact["name"] = artifact_name(catalog_job, 1)
                args.update(path=catalog, jobs=[catalog_job])

                def reseal():
                    nonlocal content
                    stream = io.BytesIO()
                    with zipfile.ZipFile(stream, "w") as z:
                        z.writestr("validation.json", json.dumps(receipt))
                    content = stream.getvalue()
                    artifact.update(size_in_bytes=len(content),
                                    digest="sha256:" + hashlib.sha256(content).hexdigest())

                reseal()
                self.assertEqual(lookup(api, **args, require_catalog_full=True)[0]["artifact_id"], 12)
                with patch(__name__ + ".runner_identity", return_value={**runner, "ImageVersion": "different",
                           "python": "another supported version", "packages": "0" * 64}):
                    self.assertEqual(lookup(api, **args, require_catalog_full=True)[0]["artifact_id"], 12)
                    with self.assertRaises(ValueError):
                        lookup(api, **args)  # Exact component promotion remains strict.
                with patch(__name__ + ".runner_identity", side_effect=IncompleteDistributionEvidence("fixture")):
                    self.assertEqual(lookup(api, **args, require_catalog_full=True)[0]["artifact_id"], 12)
                receipt["catalog_full_regression"] = False
                reseal()
                self.assertEqual(lookup(api, **args)[0]["artifact_id"], 12)
                with self.assertRaises(ValueError):
                    lookup(api, **args, require_catalog_full=True)
                receipt.pop("catalog_full_regression")
                reseal()
                with self.assertRaises(ValueError):
                    lookup(api, **args, require_catalog_full=True)
                receipt["catalog_full_regression"] = True
                reseal()
                j["steps"][-1]["conclusion"] = "skipped"
                with self.assertRaises(ValueError):
                    lookup(api, **args, require_catalog_full=True)

        def test_stale_event_base_records_actual_tested_parent(self):
            import contextlib
            import tempfile
            repo, path = "example/plasma", ".github/workflows/mock-cd.yml"
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                fixture = root / "repo"
                def run(*args):
                    return subprocess.check_output(
                        ["git", "-C", str(fixture), "-c", "user.name=fixture",
                         "-c", "user.email=fixture@example.invalid", *args],
                        text=True, stderr=subprocess.DEVNULL).strip()
                subprocess.run(["git", "init", "-q", str(fixture)], check=True)
                (fixture / path).parent.mkdir(parents=True)
                (fixture / path).write_text("fixture\n", encoding="utf-8")
                run("add", ".")
                run("commit", "-qm", "snapshot")
                snapshot, tree = run("rev-parse", "HEAD"), run("rev-parse", "HEAD^{tree}")
                def commit(message, *parents):
                    return run("commit-tree", tree, "-m", message, *(x for p in parents for x in ("-p", p)))
                base, head = commit("newer main", snapshot), commit("PR head", snapshot)
                rogue = commit("not on main", snapshot)
                run("update-ref", "refs/remotes/origin/main", base)
                event_file, output = root / "event.json", root / "validation.json"

                def attempt(parents, snapshot=snapshot, head_repo=repo, sha=None):
                    checkout = commit("merge", *parents)
                    run("checkout", "-q", "--detach", checkout)
                    output.unlink(missing_ok=True)
                    event_file.write_text(json.dumps({"action": "synchronize", "pull_request": {
                        "number": 9,
                        "base": {"ref": "main", "sha": snapshot, "repo": {"full_name": repo}},
                        "head": {"ref": "agent/test", "sha": head, "repo": {"full_name": head_repo}}}}),
                        encoding="utf-8")
                    env = {"GITHUB_EVENT_PATH": str(event_file), "GITHUB_REPOSITORY": repo,
                           "GITHUB_WORKFLOW_REF": f"{repo}/{path}@refs/pull/9/merge",
                           "GITHUB_JOB": "full-stack-smoke", "GITHUB_EVENT_NAME": "pull_request",
                           "GITHUB_SHA": sha or checkout, "GITHUB_RUN_ID": "10", "GITHUB_RUN_ATTEMPT": "1",
                           "ImageOS": "ubuntu24", "ImageVersion": "fixture",
                           "RUNNER_OS": "Linux", "RUNNER_ARCH": "X64"}
                    log = io.StringIO()
                    with (patch.dict(os.environ, env), patch(__name__ + ".ROOT", fixture),
                          patch.object(sys, "argv", ["evidence", "record", str(output)]),
                          contextlib.redirect_stdout(log)):
                        self.assertEqual(main(), 0)
                    return json.loads(output.read_bytes()) if output.exists() else None, log.getvalue()

                for event_base in (base, snapshot):  # current and stale snapshots
                    receipt, log = attempt([base, head], snapshot=event_base)
                    self.assertEqual((receipt["base"], receipt["head"]), (base, head))
                    self.assertNotIn("::warning", log)
                for case in (dict(parents=[head, base]), dict(parents=[base, rogue]),
                             dict(parents=[rogue, head]), dict(parents=[base]),
                             dict(parents=[base, head], snapshot=rogue),
                             dict(parents=[base, head], snapshot="0" * 40),
                             dict(parents=[base, head], head_repo="fork/plasma"),
                             dict(parents=[base, head], sha="0" * 40)):
                    with self.subTest(case=case):
                        receipt, log = attempt(**case)
                        self.assertIsNone(receipt)
                        self.assertIn("::warning title=Validation receipt not produced::", log)
                run("update-ref", "-d", "refs/remotes/origin/main")
                self.assertIsNone(attempt([base, head])[0])  # main history unavailable

        def test_active_reuse_tree_delta(self):
            spec = importlib.util.spec_from_file_location(
                "cbo_active_test", ROOT / ".github/cbo-impact-shadow.py")
            cbo = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cbo)
            base, head = "a" * 40, "b" * 40
            mock = ".github/workflows/mock-cd.yml"
            web = ".github/workflows/web-tests.yml"
            def change(path, status="M"):
                return (":100644 100644 aaaaaaa bbbbbbb " + status + "\0" + path + "\0").encode()
            for raw, expected in ((b"", True), (change("AGENTS.md"), True),
                                  (change("controller/web/app/page.tsx"), False),
                                  (change("tools/ci/merged-validation-evidence.py"), False),
                                  (change("AGENTS.md", "A"), False),
                                  (change("docs/deployment/z2-ps-installer.md"), False)):
                with patch.object(cbo, "git", return_value=raw):
                    self.assertEqual(cbo.active_reuse(base, head, mock, ["full-stack-smoke"]), expected)
                    self.assertEqual(cbo.active_reuse(base, head, web, ["test", "e2e"]), expected)
                    identical = raw == b""
                    for job in WORKFLOWS[".github/workflows/python-tests.yml"]:
                        self.assertEqual(cbo.active_reuse(base, head, ".github/workflows/python-tests.yml", [job]), identical)
                    self.assertEqual(cbo.active_reuse(base, head, ".github/workflows/z2-ps-release.yml", ["build-ppu-release"]), identical)
                    self.assertFalse(cbo.active_reuse(base, head, mock, ["unreviewed"]))
                    self.assertFalse(cbo.active_reuse(base, head, CATALOG_WORKFLOW, ["icpn-sqlite"]))
            with patch.object(cbo, "git", return_value=b"malformed"):
                self.assertFalse(cbo.active_reuse(base, head, mock, ["full-stack-smoke"]))

        def test_catalog_coverage_requires_digest_bound_full_plan(self):
            import tempfile
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "plan.json"
                base, checkout = "a" * 40, "b" * 40
                plan = {"base": base, "head": checkout, "checkout": checkout,
                        "mode": "all", "ignore": [], "product_ignore": []}
                path.write_text(json.dumps(plan), encoding="utf-8")
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                with patch.dict(os.environ, {"CTD_PLAN_FILE": str(path), "CTD_PLAN_SHA256": digest}):
                    self.assertTrue(full_catalog_plan(checkout, base))
                    self.assertFalse(full_catalog_plan("c" * 40, base))
                    path.write_text(json.dumps({**plan, "ignore": ["changed.py"]}), encoding="utf-8")
                    self.assertFalse(full_catalog_plan(checkout, base))
                    with patch.dict(os.environ, {"CTD_PLAN_SHA256": hashlib.sha256(path.read_bytes()).hexdigest()}):
                        self.assertFalse(full_catalog_plan(checkout, base))
                path.unlink()
                with patch.dict(os.environ, {"CTD_PLAN_FILE": str(path), "CTD_PLAN_SHA256": digest}):
                    self.assertFalse(full_catalog_plan(checkout, base))
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Contract))
    return 0 if result.wasSuccessful() else 1


def inventory(output):
    # Existing static trigger parser already owns the safety classification.
    # Retain raw on: blocks to capture every event's path/branch/type filters;
    # never infer permission to suppress an unreviewed workflow.
    parser = ROOT / "tools/engineering/contracts/plasma_engineering_dispatch_gate1c.py"
    spec = importlib.util.spec_from_file_location("cbo_workflow_inventory", parser)
    require(spec and spec.loader, "existing workflow parser missing")
    audit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)
    directory = ROOT / ".github/workflows"
    paths = sorted([*directory.glob("*.yml"), *directory.glob("*.yaml")])
    decisions = {
        "mock-cd.yml": "reuse-exact-historical-validation",
        "web-tests.yml": "reuse-exact-historical-validation",
        "mock-cd-browser.yml": "preserve-intermittent-site-result",
        "python-tests.yml": "mixed-reuse-source-tests-promote-components",
        "python-icpn-sqlite.yml": "mixed-promote-exact-catalog-or-revalidate",
        "z2-ps-release.yml": "mixed-repack-current-release-preserve-archive",
        "ppu-release.yml": "mixed-promote-runtime-preserve-release-validation",
        "ppu-bootstrap.yml": "preserve-current-sha-bootstrap-archive",
        "control-station-runtime.yml": "preserve-manual-controller-publisher",
        "repository-contracts.yml": "preserve-delta-and-governance",
        "plasma-engineering-runtime-dispatch.yml": "preserve-authority-and-unique-routes",
        "plasma-engineering-dispatch-gate1c-contract.yml": "preserve-safety-audit",
    }
    rows = []
    counts = {}
    for path in paths:
        source = path.read_text(encoding="utf-8")
        row = audit.inspect_workflow(path.name, source)
        events, errors = audit.triggers(source)
        lines = source.splitlines()
        headers = [i for i, line in enumerate(lines) if audit.ON.match(line)]
        route = []
        if len(headers) == 1:
            for index, line in enumerate(lines[headers[0]:]):
                if index and line.strip() and not line[0].isspace() and not line.startswith("#"):
                    break
                route.append(line)
        job_section = source.split("\njobs:\n", 1)
        jobs = re.findall(r"^  ([A-Za-z0-9_-]+):\s*(?:#.*)?$", job_section[1], re.M) if len(job_section) == 2 else []
        disposition = decisions.get(path.name)
        if disposition is None:
            if errors:
                disposition = "preserve-unclassified-review-required"
            elif row["privilege_hints"]:
                disposition = "preserve-protected-workflow"
            elif "push" in events and "pull_request" in events:
                disposition = "preserve-dual-trigger-not-reviewed-for-reuse"
            elif "push" in events:
                disposition = "preserve-push-route"
            elif "pull_request" in events:
                disposition = "preserve-pr-route"
            else:
                disposition = "preserve-manual-scheduled-or-other-event"
        counts[disposition] = counts.get(disposition, 0) + 1
        rows.append({**row, "push_branch_patterns": events.get("push", []),
                     "route_parse_errors": errors, "routing_yaml": "\n".join(route),
                     "job_ids": jobs, "disposition": disposition})
    require(len(rows) == len(paths) and paths and sum(counts.values()) == len(paths),
            "workflow inventory incomplete")
    report = {"schema": "plasma.cbo-workflow-inventory.v1", "tree": git("rev-parse", "HEAD^{tree}"),
              "total": len(rows), "dispositions": counts, "workflows": rows}
    output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print("CBO-1D workflow inventory:", json.dumps({"total": len(rows), "dispositions": counts}, sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("self-test")
    inv = sub.add_parser("inventory")
    inv.add_argument("output", type=Path)
    rec = sub.add_parser("record")
    rec.add_argument("output", type=Path)
    chk = sub.add_parser("check")
    chk.add_argument("jobs", nargs="+")
    chk.add_argument("--previous-pr", action="store_true")
    args = parser.parse_args()
    if args.command == "self-test":
        return self_test()
    if args.command == "inventory":
        inventory(args.output)
        return 0
    if args.command == "record":
        try:
            record(args.output)
        except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
            # Still fail-closed: no receipt means main runs the full validation.
            reason = " ".join(str(exc).split()).replace("%", "%25")
            print(f"::warning title=Validation receipt not produced::Validation evidence unavailable: {reason}")
        return 0
    try:
        evidence = check_previous_pr(args.jobs) if args.previous_pr else check(args.jobs)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        print(f"Validation reuse MISS: {exc}")
        evidence = []
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write("reuse=" + ("true" if evidence else "false") + "\n")
    if evidence:
        kind = "same-PR CBO Active REUSE" if args.previous_pr else "merged PR evidence"
        summary = f"Validated {kind} (original provenance retained):\n" + json.dumps(evidence, indent=2)
        print(summary)
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            out.write(summary + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
