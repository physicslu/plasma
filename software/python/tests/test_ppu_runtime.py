from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "ppu-runtime.py"
SPEC = importlib.util.spec_from_file_location("ppu_runtime", SCRIPT)
assert SPEC and SPEC.loader
runtime = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runtime)


def test_build_runtime_creates_server_gateway_helper_zipapp_without_catalog(tmp_path: Path) -> None:
    output = tmp_path / "runtime"
    result = runtime.build_runtime(repo_root=ROOT, output_dir=output)

    assert result == output.resolve()
    app = output / "ppu" / "ppu.pyz"
    assert app.is_file()
    import zipfile
    with zipfile.ZipFile(app) as archive:
        assert "plasma_server/time_sync.py" in archive.namelist()
    assert (output / "ppu" / "THIRD_PARTY_LICENSES" / "PyYAML.txt").is_file()
    # OPF S5 / PR-C1: no Catalog / IC Support data ships in the PPU runtime.
    assert not (output / "data").exists()

    manifest = json.loads((output / "ppu-runtime.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 1
    assert manifest["role"] == "ppu"
    assert set(manifest["processes"]) == {"server", "gateway", "runtime_activation_helper"}
    assert manifest["processes"]["runtime_activation_helper"]["privilege_boundary"] == "restart-plasma-server-only"
    assert manifest["packaging"] == {"python": "python-zipapp"}
    assert "data" not in manifest
    assert manifest["hardware_boundary"] == {
        "loads_fpga": False,
        "accesses_pl": False,
        "changes_target_power": False,
        "programs_real_ic": False,
    }

    for command, expected in (
        ("server", "Plasma multi-site programming server"),
        ("gateway", "Plasma browser REST gateway"),
        ("runtime-activation-helper", "Plasma bounded runtime activation helper"),
    ):
        completed = subprocess.run(
            [sys.executable, str(app), command, "--help"],
            cwd=tmp_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
        )
        assert completed.returncode == 0, completed.stderr
        assert expected in completed.stdout


def test_packaged_opf_contract_imports_from_isolated_zipapp(tmp_path: Path) -> None:
    """Regression: the real Z2 release failed after activation without plasma_opf."""
    output = tmp_path / "runtime"
    runtime.build_runtime(repo_root=ROOT, output_dir=output)
    app = output / "ppu" / "ppu.pyz"
    probe = (
        "import sys; "
        f"sys.path.insert(0, {str(app)!r}); "
        "from plasma_opf import TimeoutPolicy, OPF_PROGRAMMING_SCHEMA; "
        "assert OPF_PROGRAMMING_SCHEMA == 'plasma.opf.programming.v1'; "
        "assert TimeoutPolicy(5000, 12000).default_timeout_ms == 5000; "
        "from plasma_opf.profile_v2 import parse_profile_v2; "
        "from plasma_interfaces.eeprom_24c import Eeprom24cProvider; "
        "from plasma_interfaces.axi_iic import IicProgrammingSession; "
        "from plasma_interfaces.pin_router import load_library, validate_armv7_library; "
        "assert Eeprom24cProvider.__module__.startswith('plasma_interfaces.')"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", probe], cwd=tmp_path,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_runtime_validator_rejects_missing_opf_contract(tmp_path: Path) -> None:
    import zipfile

    output = tmp_path / "runtime"
    runtime.build_runtime(repo_root=ROOT, output_dir=output)
    app = output / "ppu" / "ppu.pyz"
    damaged = tmp_path / "damaged.pyz"
    with zipfile.ZipFile(app) as source, zipfile.ZipFile(damaged, "w") as dest:
        for item in source.infolist():
            if item.filename not in {"plasma_opf/__init__.py", "plasma_opf/contract.py"}:
                dest.writestr(item, source.read(item.filename))
    damaged.replace(app)
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c",
         f"import sys; sys.path.insert(0, {str(app)!r}); import plasma_opf.contract"],
        cwd=tmp_path, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode != 0 and "No module named 'plasma_opf.contract'" in result.stderr
    with pytest.raises(runtime.PPURuntimePackagingError, match="plasma_opf"):
        runtime.validate_runtime(output)


def test_runtime_builder_refuses_to_overwrite_output(tmp_path: Path) -> None:
    output = tmp_path / "runtime"
    output.mkdir()
    with pytest.raises(runtime.PPURuntimePackagingError, match="refusing to overwrite"):
        runtime.build_runtime(repo_root=ROOT, output_dir=output)


def test_validate_runtime_rejects_missing_app(tmp_path: Path) -> None:
    output = tmp_path / "runtime"
    runtime.build_runtime(repo_root=ROOT, output_dir=output)
    (output / "ppu" / "ppu.pyz").unlink()
    with pytest.raises(runtime.PPURuntimePackagingError, match="ppu.pyz"):
        runtime.validate_runtime(output)


def test_validate_runtime_rejects_open_hardware_boundary(tmp_path: Path) -> None:
    output = tmp_path / "runtime"
    runtime.build_runtime(repo_root=ROOT, output_dir=output)
    manifest_path = output / "ppu-runtime.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["hardware_boundary"]["accesses_pl"] = True
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(runtime.PPURuntimePackagingError, match="hardware boundary"):
        runtime.validate_runtime(output)


def test_zipapp_contains_no_catalog_only_module(tmp_path: Path) -> None:
    import zipfile

    output = tmp_path / "runtime"
    runtime.build_runtime(repo_root=ROOT, output_dir=output)
    with zipfile.ZipFile(output / "ppu" / "ppu.pyz") as archive:
        names = set(archive.namelist())
    assert not names & set(runtime.CATALOG_ONLY_MODULES)
    # Controller observation persistence, Profile editing and Manager recovery
    # are not PPU product inputs. The PPU still owns its own local Job state.
    assert not any(name.startswith("plasma_manager/") for name in names)
    assert "plasma_web/catalog_sqlite_repository/__init__.py" not in names
    assert "plasma_web/catalog_sqlite_selector.py" not in names
    # Product Mock is not a Demo harness: preserve the current installed closure.
    mock_members = {
        "plasma_core/mock_flash/__init__.py",
        "plasma_core/mock_image_store/__init__.py",
        "plasma_core/mock_profile/__init__.py",
        "plasma_core/mock_profile_io/__init__.py",
        "plasma_interfaces/mock/__init__.py",
        "plasma_server/mock_ppu/__init__.py",
        "plasma_server/mock_fleet_role/__init__.py",
        "plasma_server/mock_resources/__init__.py",
        "plasma_web/configured_mock_provider/__init__.py",
        "plasma_web/mock_runtime_settings/__init__.py",
        "plasma_web/shared_image_mock_provider/__init__.py",
    }
    assert mock_members <= names, mock_members - names
    with zipfile.ZipFile(output / "ppu/ppu.pyz") as archive:
        for package in runtime.PPU_SHARED_PACKAGES:
            logical = package.replace(".", "/")
            relative = logical + "/__init__.py"
            assert logical + ".py" not in names
            assert not (ROOT / "software/python" / (logical + ".py")).exists()
            assert archive.read(relative) == (ROOT / "software/mock/src" / relative).read_bytes()
        for package in ("plasma_server/mock_ppu", "plasma_server/mock_fleet_role"):
            relative = package + "/__main__.py"
            assert archive.read(relative) == (ROOT / "software/mock/src" / relative).read_bytes()
    probe = """import sys\nfrom plasma_core import ErrorCode, PlasmaError, JobRequest\nfrom plasma_core.errors import ErrorCode as ExpectedErrorCode\nfrom plasma_core import mock_flash, mock_image_store, mock_profile, mock_profile_io\nfrom plasma_interfaces import MockInterface\nfrom plasma_interfaces import mock\nfrom plasma_server import mock_ppu, mock_fleet_role, mock_resources\nassert MockInterface is mock.MockInterface\nassert all(m.__file__.startswith(sys.path[0]) for m in (mock, mock_ppu, mock_fleet_role, mock_resources))\nassert ErrorCode is ExpectedErrorCode\nassert all(m.__file__.startswith(sys.path[0]) for m in (mock_flash, mock_image_store, mock_profile, mock_profile_io))\n"""
    subprocess.run([sys.executable, "-I", "-S", "-B", "-c",
                    f"import sys; sys.path.insert(0, {str(output / 'ppu/ppu.pyz')!r}); exec({probe!r})"],
                   cwd=tmp_path, check=True, timeout=30)
    for module in ("plasma_server.mock_ppu", "plasma_server.mock_fleet_role"):
        cli = subprocess.run([sys.executable, "-I", "-S", "-B", "-c",
                              f"import sys, runpy; sys.path.insert(0, {str(output / 'ppu/ppu.pyz')!r}); sys.argv = [{module!r}, '--help']; runpy.run_module({module!r}, run_name='__main__')"],
                             cwd=tmp_path, check=True, capture_output=True, text=True, timeout=30)
        assert "usage:" in cli.stdout
    assert not any(name.startswith("demo/") or Path(name).name in
                   {"mock-cd.py", "mock-cd-browser-stack.py", "render-build.sh", "render-start.sh"}
                   for name in names)
    # Independently discover every Research module: none is shipped, under any path.
    research = {path.name for path in (ROOT / "catalog").rglob("*.py")
                if "tests" not in path.relative_to(ROOT / "catalog").parts}
    assert {"stm32f7_qualification.py", "programming_qualification.py", "ic_support.py"} <= research
    assert not [n for n in names if n.split("/", 1)[0] == "catalog" or Path(n).name in research]
    assert not [n for n in names if n.startswith("data/")]
    # Every excluded module really exists in source (the list cannot rot silently).
    for relative in runtime.CATALOG_ONLY_MODULES:
        if relative.endswith("/__init__.py"):
            source_root = ROOT / "controller/storage/src"
            prefix = relative.removesuffix("/__init__.py")
            assert not (ROOT / "software/python" / (prefix + ".py")).exists()
            assert not any(name == prefix + ".py" or name.startswith(prefix + "/") for name in names)
        else:
            source_root = ROOT / "software/python"
        assert (source_root / relative).is_file(), relative


_CATALOG_ENV = ("PLASMA_IC_SUPPORT_ROOT", "PLASMA_DEVICE_CATALOG_MANIFEST")


def test_enabled_openocd_site_starts_from_catalog_free_runtime(tmp_path: Path) -> None:
    """Inverse of the historical Z2 D6 regression: with no Catalog data, no
    Catalog modules in the zipapp and no Catalog environment, an enabled
    non-mock Site still starts (OPF S5: Catalog is never a Runtime dependency)."""
    output = tmp_path / "runtime"
    runtime.build_runtime(repo_root=ROOT, output_dir=output)
    config = tmp_path / "ppu.yaml"
    config.write_text(
        "ppu: {id: z2-test, facility_id: lab, model: PYNQ-Z2, display_name: Z2}\n"
        f"server: {{output_root: {tmp_path / 'out'}, log_root: {tmp_path / 'log'}}}\n"
        "sites:\n"
        '  - {id: 2, enabled: true, interface: "openocd", target: "STM32F103C8T6"}\n',
        encoding="utf-8",
    )
    probe = (
        "import json, sys\n"
        "from plasma_core.config import load_config\n"
        "from plasma_server.site_manager import SiteManager\n"
        "import plasma_web.gateway_phase3, plasma_web.runtime_activation_helper\n"
        "manager = SiteManager(load_config(sys.argv[1]))\n"
        "catalog = sorted(m for m in sys.modules if m.split('.')[-1] in sys.argv[2].split(','))\n"
        "assert plasma_web.gateway_phase3.__file__.startswith(sys.path[0]), plasma_web.gateway_phase3.__file__\n"
        "print(json.dumps({'sites': sorted(manager.interfaces), 'catalog': catalog}))\n"
    )
    names = ",".join(Path(m).parent.name if Path(m).name == "__init__.py" else Path(m).stem
                     for m in runtime.CATALOG_ONLY_MODULES)
    environment = {"PATH": "/usr/bin:/bin"}
    assert not set(_CATALOG_ENV) & set(environment)
    completed = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c",
         f"import sys; sys.path.insert(0, {str(output / 'ppu' / 'ppu.pyz')!r}); exec({probe!r})",
         str(config), names],
        cwd=tmp_path, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout.strip().splitlines()[-1]) == {"sites": [2], "catalog": []}


