from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from plasma_web.shared_image_mock_provider import SharedImageMockEngineeringPPUProvider


class ProgrammingCapabilityCatalogTests(unittest.TestCase):
    def test_shared_image_mock_advertises_synthetic_image_without_target_requirement(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            provider = SharedImageMockEngineeringPPUProvider(
                Path(directory),
                flash_size_bytes=64 * 1024,
            )
            self.assertEqual(
                provider.catalog()["programming_capabilities"],
                {
                    "synthetic_programming_image": True,
                    "target_device_required": False,
                },
            )


if __name__ == "__main__":
    unittest.main()
