"""The same logical Controller sources must be counted across a physical move."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location("controller_source_loc", ROOT / "tools/diagnostics/controller-source-loc.py")
assert SPEC and SPEC.loader
tool = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tool)


def test_inventory_counts_original_and_relocated_paths_equivalently(monkeypatch):
    pairs = {
        "software/python/tests/test_manager_persistence_schema.py": "controller/manager/tests/test_manager_persistence_schema.py",
        "software/python/plasma_manager/programming.py": "controller/manager/src/plasma_manager/programming.py",
        "software/python/plasma_manager/persistence.py": "controller/manager/src/plasma_manager/persistence.py",
        "software/web/app/page.tsx": "controller/web/app/page.tsx",
        "software/web/app/api/manager/manager-bff.ts": "controller/bff/src/manager-bff.ts",
        "software/web/app/public-demo-session.ts": "controller/bff/src/public-demo-session.ts",
        "software/web/tests/example.test.mjs": "controller/integration/tests/example.test.mjs",
        "software/web/tests/mock.test.mjs": "demo/tests/mock.test.mjs",
        "scripts/control-station-runtime.py": "controller/packaging/tools/control-station-runtime.py",
        "scripts/control-station-wheelhouse.py": "controller/utilities/install/control-station-wheelhouse.py",
        "packaging/macos/run-manager.sh": "controller/packaging/macos/run-manager.sh",
        "scripts/render-start.sh": "demo/tools/render-start.sh",
    }
    trees = {"old": set(pairs), "new": set(pairs.values())}

    def git(*args):
        if args[0] == "rev-parse":
            return args[1] + "\n"
        if args[0] == "ls-tree":
            return "\n".join(sorted(trees[args[-1]]))
        if args[0] == "show":
            revision, path = args[1].split(":", 1)
            assert path in trees[revision], (revision, path)
            return "value = 1\n"
        raise AssertionError(args)

    monkeypatch.setattr(tool, "git", git)
    old, new = tool.inventory("old"), tool.inventory("new")
    assert old["totals"] == new["totals"]
    assert old["source_total"] == new["source_total"] == 5
    assert old["totals"]["Tests"] == 3
    assert old["totals"]["Packaging/deployment"] == 4
    assert set(old["files"]) == trees["old"]
    assert set(new["files"]) == trees["new"]
    for before, after in pairs.items():
        assert old["files"][before] == new["files"][after]


def test_catalog_projection_keeps_module_identity_after_storage_move():
    before = "software/python/plasma_web/catalog_product_projection.py"
    after = "controller/storage/src/plasma_web/catalog_product_projection/__init__.py"
    name = "plasma_web.catalog_product_projection"
    assert tool.module_name(before) == tool.module_name(after) == name
    assert tool.imports(name, before, "from .device_catalog import DeviceCatalogRecord\n") == tool.imports(
        name, after, "from ..device_catalog import DeviceCatalogRecord\n")


def test_catalog_selector_keeps_module_identity_after_storage_move():
    before = "software/python/plasma_web/catalog_sqlite_selector.py"
    after = "controller/storage/src/plasma_web/catalog_sqlite_selector/__init__.py"
    name = "plasma_web.catalog_sqlite_selector"
    assert tool.module_name(before) == tool.module_name(after) == name
    assert tool.imports(name, before, "from .catalog_sqlite_repository import CatalogSqliteShadowRepository\n") == tool.imports(
        name, after, "from ..catalog_sqlite_repository import CatalogSqliteShadowRepository\n")


def test_catalog_repository_keeps_module_identity_after_storage_move():
    before = "software/python/plasma_web/catalog_sqlite_repository.py"
    after = "controller/storage/src/plasma_web/catalog_sqlite_repository/__init__.py"
    name = "plasma_web.catalog_sqlite_repository"
    assert tool.module_name(before) == tool.module_name(after) == name
    assert tool.imports(name, before, "from .device_catalog import DeviceCatalog\n") == tool.imports(
        name, after, "from ..device_catalog import DeviceCatalog\n")


def test_shared_mock_settings_keeps_module_identity_after_move():
    before = "software/python/plasma_web/mock_runtime_settings.py"
    after = "software/mock/src/plasma_web/mock_runtime_settings/__init__.py"
    name = "plasma_web.mock_runtime_settings"
    assert tool.module_name(before) == tool.module_name(after) == name


def test_mock_providers_keep_module_identity_after_move():
    for child in ("configured_mock_provider", "shared_image_mock_provider"):
        before = f"software/python/plasma_web/{child}.py"
        after = f"software/mock/src/plasma_web/{child}/__init__.py"
        name = "plasma_web." + child
        assert tool.module_name(before) == tool.module_name(after) == name


def test_shared_mock_core_keeps_module_identity_after_move():
    for child in ("mock_flash", "mock_image_store", "mock_profile", "mock_profile_io"):
        before = f"software/python/plasma_core/{child}.py"
        after = f"software/mock/src/plasma_core/{child}/__init__.py"
        name = "plasma_core." + child
        assert tool.module_name(before) == tool.module_name(after) == name
        assert tool.imports(name, before, "from .errors import ErrorCode\n") == tool.imports(
            name, after, "from ..errors import ErrorCode\n")


def test_shared_mock_interface_server_keep_module_identity_after_move():
    for parent, child in (("plasma_interfaces", "mock"), ("plasma_server", "mock_ppu"),
                          ("plasma_server", "mock_fleet_role"), ("plasma_server", "mock_resources")):
        before = f"software/python/{parent}/{child}.py"
        after = f"software/mock/src/{parent}/{child}/__init__.py"
        name = parent + "." + child
        assert tool.module_name(before) == tool.module_name(after) == name
        assert tool.imports(name, before, "from .other import value\n") == tool.imports(
            name, after, "from ..other import value\n")
