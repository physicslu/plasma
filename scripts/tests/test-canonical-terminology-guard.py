#!/usr/bin/env python3
"""Guard canonical Plasma production code against retired vocabulary.

Canonical product/domain vocabulary is Facility -> PPU -> Site. Canonical
programming-data vocabulary is Programming Asset at the REST/input boundary and
Normalized Image at the execution/wire boundary. Plasma is still in development,
so there is no legacy compatibility exception in canonical production code.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

FORBIDDEN = re.compile(
    r"(?:\b(?:Programmer(?:Config|State|Manager|Worker)?|Channel(?:Config|State|Manager|Worker)?|"
    r"programmer|programmer_id|channel_id|channel_count|enabled_channel_count|"
    r"max_supported_channels|channels)\b|\bfirmware(?:\b|_))",
    re.IGNORECASE,
)

EXCLUDED_PREFIXES = (
    "software/python/tests/",
    "controller/web/e2e/",
)

GENERATED_SEGMENTS = {
    ".next",
    ".sites-runtime",
    ".venv",
    "dist",
    "node_modules",
}

PRODUCTION_PREFIXES = (
    "software/python/",
    "controller/web/",
    "controller/bff/src/",
)

CODE_SUFFIXES = {".py", ".js", ".jsx", ".ts", ".tsx"}


def checked_path(path: str) -> bool:
    if path.startswith(EXCLUDED_PREFIXES):
        return False
    if GENERATED_SEGMENTS.intersection(Path(path).parts):
        return False
    if Path(path).suffix not in CODE_SUFFIXES:
        return False
    return path.startswith(PRODUCTION_PREFIXES)


def current_tree_findings() -> list[tuple[str, int, str]]:
    findings: list[tuple[str, int, str]] = []
    result = subprocess.run(
        [
            "git",
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "--",
            *PRODUCTION_PREFIXES,
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    for relative in sorted(result.stdout.splitlines()):
        if not checked_path(relative):
            continue
        path = ROOT / relative
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError:
            continue
        for line_no, text in enumerate(lines, start=1):
            if FORBIDDEN.search(text):
                findings.append((relative, line_no, text))
    return findings


def self_test() -> None:
    assert checked_path("controller/web/app/engineering/new-feature.ts")
    assert checked_path("controller/bff/src/manager-bff.ts")
    assert checked_path("software/python/plasma_server/site_worker.py")
    assert not checked_path("controller/web/package-lock.json")
    assert not checked_path("software/python/tests/test_protocol.py")
    assert not checked_path("controller/web/e2e/tests/engineering-programming.spec.ts")
    assert not checked_path("software/python/.venv/lib/example.py")
    assert not checked_path("controller/web/node_modules/example/index.js")
    assert not checked_path("controller/web/dist/server/index.js")
    assert FORBIDDEN.search("programmer")
    assert FORBIDDEN.search("channel_id")
    assert FORBIDDEN.search("ChannelManager")
    assert FORBIDDEN.search("channels")
    assert FORBIDDEN.search("Firmware")
    assert FORBIDDEN.search("firmware_sha256")
    assert FORBIDDEN.search("FIRMWARE_CACHE")
    assert not FORBIDDEN.search("site_id")
    assert not FORBIDDEN.search("SiteManager")
    assert not FORBIDDEN.search("ProgrammingAsset")
    assert not FORBIDDEN.search("NormalizedImage")
    print("Canonical terminology guard self-test: PASS")


def main() -> int:
    if "--self-test" in sys.argv:
        self_test()
        return 0

    findings = current_tree_findings()
    if not findings:
        print("Canonical terminology guard: PASS")
        return 0

    print("Canonical terminology guard: FAIL", file=sys.stderr)
    print(
        "Canonical production code contains retired vocabulary. "
        "Use Facility/PPU/Site, Programming Asset, and Normalized Image terminology.",
        file=sys.stderr,
    )
    for path, line_no, text in findings:
        print(f"  {path}:{line_no}: {text}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
