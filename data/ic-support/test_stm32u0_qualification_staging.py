#!/usr/bin/env python3
"""STM32U0 bounded evidence and exact non-admission regression; no target I/O."""
import copy
import csv
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKET = ROOT / "data/ic-support/research/stm32u0-qualification-candidates-v1.json"
CATALOG = "data/device-catalog/research/stm32u0-commercial-icpn.csv"
PINS = {"TSSOP/20": ("17", "18", "6"), "UFQFPN/32": ("23", "24", "4"),
        "LQFP/48": ("34", "37", "7"), "UFQFPN/48": ("34", "37", "7"),
        "LQFP/64": ("46", "49", "7"), "UFBGA/64": ("A8", "A7", "E1"),
        "LQFP/80": ("58", "61", "9"), "UFBGA/81": ("B9", "B8", "E2")}
COHORTS = [("STM32U031", 16, 4), ("STM32U031", 32, 7), ("STM32U031", 64, 9),
           ("STM32U073", 64, 7), ("STM32U073", 128, 13), ("STM32U073", 256, 16),
           ("STM32U083", 256, 12)]
BLOCKERS = {"U0_ALG_CFGBSY", "U0_EXACT_CAPACITY", "U0_ELECTRICAL"}


def require(ok, message):
    if not ok:
        raise AssertionError(message)


def blob(raw):
    return hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()


