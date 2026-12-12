from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

import yaml

from plasma_web.engineering_targets import MOCK_FLASH_SIZE_BYTES, MockEngineeringPPUProvider
from plasma_web.gateway import PlasmaWebHandler


REPOSITORY_ROOT = Path(__file__).resolve().parents[3]


class StaticGatewayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temporary.name)
        cls.static_root = cls.root / "public"
        assets = cls.static_root / "assets"
        assets.mkdir(parents=True)
        (cls.static_root / "index.html").write_text("<html>Plasma public demo</html>")
        (assets / "app-1234.js").write_text("console.log('Plasma')")
        (cls.root / "private.txt").write_text("private")

        cls.handler = type("StaticPlasmaWebHandler", (PlasmaWebHandler,), {"static_root": cls.static_root})
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), cls.handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.temporary.cleanup()

    def request(self, path: str) -> tuple[int, bytes, dict[str, str]]:
        connection = HTTPConnection("127.0.0.1", self.server.server_port)
        connection.request("GET", path)
        response = connection.getresponse()
        payload = response.read()
        headers = dict(response.getheaders())
        connection.close()
        return response.status, payload, headers

    def test_root_and_spa_routes_share_the_existing_gateway_origin(self) -> None:
        for path in ("/", "/demo", "/fleet", "/fleet/programming", "/engineering", "/devices", "/ppu"):
            with self.subTest(path=path):
                status, payload, headers = self.request(path)
                self.assertEqual(status, 200)
                self.assertEqual(payload, b"<html>Plasma public demo</html>")
                self.assertTrue(headers["Content-Type"].startswith("text/html"))
                self.assertEqual(headers["Cache-Control"], "no-cache")

    def test_static_javascript_uses_content_type_and_immutable_cache(self) -> None:
        status, payload, headers = self.request("/assets/app-1234.js")
        self.assertEqual(status, 200)
        self.assertEqual(payload, b"console.log('Plasma')")
        self.assertIn("javascript", headers["Content-Type"])
        self.assertEqual(headers["Cache-Control"], "public, max-age=31536000, immutable")

    def test_unknown_api_routes_do_not_fall_back_to_the_spa(self) -> None:
        status, payload, headers = self.request("/api/missing")
        self.assertEqual(status, 404)
        self.assertTrue(headers["Content-Type"].startswith("application/json"))
        self.assertFalse(json.loads(payload)["ok"])

    def test_missing_assets_do_not_fall_back_to_the_spa(self) -> None:
        status, payload, _ = self.request("/assets/missing.js")
        self.assertEqual(status, 404)
        self.assertFalse(json.loads(payload)["ok"])

    def test_static_files_reject_encoded_directory_traversal(self) -> None:
        status, payload, _ = self.request("/%2e%2e/private.txt")
        self.assertEqual(status, 404)
        self.assertFalse(json.loads(payload)["ok"])