def test_validate_runtime_accepts_runtime_without_catalog_manifest_section(tmp_path: Path) -> None:
    output = tmp_path / "runtime"
    runtime.build_runtime(repo_root=ROOT, output_dir=output)
    assert runtime.validate_runtime(output)["role"] == "ppu"


def test_component_cache_cold_warm_cross_commit_and_corruption(tmp_path: Path, monkeypatch) -> None:
    cache_path = ROOT / "tools/ci/component-artifact-cache.py"
    spec = importlib.util.spec_from_file_location("ppu_component_cache_test", cache_path)
    assert spec and spec.loader
    cache = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cache)
    # Real producer bytes and canonical validator; test fixture does not
    # publish anything into GitHub Actions or formal product storage.
    inputs = cache.ppu_inputs(ROOT)
    for package in runtime.PPU_SHARED_PACKAGES:
        logical = package.replace(".", "/")
        assert "software/mock/src/" + logical + "/__init__.py" in inputs["files"]
        assert "software/python/" + logical + ".py" not in inputs["files"]
    cold = tmp_path / "cold"
    runtime.build_runtime(repo_root=ROOT, output_dir=cold)
    # Use real commits in an isolated Git repository populated with exactly
    # the source closure. Prove the production identity function does not
    # invalidate on an unrelated commit (nor on an excluded Catalog module).
    import shutil
    repo = tmp_path / "repo"
    repo.mkdir()
    for name, record in inputs["directories"].items():
        path = repo / name
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(record["mode"])
    for name in inputs["files"]:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, path)
    excluded = repo / "catalog/research/ic_support.py"
    families = [repo / name for name in
                ("catalog/qualification/stm32f7_qualification.py", "catalog/qualification/stm32g4_qualification.py",
                 "catalog/catalog_engineering_repository.py")]
    for path in (excluded, *families):
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / path.relative_to(repo), path)
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()
    git("init", "-q")
    git("config", "user.name", "Component fixture")
    git("config", "user.email", "component@example.invalid")
    git("add", "-A")
    git("commit", "-qm", "cold")
    producer = git("rev-parse", "HEAD")
    inputs = cache.ppu_inputs(repo)
    (repo / "unrelated.md").write_text("changed unrelated input")
    excluded.write_text("# changed excluded Catalog module\n")
    for family in families:
        family.write_text("# changed source-only family qualification\n")
    git("add", "-A")
    git("commit", "-qm", "warm")
    consumer = git("rev-parse", "HEAD")
    assert producer != consumer
    warm_inputs = cache.ppu_inputs(repo)
    assert cache.key_for(inputs) == cache.key_for(warm_inputs)
    sealed = tmp_path / "sealed"
    identity = dict(source_sha=producer, repository="physicslu/plasma", run_id=1, run_attempt=1)
    receipt = cache.seal(cold, sealed, inputs, **identity)
    warm = tmp_path / "warm"
    monkeypatch.setattr(runtime, "build_runtime", lambda **kw: pytest.fail("warm path rebuilt"))
    # Exercise the same restore route used by the workflow with an isolated
    # API fixture. GitHub response authenticity itself is not mocked as a
    # production claim; actual Actions main publication remains separate.
    import io
    import zipfile
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w") as stream:
        for name in ("receipt.json", "payload.tar"):
            stream.write(sealed / name, arcname=name)
    content = bundle.getvalue()
    name = cache.artifact_name(cache.PPU, cache.key_for(warm_inputs))
    item = {"name": name, "id": 2, "expired": False, "digest": "sha256:" + cache.digest(content),
            "size_in_bytes": len(content), "workflow_run": {"id": 1, "head_sha": producer}}
    run = {"id": 1, "status": "completed", "conclusion": "success", "head_branch": "main",
           "event": "push", "head_repository": {"full_name": identity["repository"]},
           "repository": {"full_name": identity["repository"]},
           "path": ".github/workflows/z2-ps-release.yml", "head_sha": producer, "run_attempt": 1}
    def api(*args):
        if args[0] == "--method":
            return cache.encoded({"total_count": 1, "artifacts": [item]})
        if args[0].endswith("/runs/1"):
            return cache.encoded(run)
        if args[0].endswith("/artifacts/2/zip"):
            return content
        pytest.fail(f"unexpected API call {args!r}")
    monkeypatch.setattr(cache, "gh", api)
    assert cache.restore(repo, warm_inputs, warm, tmp_path / "restored.json", identity["repository"])
    restored = json.loads((tmp_path / "restored.json").read_text())
    assert restored.pop("restored_artifact_id") == 2
    assert restored == receipt
    run["event"] = "pull_request"
    assert not cache.restore(repo, warm_inputs, tmp_path / "untrusted", tmp_path / "no.json", identity["repository"])
    run["event"] = "push"
    item["digest"] = "sha256:" + "0"*64
    with pytest.raises(cache.CacheError, match="trusted Actions artifact digest mismatch"):
        cache.restore(repo, warm_inputs, tmp_path / "bad-zip", tmp_path / "bad.json", identity["repository"])
    assert not (tmp_path / "bad-zip").exists()
    # Mutate a genuinely copied product file and commit it: a new key is required.
    product = repo / "software/python/plasma_core/errors.py"
    product.write_bytes(product.read_bytes() + b"\n# component input change\n")
    git("add", "-A")
    git("commit", "-qm", "changed runtime")
    changed_key = cache.key_for(cache.ppu_inputs(repo))
    assert changed_key != cache.key_for(inputs)
    shared = repo / "software/mock/src/plasma_web/mock_runtime_settings/__init__.py"
    shared.write_bytes(shared.read_bytes() + b"\n# mapped shared Mock input change\n")
    git("add", "-A")
    git("commit", "-qm", "changed shared Mock runtime")
    assert cache.key_for(cache.ppu_inputs(repo)) != changed_key
    assert cache.tree_records(warm) == cache.tree_records(cold)
    # A different release commit is not a different component input. The
    # actual full checkout SHA remains a distinct producer receipt field.
    assert cache.key_for(inputs) == receipt["build_inputs_sha256"]
    with pytest.raises(cache.CacheError, match="identity mismatch"):
        cache.unpack(sealed, tmp_path / "wrong-producer", inputs,
                     **dict(identity, source_sha="b" * 40))
    changed = {**inputs, "target": "linux-x86_64"}
    with pytest.raises(cache.CacheError, match="identity mismatch"):
        cache.unpack(sealed, tmp_path / "wrong-target", changed, **identity)
    changed = {**inputs, "files": {**inputs["files"], "synthetic.py": {"sha256": "0"*64, "mode": 420}}}
    assert cache.key_for(changed) != cache.key_for(inputs)
    with pytest.raises(cache.CacheError, match="identity mismatch"):
        cache.unpack(sealed, tmp_path / "stale-input", changed, **identity)
    with (sealed / "payload.tar").open("ab") as stream:
        stream.write(b"corruption")
    with pytest.raises(cache.CacheError, match="digest mismatch"):
        cache.unpack(sealed, tmp_path / "corrupt", inputs, **identity)
    assert not (tmp_path / "corrupt").exists()


