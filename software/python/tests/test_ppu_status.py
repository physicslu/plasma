from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from plasma_core.config import PPUConfig, PlasmaConfig, ServerConfig, SiteConfig
from plasma_core.enums import JobState, Operation
from plasma_core.models import JobRequest
from plasma_server.site_manager import SiteManager


class PPUStatusTests(unittest.TestCase):
    def test_all_site_status_resolves_shared_resource_once(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manager = SiteManager(PlasmaConfig(
                server=ServerConfig(output_root=root / "output", log_root=root / "logs"),
                sites=[SiteConfig(id=1, enabled=True, interface="mock"),
                       SiteConfig(id=2, enabled=True, interface="mock")],
                ppu=PPUConfig(id="ppu-one", facility_id="factory-a"),
            ))
            calls = []
            manager._active_resource_resolver = lambda: None
            identity = {
                "asset_set_sha256": "a" * 64, "generation": 1,
                "resource_set_sha256": "b" * 64,
                "resource_set": {
                    "packages": [{"kind": "platform-provider", "id": "provider"},
                                 {"kind": "programming-profile", "id": "profile"}],
                    "constraints": {"icpn": "IC", "operations": ["erase"]},
                },
            }
            manager._resolve_active_resources = lambda: (calls.append(1) or identity)
            manager._capabilities = lambda site, _provider, _resource: {"site": site}

            status = manager.status()

            self.assertEqual(calls, [1])
            self.assertEqual(status["ppu"]["active_resources"]["state"], "VERIFIED")
            self.assertEqual([row["site_id"] for row in status["sites"]], [1, 2])
            self.assertEqual([row["execution_capabilities"] for row in status["sites"]],
                             [{"site": 1}, {"site": 2}])
            self.assertNotIn("execution_capabilities", status["ppu"]["active_resources"])

    def test_status_exposes_ppu_identity_and_one_based_sites(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = PlasmaConfig(
                server=ServerConfig(
                    max_supported_sites=8,
                    max_concurrent_jobs=1,
                    output_root=root / "output",
                    log_root=root / "logs",
                ),
                sites=[SiteConfig(id=1), SiteConfig(id=2), SiteConfig(id=3)],
                ppu=PPUConfig(
                    id="ppu-42",
                    facility_id="factory-a",
                    model="Plasma-4Site",
                    display_name="Line A PPU",
                ),
            )
            manager = SiteManager(config)
            status = manager.status()
            self.assertEqual(
                status["ppu"],
                {
                    "operation_state": "IDLE",
                    "revision": f"{manager._runtime_epoch}:0",
                    "ppu_id": "ppu-42",
                    "facility_id": "factory-a",
                    "model": "Plasma-4Site",
                    "display_name": "Line A PPU",
                    "site_count": 3,
                    "enabled_site_count": 0,
                    "execution": {
                        "busy": False,
                        "owner_kind": None,
                        "owner_id": None,
                        "active_job_count": 0,
                    },
                    "runtime_activation": {
                        "active": False,
                        "ttl_remaining_s": None,
                        "ppu_id": "ppu-42",
                        "facility_id": "factory-a",
                    },
                    "resource_reservation": {
                        "state": "NONE",
                        "epoch": status["ppu"]["resource_reservation"]["epoch"],
                        "ppu_id": "ppu-42",
                    },
                    "sealed_sites": {},
                    "capabilities": {
                        "max_supported_sites": 8,
                        "operations": ["erase", "program", "verify", "read"],
                    },
                    "active_resources": {"state": "UNSUPPORTED"},
                },
            )
            self.assertEqual([item["site_id"] for item in status["sites"]], [1, 2, 3])
            self.assertTrue(all(item["latest_job"] is None for item in status["sites"]))

    def test_status_exposes_safe_latest_job_summary_without_image_or_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manager = SiteManager(
                PlasmaConfig(
                    server=ServerConfig(
                        max_supported_sites=1,
                        max_concurrent_jobs=1,
                        output_root=root / "output",
                        log_root=root / "logs",
                    ),
                    sites=[SiteConfig(id=1, enabled=True, interface="mock")],
                    ppu=PPUConfig(id="ppu-job", facility_id="factory-a"),
                )
            )

            async def create_runtime():
                return manager.registry.create(
                    JobRequest(
                        site_id=1,
                        operation=Operation.VERIFY,
                        job_id="verify-job-1",
                        image=b"secret-image-bytes",
                        metadata={"private": "do-not-expose"},
                    )
                )

            runtime = asyncio.run(create_runtime())
            runtime.state = JobState.SUCCESS
            runtime.stage = "verify"
            runtime.stage_state = "complete"
            runtime.progress_percent = 100.0
            latest = manager.status()["sites"][0]["latest_job"]
            self.assertEqual(latest["job_id"], "verify-job-1")
            self.assertEqual(latest["operation"], "verify")
            self.assertEqual(latest["state"], "success")
            self.assertEqual(latest["stage"], "verify")
            self.assertEqual(latest["progress_percent"], 100.0)
            self.assertNotIn("result", latest)
            self.assertNotIn("image", latest)
            self.assertNotIn("metadata", latest)
            self.assertNotIn("output_files", latest)


if __name__ == "__main__":
    unittest.main()
