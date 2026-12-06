#!/usr/bin/env python3
"""Delta planner regression; no OpenOCD or hardware execution."""
import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("routes", Path(__file__).with_name("openocd-route-qualification.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

class DeltaTests(unittest.TestCase):
    def setUp(self):
        self.table = m.load(m.EVIDENCE)
        self.pin = m.load(m.ENGINE_PIN)
        self.original_inputs = {r: m.inputs(r) for r in m.ROUTES}
    def plan(self, overrides=None):
        overrides = overrides or {}
        with patch.object(m, "load", side_effect=lambda p: self.table if p == m.EVIDENCE else self.pin), \
             patch.object(m, "inputs", side_effect=lambda r: overrides.get(r, self.original_inputs[r])):
            return m.plan()
    def test_unchanged(self):
        self.assertEqual(self.plan(), [])
    def test_one_route_changed(self):
        self.assertEqual(self.plan({"stm32g4": {"changed": "digest"}}), ["stm32g4"])
    def test_missing_route(self):
        del self.table["route_acceptance"]["routes"]["stm32g4"]
        self.assertEqual(self.plan(), ["stm32g4"])
    def test_common_change(self):
        self.assertEqual(set(self.plan({r: {"changed": "digest"} for r in m.ROUTES})), set(m.ROUTES))
    def test_invalid_report(self):
        self.table["route_acceptance"]["routes"]["stm32g4"]["report"]["physical_programming_qualified"] = True
        with self.assertRaises(ValueError):
            self.plan()
    def test_reuse_accepted_base_without_network(self):
        with patch.object(m, "accepted_base", return_value=self.table["route_acceptance"]), \
             patch.object(m, "gh_json") as gh:
            m.verify_new_receipts("a" * 40)
            gh.assert_not_called()
    def test_wrong_provenance(self):
        self.table["route_acceptance"]["sources"]["baseline"]["artifact_digest"] = "bogus"
        with self.assertRaises(ValueError):
            self.plan()

if __name__ == "__main__":
    unittest.main()