def test_component_cache_rejects_untrusted_producer_runs() -> None:
    cache_path = ROOT / "tools/ci/component-artifact-cache.py"
    spec = importlib.util.spec_from_file_location("ppu_component_cache_trust_test", cache_path)
    assert spec and spec.loader
    cache = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cache)
    repository = "physicslu/plasma"
    run = {"status": "completed", "conclusion": "success", "head_branch": "main",
           "event": "push", "head_repository": {"full_name": repository},
           "repository": {"full_name": repository}, "path": ".github/workflows/z2-ps-release.yml",
           "head_sha": "a"*40, "run_attempt": 1}
    assert cache.trusted_run(run, repository, cache.PPU)
    for change in ({"event": "pull_request"}, {"head_branch": "agent/pr"},
                   {"conclusion": "failure"}, {"status": "in_progress"},
                   {"head_repository": {"full_name": "other/plasma"}},
                   {"path": ".github/workflows/mock-cd.yml"}):
        assert not cache.trusted_run({**run, **change}, repository, cache.PPU)


@pytest.mark.parametrize("component", ["icpn-catalog", "controller-wheel-inputs", "controller-wheelhouse", "ppu-runtime"])
def test_component_promotion_preserves_original_sealed_bytes_and_trusted_publisher(tmp_path: Path, monkeypatch, component) -> None:
    import io
    import types
    import zipfile

    spec = importlib.util.spec_from_file_location(
        "catalog_promotion_test", ROOT / "tools/ci/component-artifact-cache.py")
    assert spec and spec.loader
    cache = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cache)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture",
                    "-c", "user.email=fixture@example.invalid", "commit",
                    "--allow-empty", "-qm", "main"], check=True)
    publisher = cache.git(repo, "rev-parse", "HEAD").decode().strip()
    monkeypatch.setattr(cache, "ROOT", repo)
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_RUN_ID", "22")
    repository = "physicslu/plasma"
    monkeypatch.setenv("GITHUB_REPOSITORY", repository)
    # Synthetic payload deliberately does not claim actual component qualification.
    # The real CI candidate/consumer continue using the canonical verifier.
    cold = tmp_path / "cold"
    cold.mkdir()
    (cold / "product.sqlite3").write_bytes(b"fixture snapshot")
    (cold / "product-revision.json").write_text("{}")
    checked = []
    def verify(payload, actual_component, **kwargs):
        assert actual_component == component
        assert cache.tree_records(payload) == cache.tree_records(cold)
        checked.append(payload)
    monkeypatch.setattr(cache, "verify_component", verify)
    inputs = {"component": component, "target": "fixture", "fixture": "exact"}
    workflow, job_name, upload_step, candidate_name = cache.PROMOTION_JOBS[component]
    origin = {"job": job_name, "job_id": 11, "run_id": 10, "artifact_id": 12,
              "digest": "sha256:" + "1"*64, "checkout": "a"*40,
              "pr": 9, "head": "b"*40, "base": "c"*40, "tree": "d"*40, "workflow": workflow}
    monkeypatch.setattr(cache, "load_script", lambda *args: types.SimpleNamespace(
        workflow_path=lambda: workflow,
        check=lambda jobs, *, component_only=False: [origin] if (
            jobs == [job_name] and component_only == (component != cache.CATALOG)
        ) else pytest.fail("unexpected jobs or proof scope")))
    sealed = tmp_path / "original"
    receipt = cache.seal(cold, sealed, inputs, source_sha=origin["checkout"],
                         repository=repository, run_id=10, run_attempt=1)
    def zip_bytes(folder):
        bundle = io.BytesIO()
        with zipfile.ZipFile(bundle, "w") as stream:
            for file in sorted(folder.iterdir()):
                stream.write(file, arcname=file.name)
        return bundle.getvalue()
    candidate = zip_bytes(sealed)
    artifact = {"id": 13, "name": candidate_name, "expired": False,
                "size_in_bytes": len(candidate), "digest": "sha256:" + cache.digest(candidate),
                "workflow_run": {"id": 10, "head_sha": origin["head"]}}
    job = {"id": 11, "steps": [{"name": upload_step, "conclusion": "success"}]}
    def api(*args):
        url = args[0]
        if url.endswith("/attempts/1/jobs?per_page=100"):
            return cache.encoded({"total_count": 1, "jobs": [job]})
        if url.endswith("/runs/10/artifacts?per_page=100"):
            return cache.encoded({"total_count": 1, "artifacts": [artifact]})
        if url.endswith("/artifacts/13/zip"):
            return candidate
        pytest.fail(f"unexpected promotion API {args!r}")
    monkeypatch.setattr(cache, "gh", api)
    output, report, envelope = (tmp_path / x for x in ("payload", "report.json", "promoted"))
    # Negative paths must not expose any partial output or authorize skip.
    for changed, expected in (({**inputs, "fixture": "different"}, "identity mismatch"),):
        with pytest.raises(cache.CacheError, match=expected):
            cache.promote_component(repo, changed, output, report, envelope)
        assert not any(p.exists() for p in (output, report, envelope))
    old_digest = artifact["digest"]
    artifact["digest"] = "sha256:" + "0"*64
    with pytest.raises(cache.CacheError, match="digest mismatch"):
        cache.promote_component(repo, inputs, output, report, envelope)
    artifact["digest"] = old_digest
    job["steps"][0]["conclusion"] = "skipped"
    with pytest.raises(cache.CacheError, match="upload was not successful"):
        cache.promote_component(repo, inputs, output, report, envelope)
    job["steps"][0]["conclusion"] = "success"
    assert cache.promote_component(repo, inputs, output, report, envelope)
    assert (envelope / "receipt.json").read_bytes() == (sealed / "receipt.json").read_bytes()
    assert (envelope / "payload.tar").read_bytes() == (sealed / "payload.tar").read_bytes()
    assert cache.tree_records(output) == cache.tree_records(cold)
    promotion = json.loads((envelope / "promotion.json").read_text())
    assert promotion["component"] == component
    assert promotion["origin"] == origin
    assert promotion["publisher_source_sha"] == publisher
    assert json.loads(report.read_text()) == {**receipt, "promotion": promotion}
    # A later cache restore trusts the completed main publisher, not the PR.
    promoted = zip_bytes(envelope)
    item = {"id": 23, "name": cache.artifact_name(component, cache.key_for(inputs)),
            "expired": False, "size_in_bytes": len(promoted), "digest": "sha256:" + cache.digest(promoted),
            "workflow_run": {"id": 22, "head_sha": publisher}}
    run = {"id": 22, "head_sha": publisher, "run_attempt": 1, "status": "completed",
           "conclusion": "success", "head_branch": "main", "event": "push",
           "repository": {"full_name": repository}, "head_repository": {"full_name": repository},
           "path": workflow}
    def restore_api(*args):
        if args[0] == "--method" and "/workflows/" in args[2]:
            runs = [run] if f"head_sha={publisher}" in args else []
            return cache.encoded({"total_count": len(runs), "workflow_runs": runs})
        if args[0] == "--method" or args[0].endswith("/runs/22/artifacts?per_page=100"):
            return cache.encoded({"total_count": 1, "artifacts": [item]})
        if args[0].endswith("/runs/22"):
            return cache.encoded(run)
        if args[0].endswith("/artifacts/23/zip"):
            return promoted
        pytest.fail(f"unexpected restore API {args!r}")
    monkeypatch.setattr(cache, "gh", restore_api)
    warm = tmp_path / "warm"
    assert cache.restore(repo, inputs, warm, tmp_path / "warm.json", repository)
    assert cache.tree_records(warm) == cache.tree_records(cold)
    assert json.loads((tmp_path / "warm.json").read_text()) == {
        **receipt, "promotion": promotion, "restored_artifact_id": 23}
    assert len(checked) >= 3
    run["event"] = "pull_request"
    assert not cache.restore(repo, inputs, tmp_path / "untrusted", tmp_path / "no.json", repository)
    run["event"] = "push"
    if component == cache.CATALOG:
        other_runner = {**inputs, "fixture": "different consumer toolchain"}
        exact = tmp_path / "exact"
        preflight = dict(expected_main_sha=publisher)
        assert cache.restore(repo, other_runner, exact, tmp_path / "exact.json", repository, **preflight)
        assert cache.tree_records(exact) == cache.tree_records(cold)
        assert not cache.restore(repo, other_runner, tmp_path / "different", tmp_path / "different.json", repository)
        item["expired"] = True
        assert not cache.restore(repo, other_runner, tmp_path / "expired", tmp_path / "expired.json",
                                 repository, **preflight)
        item["expired"] = False
        item["name"] = cache.artifact_name(component, "0" * 64)
        with pytest.raises(cache.CacheError, match="identity mismatch"):
            cache.restore(repo, other_runner, tmp_path / "mismatch", tmp_path / "mismatch.json",
                          repository, **preflight)
        assert not any((tmp_path / name).exists() for name in ("different", "expired", "mismatch"))
        item["name"] = cache.artifact_name(component, cache.key_for(inputs))
        # A non-Catalog successor did not run this workflow. Reuse only an
        # authenticated previous artifact with the complete exact input key.
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c",
                        "user.email=fixture@example.invalid", "commit", "--allow-empty", "-qm",
                        "unrelated main change"], check=True)
        successor = cache.git(repo, "rev-parse", "HEAD").decode().strip()
        same = tmp_path / "same-inputs"
        same_receipt = tmp_path / "same-inputs.json"
        assert cache.restore(repo, inputs, same, same_receipt, repository, expected_main_sha=successor)
        assert cache.tree_records(same) == cache.tree_records(cold)
        assert json.loads(same_receipt.read_text())["promotion"]["publisher_source_sha"] == publisher
        missing, missing_receipt = tmp_path / "changed-inputs", tmp_path / "changed-inputs.json"
        assert not cache.restore(repo, other_runner, missing, missing_receipt, repository,
                                 expected_main_sha=successor)
        assert not missing.exists() and not missing_receipt.exists()
        item["digest"] = "sha256:" + "0" * 64
        with pytest.raises(cache.CacheError, match="trusted Actions artifact digest mismatch"):
            cache.restore(repo, inputs, missing, missing_receipt, repository, expected_main_sha=successor)
        assert not missing.exists() and not missing_receipt.exists()
        with pytest.raises(cache.CacheError, match="base must equal the exact checkout SHA"):
            cache.restore(repo, inputs, missing, missing_receipt, repository, **preflight)
    for invalid in ({**promotion, "publisher_run_id": 999},
                    {**promotion, "origin": {**origin, "checkout": "0"*40}},
                    {**promotion, "payload_sha256": "0"*64},
                    {**promotion, "component": "console-product"}):
        with pytest.raises(cache.CacheError, match="promotion .* identity mismatch"):
            cache.promoted_component_origin(invalid, receipt, run, repository)



def test_runtime_rejects_non_arm_pin_router_library(tmp_path):
    output = tmp_path / "runtime"
    runtime.build_runtime(repo_root=ROOT, output_dir=output)
    library = output / runtime.PIN_ROUTER_LIBRARY
    library.parent.mkdir()
    library.write_bytes(b"not-an-arm-elf")
    with pytest.raises(runtime.PPURuntimePackagingError, match="PIN_ROUTER_ARM_ELF_INVALID"):
        runtime.validate_runtime(output)