def validate(q):
    raw = (ROOT / CATALOG).read_bytes()
    manifest = json.loads((ROOT / "data/device-catalog/production/icpn-v1-manifest.json").read_text())
    source = [s for s in manifest["sources"] if s["manufacturer"] == "STMicroelectronics" and s["family"] == "STM32U0"]
    require(len(source) == 1, "exact family descriptor")
    c = q["catalog"]
    require(c["path"] == CATALOG and c["row_count"] == source[0]["row_count"] == 68
            and c["manifest_git_blob_sha1"] == source[0]["git_blob_sha"] == blob(raw)
            and c["manifest_sha256"] == source[0]["sha256"] == hashlib.sha256(raw).hexdigest(), "catalog lock")
    basic = (ROOT / c["basic_profile_path"]).read_bytes()
    require(blob(basic) == c["basic_profile_blob"] and json.loads(basic)["binding_count"] == 68, "basic profile lock")
    rows = list(csv.DictReader(raw.decode().splitlines()))
    require(len(rows) == len({r["icpn"] for r in rows}) == 68
            and len({r["base_device"] for r in rows}) == c["base_devices"] == 26, "exact inventory")
    require(len(q["records"]) == 68, "candidate count")
    expected = {(s, k): ("U0-B" + str(i + 1), n) for i, (s, k, n) in enumerate(COHORTS)}
    require([(x["series"], x["flash_kib"], x["count"]) for x in q["cohorts"]] == COHORTS, "cohort specification")
    counts = Counter()
    for row, item in zip(rows, q["records"]):
        k = int(row["flash_size"].split()[0])
        s = row["series"]
        counts[s, k] += 1
        require(row["manufacturer"] == "STMicroelectronics" and row["family"] == "STM32U0"
                and row["openocd_target_config"] == "tcl/target/stm32u0x.cfg", "route binding")
        require(all(item[x] == row[x] for x in ("icpn", "base_device", "series", "package", "temperature_grade", "option_suffix"))
                and item["pin_count"] == int(row["pin_count"]) and item["flash_kib"] == k
                and item["pages"] == k // 2 and item["batch"] == expected[s, k][0], "exact row binding")
        require((item["swdio"], item["swclk"], item["nrst"]) == PINS[row["package"] + "/" + row["pin_count"]], "reviewed pin mapping")
        require(item["revision_id"] == "0x1000" and item["device_id"] == ("0x459" if s == "STM32U031" else "0x489"), "silicon scope")
        require(item["disposition"] == "RETAIN_L1" and set(item["blockers"]) == set(q["blockers"]) == BLOCKERS, "held disposition")
    require(counts == Counter({(s, k): n for s, k, n in COHORTS}), "cohort counts")
    engine = q["pinned_engine"]
    require(engine["source_commit"] == json.loads((ROOT / "release/plasma-openocd-engine.json").read_text())["upstream"]["commit"]
            == "5088db4c9154ca833c6d558381074b33672e127a"
            and engine["target_config_blob"] == "11470501e8b545b2e7b9faf262282004fd632c5c"
            and engine["driver_blob"] == "efdbccb3c189acc661633b005e2c11ba02950379"
            and engine["loader_source_blob"] == "b657ec9aeab31401d94a4074b7b3ed6d982ff3a7", "source lock")
    # Actual retained hosted receipts, not a fresh PDF acquisition or operation test.
    locked = {"DS14581":[2,9241448,"bc1d0cecfff8f1521c481334116e43353a67e55225c5eb5df1d24bc20d00c410"],"DS14548":[2,10336286,"2e684065edd367e233cfe7f67afe62f8f401e442811f1af7abe26f773dd87fc3"],"DS14463":[2,10357169,"de2a1571cb4429bf1d148649b24b43658313e57aadf2bc9a23db070771259212"],"ES0603":[2,562780,"f7f941205140d77945637668831c4fd6543bbd5652fc4fd08f6a3fa8d4b64e42"],"ES0602":[3,642896,"56af3fe0e7228ac1fc034d5c8561a8528968ed88c61b55c26ce75938a975b256"],"RM0503":[4,26671702,"782e1a3bb5a83cdc15f8c6544345911f47ef8fd3c9ca7212cac80cfe50243edf"]}
    require(len(q["documents"]) == len(locked) == 6, "document count")
    for d in q["documents"]:
        r = d["raw_receipt"]
        require([r["revision"], r["bytes"], r["sha256"]] == locked[d["id"]]
                and r["revision"] == r["expected_revision"] == d["revision"]
                and r["cover_match"] is True and r["final_url"] == d["url"]
                and (r["source_run"], r["source_job"]) == (48000813466, 147255175342)
                and r["source_head"] == "818cb94f692c7310abe9dbcb2be778f983c29dab", "document receipt")
    obs = q["source_observations"]
    n = obs["noinit_receipts"]
    require(n["source_run"] == 48000813585 and n["source_head"] == "818cb94f692c7310abe9dbcb2be778f983c29dab", "route source")
    for arch, engine_id in (("armv7l", "0.12.0+dev-5088db4c9154-a6f5c8d07442abea"), ("x86_64", "0.12.0+dev-5088db4c9154-10104501d1712952")):
        r = n[arch]["report"]
        require(r["result"] == "PASS" and r["scope"] == "pinned_unified_engine_config_only_noinit"
                and r["engine_id"] == engine_id and r["target_config_git_blob_sha1"] == engine["target_config_blob"]
                and r["negative_dummy_transport"] == "PASS" and r["operations_executed"] == []
                and r["physical_programming_qualified"] is False, "NoInit evidence boundary")
    require((obs["page_bytes"], obs["program_bytes"], obs["bank_count"]) == (2048, 8, 1)
            and obs["otp_excluded"] is True and set(obs["operations"].values()) == {"NOT_RUN"}, "geometry/operation boundary")
    a = obs["cfbgsy_counterexample"]
    require(a == {"status": 1 << 18, "driver_mask": 1 << 16, "manufacturer_required_mask": (1 << 16) | (1 << 18)}
            and not a["status"] & a["driver_mask"] and a["status"] & a["manufacturer_required_mask"], "CFGBSY counterexample")
    require(q["promoted_l2"] == q["promoted_l3"] == 0 and q["retained_l1"] == 68
            and q["runtime_execution_authorized"] is False and q["physical_programming_qualified"] is False, "no false promotion")
    return rows


def main():
    q = json.loads(PACKET.read_text())
    rows = validate(q)
    for field, replacement in (("icpn", "FORGED"), ("flash_kib", 256), ("swdio", "99"),
                               ("revision_id", "0x2000"), ("disposition", "PROMOTE_L2")):
        bad = copy.deepcopy(q)
        bad["records"][0][field] = replacement
        try:
            validate(bad)
        except AssertionError:
            pass
        else:
            raise AssertionError("negative control accepted: " + field)
    sys.path[:0] = [str(ROOT / path) for path in ("software/python", "controller/storage/src", "software/mock/src")]
    from plasma_web.programming_qualification import get_default_programming_qualification_registry
    registry = get_default_programming_qualification_registry()
    for row in rows:
        d = registry.describe("STMicroelectronics", row["icpn"])
        require(d["catalog_level"] == 1 and d["execution_authorized"] is False, "unexpected U0 admission: " + row["icpn"])
    print("STM32U0_INVENTORY_PIN_REVISION_AND_RETAIN_L1_PASS: 68 exact / 26 base / 7 cohorts; 5 negative controls; no operation")


if __name__ == "__main__":
    main()
