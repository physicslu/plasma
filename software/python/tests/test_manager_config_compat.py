from __future__ import annotations

import unittest
from pathlib import Path

from plasma_manager.config import ManagerConfig, PPURegistryEntry, load_manager_config


class ManagerConfigCompatibilityTests(unittest.TestCase):
    def test_existing_positional_ppus_argument_keeps_its_position(self):
        ppus = (PPURegistryEntry(endpoint="http://ppu-a"),)
        config = ManagerConfig("127.0.0.1", 18180, 2.0, 2.0, ppus)
        self.assertEqual(config.ppus, ppus)
        self.assertIsNone(config.observation_db_path)
        self.assertIsNone(config.registry_state_path)

    def test_controller_owned_manager_example(self):
        root = Path(__file__).resolve().parents[3]
        example = root / "controller/manager/config/manager.example.yaml"
        config = load_manager_config(example)
        self.assertEqual([ppu.alias for ppu in config.ppus], ["ppu-a", "ppu-b"])
        self.assertIsNone(config.observation_db_path)
        self.assertIsNone(config.registry_state_path)
        self.assertFalse((root / "software/python/config/manager.example.yaml").exists())


if __name__ == "__main__":
    unittest.main()
