#!/usr/bin/env python3
"""STM32C0 exact inventory, pin evidence and manufacturer source acquisition.
No device operation or L2 promotion from filename, pin or document matches.
"""
import argparse
import concurrent.futures
import csv
import hashlib
import json
import re
import subprocess
import urllib.request
from pathlib import Path
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
PACKET = ROOT / "data/ic-support/research/stm32c0-qualification-candidates-v1.json"
MANIFEST = ROOT / "data/device-catalog/production/icpn-v1-manifest.json"
COUNTS = (22, 44, 27, 63, 70)
PIN_COMMIT = "45c04599e2e0a788c5ed9b6218dc5a28a36041f7"

def require(condition, message):
    if not condition:
        raise AssertionError(message)

def blob(raw):
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\x00" + raw).hexdigest()

def pattern(path):
    stem = Path(path).stem
    require(re.fullmatch(r"[A-Za-z0-9()\-]+", stem), "invalid XML filename")
    return re.compile(re.sub(r"\(([A-Z0-9-]+)\)", lambda m: "[" + m[1].replace("-", "") + "]", stem).replace("x", "[0-9]") + r"(?:TR)?")

def validate(q):
    c = q["catalog"]
    raw = (ROOT / c["path"]).read_bytes()
    require(blob(raw) == c["manifest_git_blob_sha1"] and hashlib.sha256(raw).hexdigest() == c["manifest_sha256"], "CSV lock")
    manifest = json.loads(MANIFEST.read_text())
    entries = [e for e in manifest["sources"] if e["manufacturer"] == "STMicroelectronics" and e["family"] == "STM32C0"]
    require(len(entries) == 1 and entries[0]["row_count"] == 226 and entries[0]["git_blob_sha"] == blob(raw) and entries[0]["sha256"] == c["manifest_sha256"], "manifest reconciliation")
    with (ROOT / c["path"]).open(newline="") as f:
        rows = list(csv.DictReader(f))
    records = q["records"]
    require(len(rows) == len(records) == 226 and len({r["icpn"] for r in records}) == 226, "exact count")
    require(tuple(sum(r["batch"] == f"C0-B{i}" for r in records) for i in range(1, 6)) == COUNTS, "batch count")
    require(q["status"] == "inventory_only_not_qualification" and not q["reviewed_exact_keys"], "no inventory-only promotions")
    pin = q["manufacturer_pin_source"]
    require(pin["commit"] == PIN_COMMIT and len(pin["candidates"]) == 84, "pin source lock")
    for r, row in zip(records, rows):
        for field in ("icpn", "series", "base_device", "package", "flash_size", "temperature_grade", "option_suffix", "source_reference", "source_authority"):
            require(r[field] == row[field], f"{r['icpn']}: identity drift")
        require(r["pin_count"] == int(row["pin_count"]) and r["target_config"] == row["openocd_target_config"] == "tcl/target/stm32c0x.cfg", "route")
        require(r["qualification_state"] == "PENDING_REVIEW" and not r["catalog_promotion_authorized"] and not r["physical_programming_qualified"] and not r["runtime_execution_authorized"], "non-authority")
        require(r["pin_xml_candidates"] == [p for p in pin["candidates"] if pattern(p["path"]).fullmatch(r["icpn"])], "exact filename binding")
        cls = q["classes"][r["batch"]]
        require(r["series"] in cls["series"] and int(r["flash_size"].split()[0]) in cls["sizes"], "capacity class")
        require(r["errata_applicability"]["base_listed"] == (r["base_device"][len(r["series"]):] in cls["bases"]), "errata applicability")
        g = r["geometry_candidate"]
        require(g["flash_size_bytes"] == int(r["flash_size"].split()[0]) * 1024 and g["page_size_bytes"] == 2048 and g["page_count"] * 2048 == g["flash_size_bytes"] and g["program_unit_bytes"] == 8, "candidate geometry")
    print("STM32C0_INVENTORY_PASS: 226 exact identities; 0 L2 promotions")

def observe(root, q):
    require(subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip() == PIN_COMMIT, "wrong pin checkout")
    ns = {"m": "http://dummy.com"}
    used = {p["path"]: p["git_blob_sha1"] for r in q["records"] for p in r["pin_xml_candidates"]}
    for path, sha in sorted(used.items()):
        raw = (root / path).read_bytes()
        require(blob(raw) == sha, "pin blob mismatch: " + path)
        m = ET.fromstring(raw)
        pins = []
        for p in m.findall("m:Pin", ns):
            pins.append({"name": p.get("Name"), "position": p.get("Position"), "type": p.get("Type"), "variant": p.get("Variant"), "signals": [s.get("Name") for s in p.findall("m:Signal", ns)]})
        require(all(p["name"] and p["position"] for p in pins), "missing pin identity")
        roles = {
            "power": [p for p in pins if p["type"] == "Power"],
            "reset": [p for p in pins if "NRST" in p["name"] or any("NRST" in s for s in p["signals"])],
            "boot": [p for p in pins if "BOOT" in p["name"] or any("BOOT" in s for s in p["signals"])],
            "swd": [p for p in pins if any("SWD" in s or "SWCLK" in s or "JTMS" in s or "JTCK" in s for s in p["signals"]) or re.match(r"PA1[34](?:\b|$)", p["name"])],
            "reference": [p for p in pins if "VREF" in p["name"]],
        }
        out = {"path": path, "git_blob_sha1": sha, "refname": m.get("RefName"), "package": m.get("Package"), "die": m.findtext("m:Die", namespaces=ns), "flash_kib": [int(x.text) for x in m.findall("m:Flash", ns)], "ram_kib": [int(x.text) for x in m.findall("m:Ram", ns)], "voltage_xml": [dict(x.attrib) for x in m.findall("m:Voltage", ns)], "temperature_xml": [dict(x.attrib) for x in m.findall("m:Temperature", ns)], "power_pad": m.get("HasPowerPad"), "physical_positions": sorted({p["position"] for p in pins}), "pin_records": pins, "roles": roles, "scope": "raw XML observations, not socket or electrical approval"}
        print("C0_PIN_OBS " + json.dumps(out, separators=(",", ":")))
    print(f"STM32C0_PIN_ACQUISITION_PASS: {len(used)} observed unique XML blobs")

def pdf_receipt(d):
    result = {"document": d["document"], "url": d["url"], "requested_revision": d["revision"], "status": "NOT_VERIFIED"}
    try:
        req = urllib.request.Request(d["url"], headers={"User-Agent": "PLASMA evidence acquisition"})
        with urllib.request.urlopen(req, timeout=20) as response:
            raw = response.read(100 * 1024 * 1024 + 1)
        if raw.startswith(b"%PDF-") and len(raw) <= 100 * 1024 * 1024:
            result.update(status="RAW_PDF_BYTES_HASHED_REVISION_NOT_ATTESTED", sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))
        else:
            result["reason"] = "not a bounded PDF"
    except (OSError, ValueError) as exc:
        result["reason"] = str(exc)[:200]
    return result

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--pin-root", type=Path)
    p.add_argument("--pdf-receipts", action="store_true")
    args = p.parse_args()
    q = json.loads(PACKET.read_text())
    validate(q)
    if args.pin_root:
        observe(args.pin_root, q)
    if args.pdf_receipts:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            for receipt in pool.map(pdf_receipt, q["official_documents"]):
                print("C0_PDF_RECEIPT " + json.dumps(receipt))
