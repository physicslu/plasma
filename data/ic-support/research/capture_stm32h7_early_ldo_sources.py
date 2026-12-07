#!/usr/bin/env python3
"""Bounded one-time hosted source acquisition; not qualification or a gate."""
import concurrent.futures
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evidence"))
from source_integrity import fetch_bytes

SOURCES = [
    ("DS13313", 5, "https://www.st.com/resource/en/datasheet/stm32h723vg.pdf"),
    ("DS13314", 4, "https://www.st.com/resource/en/datasheet/stm32h733vg.pdf"),
    ("DS13315", 5, "https://www.st.com/resource/en/datasheet/stm32h730ib.pdf"),
    ("AN5419", 3, "https://www.st.com/resource/en/application_note/dm00663674.pdf"),
    ("RM0468", 3, "https://www.st.com/resource/en/reference_manual/dm00603761.pdf"),
    ("ES0491", 9, "https://www.st.com/resource/en/errata_sheet/es0491-stm32h72xx73xx-device-errata-stmicroelectronics.pdf"),
]

def acquire(item):
    doc, rev, url = item
    row = {"document": doc, "expected_revision": rev, "url": url, "status": "NOT_VERIFIED"}
    try:
        raw, final = fetch_bytes(url)
        if urlparse(final).scheme != "https" or urlparse(final).hostname not in ("st.com", "www.st.com"):
            raise ValueError("unexpected final source host")
        row.update(byte_length=len(raw), sha256=hashlib.sha256(raw).hexdigest(), final_url=final)
        # Find document/revision on cover, including ST line-wrapped revision labels.
        cover = subprocess.run(["pdftotext", "-f", "1", "-l", "1", "-", "-"], input=raw,
                               capture_output=True, check=True, timeout=30).stdout.decode("utf-8", "replace")
        pattern = rf"\b{doc}\s*[-–—]?\s*Rev(?:ision)?\.?\s*{rev}\b"
        if not re.search(pattern, cover, flags=re.I):
            raise ValueError("expected document/revision not confirmed on cover")
        row["status"] = "BYTE_AND_COVER_REVISION_OBSERVED"
    except Exception as exc:
        row["error"] = str(exc)[:300]
    return row

with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
    rows = list(pool.map(acquire, SOURCES))
for row in rows:
    print("H7_SOURCE_RECEIPT " + json.dumps(row, sort_keys=True), flush=True)
print("H7_SOURCE_SUMMARY " + json.dumps({"observed": sum(r["status"] == "BYTE_AND_COVER_REVISION_OBSERVED" for r in rows), "total": len(rows), "qualification": False}), flush=True)
# Acquisition only; the normal qualification workflow does not treat an absent receipt as evidence.