class RenderDeploymentContractTests(unittest.TestCase):
    def _services(self) -> dict[str, dict[str, object]]:
        blueprint = yaml.safe_load((REPOSITORY_ROOT / "render.yaml").read_text())
        return {service["name"]: service for service in blueprint["services"]}

    def test_render_blueprint_preserves_public_demo(self) -> None:
        services = self._services()
        self.assertEqual(set(services), {"plasma-public-demo"})

        public_demo = services["plasma-public-demo"]
        self.assertEqual(public_demo["type"], "web")
        self.assertEqual(public_demo["runtime"], "python")
        self.assertEqual(public_demo["plan"], "free")
        self.assertEqual(public_demo["buildCommand"], "bash scripts/render-build.sh")
        self.assertEqual(public_demo["startCommand"], "bash scripts/render-start.sh")
        self.assertEqual(public_demo["healthCheckPath"], "/")
        public_environment = {item["key"]: str(item["value"]) for item in public_demo["envVars"]}
        self.assertEqual(public_environment["PLASMA_RENDER_PPU_ALIAS"], "render-demo-ppu")
        self.assertEqual(public_environment["PLASMA_PUBLIC_MOCK_DEMO"], "1")
        self.assertEqual(public_environment["PLASMA_RENDER_ENGINEERING_MOCK"], "1")
        self.assertEqual(public_environment["PLASMA_RENDER_FLASH_BYTES"], str(1024 * 1024))

    def test_render_external_commands_delegate_to_single_demo_implementation(self) -> None:
        for name in ("render-build.sh", "render-start.sh"):
            source = (REPOSITORY_ROOT / "scripts" / name).read_text(encoding="utf-8")
            self.assertIn(f'exec bash "${{repo_root}}/demo/tools/{name}" "$@"', source)
            self.assertNotIn("python -m", source)
            self.assertTrue((REPOSITORY_ROOT / "demo/tools" / name).is_file())

    def test_public_demo_uses_product_control_station_path(self) -> None:
        script = (REPOSITORY_ROOT / "demo/tools/render-start.sh").read_text(encoding="utf-8")
        self.assertIn("python -m plasma_server.mock_ppu serve", script)
        self.assertIn("--gateway-arg=--engineering-mock-8x8", script)
        self.assertIn('mock_host="${PLASMA_RENDER_MOCK_HOST:-127.0.80.1}"', script)
        self.assertIn('"ppus": []', script)
        self.assertIn('fleet.get("ppus", [])', script)
        self.assertIn('all(ppu.get("ppu_class") == "mock"', script)
        self.assertIn("--fleet-size 8", script)
        self.assertIn("python -m plasma_manager.asgi", script)
        self.assertIn('PLASMA_CONTROL_STATION_MODE="managed"', script)
        self.assertIn('PLASMA_MANAGER_API_URL="http://127.0.0.1:', script)
        self.assertIn('PLASMA_MANAGER_PPU_ALIAS="${ppu_alias}"', script)
        self.assertIn('PLASMA_PUBLIC_MOCK_DEMO="1"', script)
        self.assertIn('HOST="0.0.0.0"', script)
        self.assertIn('node "${console_root}/server.js"', script)
        self.assertNotIn('PLASMA_CATALOG_PRODUCT_ONLY', script)  # Product is unconditionally product-only
        self.assertIn('seed_product_snapshot(', script)
        self.assertIn('read_product_snapshot(expected_revision=revision)', script)
        self.assertIn('resolve_catalog_icpn(str(db), "NXP", "K32L2A31VLH1A")', script)
        self.assertIn('match[2]["catalog_level"] != 0', script)
        self.assertIn('unset PLASMA_DEVICE_CATALOG_MANIFEST PLASMA_IC_SUPPORT_ROOT PLASMA_RUNTIME_EVIDENCE_ROOT', script)
        self.assertNotIn('import_verified_manifest(', script)
        self.assertNotIn('python -m catalog.research.ic_support --summary', script)
        self.assertIn('/api/devices/search?q=STM32F103C8T6&limit=1', script)
        # PR-C2: the Selector contract is proven on the Manager, not the PPU Gateway.
        self.assertIn("[render-start] Manager Device Selector did not become ready", script)
        self.assertIn('selected_profile = result.get("selected_profile")', script)
        self.assertNotIn("--host 0.0.0.0\n  --port \"${public_port}\"", script)
        self.assertNotIn("--static-root", script)
        self.assertNotIn("dist-render", script)

    def test_render_build_produces_only_product_control_station_payload(self) -> None:
        script = (REPOSITORY_ROOT / "demo/tools/render-build.sh").read_text(encoding="utf-8")
        self.assertNotIn("npm run build:render", script)
        self.assertNotIn("dist-render", script)
        self.assertIn("npm run build:product", script)
        self.assertIn("dist/standalone/server.js", script)
        self.assertIn("publish-catalog", script)
        self.assertIn("stage-source", script)
        self.assertIn('"${stage}/source[controller]"', script)
        self.assertIn("product-revision.json", script)

    def test_render_uses_built_in_mock_ppu_config(self) -> None:
        from plasma_server.mock_ppu import MockPPUSpec, runtime_config
        spec = MockPPUSpec(root=Path("/tmp/plasma-render/mock-ppu"),
                           control_plane=REPOSITORY_ROOT / "scripts",
                           alias="render-demo-ppu", ppu_id="render-demo-ppu")
        config = runtime_config(spec)
        self.assertEqual(config["server"]["host"], "127.0.80.1")
        self.assertEqual(len(config["sites"]), 8)
        self.assertTrue(all(site["interface"] == "mock" for site in config["sites"]))

    def test_engineering_mock_flash_capacity_is_configurable(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            provider = MockEngineeringPPUProvider(Path(root), flash_size_bytes=1024 * 1024)
            config = provider._config_for(provider._specs[0])
            self.assertTrue(all(site.mock["flash_size"] == 1024 * 1024 for site in config.sites))
            self.assertEqual(provider.catalog()["timing_profile"]["flash_size_bytes"], 1024 * 1024)

            default_provider = MockEngineeringPPUProvider(Path(root))
            self.assertEqual(default_provider.flash_size_bytes, MOCK_FLASH_SIZE_BYTES)

    def test_public_engineering_mock_topology_is_opt_in(self) -> None:
        from plasma_web.gateway_phase3 import _parser
        from plasma_web.shared_image_mock_provider import SharedImageMockEngineeringPPUProvider

        with tempfile.TemporaryDirectory() as root:
            default_args = _parser().parse_args(["--engineering-mock"])
            compact_args = _parser().parse_args(["--engineering-mock", "--engineering-mock-8x8"])
            self.assertFalse(default_args.engineering_mock_8x8)
            self.assertTrue(compact_args.engineering_mock_8x8)
            for compact, expected in ((False, (8, 32, 160)), (True, (8, 8, 64))):
                provider = SharedImageMockEngineeringPPUProvider(
                    Path(root), flash_size_bytes=1024 * 1024,
                    mock_profile_path=Path(root) / "mock-runtime.yaml",
                    compact_topology=compact,
                )
                catalog = provider.catalog()
                self.assertEqual((catalog["facility_count"], catalog["ppu_count"], catalog["site_count"]), expected)
                self.assertEqual(len(provider._specs), expected[1])
                if compact:
                    self.assertTrue(all(len(f["ppus"]) == 1 and f["ppus"][0]["site_count"] == 8
                                        for f in catalog["facilities"]))
                    self.assertTrue(all(len(provider._config_for(spec).sites) == 8
                                        for spec in provider._specs))
                self.assertEqual(catalog["timing_profile"]["flash_size_bytes"], 1024 * 1024)

    def test_engineering_mock_rejects_invalid_flash_capacity(self) -> None:
        for value in (0, -1, True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                MockEngineeringPPUProvider(Path("unused"), flash_size_bytes=value)


if __name__ == "__main__":
    unittest.main()
