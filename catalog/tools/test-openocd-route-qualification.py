#!/usr/bin/env python3
"""Delta planner regression; no OpenOCD or hardware execution."""
import importlib.util
import unittest
import tempfile
import json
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
    def newest(self, route):
        return m.receipts_of(self.table["route_acceptance"], route)[-1]
    def plan(self, overrides=None):
        overrides = overrides or {}
        with patch.object(m, "load", side_effect=lambda p: self.table if p == m.EVIDENCE else self.pin), \
             patch.object(m, "inputs", side_effect=lambda r: overrides.get(r, self.original_inputs[r])):
            return m.plan()
    def test_unchanged(self):
        self.assertEqual(self.plan(), [])
    def test_one_route_changed(self):
        self.assertEqual(self.plan({"stm32g4": {"changed": "digest"}}), ["stm32g4"])
    def test_h7_route_delta_only(self):
        self.assertEqual(self.plan({"stm32h7-classic": {"changed": "digest"}}), ["stm32h7-classic"])
    def test_h7_route_variants_required(self):
        self.newest("stm32h7-classic")["report"]["routes"].pop()
        with self.assertRaisesRegex(ValueError, "invalid route report"):
            self.plan()
    def test_missing_route(self):
        self.table["route_acceptance"]["routes"].pop("stm32g4")
        self.table["route_acceptance"].get("later_routes", {}).pop("stm32g4", None)
        self.assertEqual(self.plan(), ["stm32g4"])
    def test_common_change(self):
        self.assertEqual(set(self.plan({r: {"changed": "digest"} for r in m.ROUTES})), set(m.ROUTES))
    def test_invalid_report(self):
        self.newest("stm32g4")["report"]["physical_programming_qualified"] = True
        with self.assertRaises(ValueError):
            self.plan()
    def test_reuse_accepted_base_without_network(self):
        with patch.object(m, "accepted_base", return_value=self.table["route_acceptance"]), \
             patch.object(m, "gh_json") as gh:
            m.verify_new_receipts("a" * 40)
            gh.assert_not_called()
    def test_source_receipt_cannot_be_forged(self):
        with patch.object(m, "accepted_base", return_value={"routes": {}, "sources": {}}), patch.object(m, "gh_json", return_value={"head_sha": "a" * 40, "status": "completed", "conclusion": "success"}):
            with self.assertRaisesRegex(ValueError, "route source run mismatch"):
                m.verify_new_receipts("a" * 40)

    def test_new_engine_needs_its_own_appended_receipt(self):
        changed = {"stm32g4": {"changed": "digest"}}
        self.assertEqual(self.plan(changed), ["stm32g4"])
        receipt = json.loads(json.dumps(self.newest("stm32g4"))) | {"inputs": changed["stm32g4"]}
        self.table["route_acceptance"].setdefault("later_routes", {}).setdefault("stm32g4", []).append(receipt)
        self.assertEqual(self.plan(changed), [])
        receipt["report"]["engine_id"] = "another engine"
        with self.assertRaisesRegex(ValueError, "invalid route report"):
            self.plan(changed)
    def test_old_receipt_cannot_be_removed_or_changed(self):
        base = json.loads(json.dumps(self.table["route_acceptance"]))
        base.setdefault("later_routes", {})["stm32g4"] = [base["routes"]["stm32g4"]]
        for change in (lambda t: t["routes"].pop("stm32g4"), lambda t: t["later_routes"].pop("stm32g4"),
                       lambda t: t["routes"]["stm32g4"]["report"].update(result="CHANGED"),
                       lambda t: t["sources"]["baseline"].update(run_id=1)):
            table = json.loads(json.dumps(base))
            change(table)
            with patch.object(m, "accepted_base", return_value=base), patch.object(m, "plan", return_value=[]), \
                 patch.object(m, "load", return_value={"route_acceptance": table}):
                with self.assertRaisesRegex(ValueError, "append only"):
                    m.verify_new_receipts("a" * 40)

    def test_execute_only_selected_route(self):
        receipt = self.newest("stm32g4")["report"]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            def fake_run(argv, **kwargs):
                self.assertEqual(Path(argv[1]).name, m.ROUTES["stm32g4"][0])
                self.assertTrue(kwargs["check"])
                Path(argv[-1]).write_text(json.dumps(receipt))
            with patch.object(m.subprocess, "run", side_effect=fake_run) as run:
                m.execute(Path("/no-engine-test-double"), output, ["stm32g4"])
                self.assertEqual(run.call_count, 1)
                self.assertEqual([p.name for p in output.iterdir()], ["stm32g4-unified-armv7l.json"])

    def test_catalog_only_trigger_contract(self):
        producer = (m.ROOT / ".github/workflows/openocd-route-qualification.yml").read_text()
        consumer = (m.ROOT / ".github/workflows/ic-support-validation.yml").read_text()
        self.assertNotIn('      - "data/ic-support/**"', producer)
        self.assertNotIn('      - "data/ic-support/research/**"', producer)
        self.assertNotIn("  unified-engine-software-qualification:", consumer)
        self.assertIn('if: needs.route-plan.outputs.required == \'true\'', producer)
        self.assertIn("--verify-base", consumer)

    def test_wrong_provenance(self):
        self.table["route_acceptance"]["sources"]["baseline"]["artifact_digest"] = "bogus"
        with self.assertRaises(ValueError):
            self.plan()

if __name__ == "__main__":
    unittest.main()
