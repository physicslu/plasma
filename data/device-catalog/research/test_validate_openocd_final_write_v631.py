import csv, json, unittest
from copy import deepcopy
from unittest.mock import patch

import validate_openocd_final_write_v631 as v
from openocd_backend_evolution_v631 import (
    BackendEvolutionError,
    BACKEND_FIELDS,
    backend_state,
    bindings,
    rewind_v631_backend,
    rewind_g4_pin_correction,
    rewind_g4_manifest_source,
)

class TestOpenOCDFinalWriteV631(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.summary=v.validate()

    def test_repository_is_exact_complete_pre_or_approved_post(self):
        state=self.summary["repository_write_state"]
        self.assertIn(state,("pre","post"))
        self.assertEqual(
            self.summary["family_states"],
            {"STM32F3":state,"STM32F7":state,"STM32G4":state},
        )
        if state=="pre":
            self.assertEqual((self.summary["mapped"],self.summary["no_mapping"]),(4061,568))
            self.assertFalse(self.summary["approval"]["owner_approval_received"])
            self.assertFalse(self.summary["write_state"]["production_write_applied"])
        else:
            self.assertEqual((self.summary["mapped"],self.summary["no_mapping"]),(4164,465))
            self.assertTrue(self.summary["approval"]["owner_approval_received"])
            self.assertTrue(self.summary["approval"]["route_inventory_write_authorized"])
            self.assertTrue(self.summary["approval"]["production_write_authorized"])
            self.assertTrue(self.summary["approval"]["merge_after_green_ci_authorized"])
            self.assertTrue(self.summary["write_state"]["route_inventory_write_applied"])
            self.assertTrue(self.summary["write_state"]["production_write_applied"])

    def test_each_family_exact_post_simulation_rewinds(self):
        expected=bindings()
        for family,path in v.FAMILY_PATHS.items():
            with path.open(newline="",encoding="utf-8") as h:
                current=list(csv.DictReader(h))
            pre=rewind_v631_backend(current,family)
            self.assertEqual(backend_state(pre,family),"pre")
            post=[dict(r) for r in pre]
            by={r["icpn"]:r for r in post}
            for icpn,b in expected.items():
                if b["family"]!=family: continue
                for field in BACKEND_FIELDS:
                    by[icpn][field]=b[field]
            self.assertEqual(backend_state(post,family),"post")
            self.assertEqual(
                {r["icpn"]:r for r in rewind_v631_backend(post,family)},
                {r["icpn"]:r for r in pre},
            )

    def test_partial_family_application_fails_closed(self):
        family="STM32F7"
        with v.FAMILY_PATHS[family].open(newline="",encoding="utf-8") as h:
            rows=list(csv.DictReader(h))
        expected=bindings()
        first=next(icpn for icpn,b in expected.items() if b["family"]==family)
        by={r["icpn"]:r for r in rows}
        if self.summary["repository_write_state"]=="pre":
            for field in BACKEND_FIELDS:
                by[first][field]=expected[first][field]
        else:
            by[first].update({
                "cmsis_device_name":"",
                "existing_identifier":"",
                "existing_identifier_kind":"",
                "mapping_status":"no_mapping",
                "openocd_target_config":"",
            })
        with self.assertRaises(BackendEvolutionError):
            backend_state(rows,family)

    def test_f1_successor_replays_frozen_manifest_without_mutating_live(self):
        live=json.loads(v.MANIFEST.read_bytes())
        replay=deepcopy(live)
        replay["sources"]=replay["sources"][:28]
        v.rewind_f1_source(replay)
        rewind_g4_manifest_source(replay)
        original=next(s for s in replay["sources"] if s["family"]=="STM32F1")
        current=next(s for s in live["sources"] if s["family"]=="STM32F1")
        self.assertEqual(original["path"],"../research/stm32f1-commercial-icpn.csv")
        self.assertEqual(current["path"],"../research/stm32f1-commercial-icpn-v2.csv")
        raw=(json.dumps(replay,indent=2)+"\n").encode("utf-8")
        policy=json.loads(v.POLICY.read_bytes())
        expected=(policy["production_preimages"] if self.summary["repository_write_state"]=="pre"
                  else policy["frozen_postimages"])["MANIFEST"]
        self.assertEqual(v.blob(raw),expected["git_blob_sha"])
        self.assertEqual(v.sha(raw),expected["sha256"])

    def test_f1_unknown_pin_and_corrupt_successor_fail_closed(self):
        live=json.loads(v.MANIFEST.read_bytes())
        replay=deepcopy(live)
        source=next(s for s in replay["sources"] if s["family"]=="STM32F1")
        source["sha256"]="0"*64
        with self.assertRaisesRegex(RuntimeError,"unreviewed F1"):
            v.rewind_f1_source(replay)
        original_read=v.Path.read_bytes
        def corrupt_successor(path):
            raw=original_read(path)
            return raw+b"\n" if path.name=="stm32f1-commercial-icpn-v2.csv" else raw
        with patch.object(v.Path,"read_bytes",corrupt_successor):
            with self.assertRaisesRegex(RuntimeError,"source bytes drift"):
                v.rewind_f1_source(deepcopy(live))

    def test_g4_pin_correction_replays_exactly_and_rejects_other_changes(self):
        live=json.loads(v.MANIFEST.read_bytes())
        replay=deepcopy(live)
        rewind_g4_manifest_source(replay)
        raw=v.FAMILY_PATHS["STM32G4"].read_bytes()
        historical=rewind_g4_pin_correction(raw)
        self.assertNotEqual(raw,historical)
        self.assertEqual(v.blob(historical),next(s["git_blob_sha"] for s in replay["sources"] if s["family"]=="STM32G4"))
        with self.assertRaises(BackendEvolutionError):
            rewind_g4_pin_correction(raw+b"\n")
        source=next(s for s in live["sources"] if s["family"]=="STM32G4")
        source["sha256"]="0"*64
        with self.assertRaises(BackendEvolutionError):
            rewind_g4_manifest_source(live)

    def test_unrelated_vendor_growth_preserves_historical_replay(self):
        import validate_openocd_production_write_v621 as v621
        manifest = json.loads(v.MANIFEST.read_bytes())
        foreign = next(s for s in manifest["sources"] if s["manufacturer"] == "NXP")
        foreign["row_count"] += 1
        read_bytes = v.Path.read_bytes
        read_text = v.Path.read_text
        def changed_bytes(path):
            return json.dumps(manifest).encode() if path == v.MANIFEST else read_bytes(path)
        def changed_text(path, *args, **kwargs):
            return json.dumps(manifest) if path == v.MANIFEST else read_text(path, *args, **kwargs)
        with patch.object(v.Path, "read_bytes", changed_bytes), patch.object(v.Path, "read_text", changed_text):
            self.assertEqual(v.validate(), self.summary)
            self.assertEqual(v621.main(), 0)

    def test_projection_and_blocked_boundary(self):
        self.assertEqual(self.summary["safe_exact_count"],103)
        self.assertEqual(self.summary["blocked_exact_count"],465)
        self.assertEqual(self.summary["active_denominator"],4550)
        expected=(3982,87.5165) if self.summary["repository_write_state"]=="pre" else (4085,89.7802)
        self.assertEqual(
            (self.summary["active_openocd_route"],self.summary["coverage_percent"]),
            expected,
        )

if __name__=="__main__":
    unittest.main()
