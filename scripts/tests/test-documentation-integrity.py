#!/usr/bin/env python3
"""Validate Plasma documentation structure and executable contract facts."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
DOC_INDEX = ROOT / "docs" / "README.md"
LINK = re.compile(r"(?<!!)\[[^\]]+\]\(([^)]+)\)")


def repository_markdown() -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", "*.md"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    paths: list[Path] = []
    for raw in result.stdout.splitlines():
        relative = Path(raw)
        if relative.parts and relative.parts[0] == "artifacts":
            continue
        path = ROOT / relative
        if path.is_file():
            paths.append(path)
    return sorted(paths)


def link_destination(raw: str) -> str:
    value = raw.strip()
    if value.startswith("<") and ">" in value:
        return value[1 : value.index(">")]
    return value.split(maxsplit=1)[0]


def validate_headings_and_links(markdown: list[Path]) -> list[str]:
    errors: list[str] = []
    for path in markdown:
        relative = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        if not re.search(r"(?m)^#\s+\S", text):
            errors.append(f"{relative}: missing level-one heading")
        for match in LINK.finditer(text):
            destination = link_destination(match.group(1))
            if not destination or destination.startswith(("#", "http://", "https://", "mailto:")):
                continue
            local = destination.split("#", 1)[0].split("?", 1)[0]
            if not local:
                continue
            resolved = (path.parent / local).resolve()
            try:
                resolved.relative_to(ROOT.resolve())
            except ValueError:
                errors.append(f"{relative}: local link escapes repository: {destination}")
                continue
            if not resolved.exists():
                errors.append(f"{relative}: broken local link: {destination}")
    return errors



def github_anchor(heading: str) -> str:
    """Approximate GitHub heading slugs for ordinary Markdown headings."""
    heading = re.sub(r"\s+#+\s*$", "", heading).strip().lower()
    heading = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    # A tag is dropped, but ``<name>`` inside a code span is text.
    heading = "".join(part if index % 2 else re.sub(r"<[^>]+>", "", part)
                      for index, part in enumerate(heading.split("`")))
    # Every space counts: "A & B" is "a--b".
    return re.sub(r"[^\w\- ]", "", heading).replace(" ", "-")


def markdown_anchors(text: str) -> set[str]:
    """The heading anchors of one document; a ``#`` in a code block is none."""
    anchors: set[str] = set()
    duplicates: dict[str, int] = {}
    fence = ""
    for line in text.splitlines():
        mark = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if mark and not fence:
            fence = mark.group(1)
        elif mark and mark.group(1).startswith(fence) and not mark.group(2).strip():
            fence = ""
        elif not fence and (heading := re.match(r"^ {0,3}#{1,6}\s+(.+)$", line)):
            slug = github_anchor(heading.group(1))
            anchor = slug
            while anchor in anchors:  # also taken by a heading "Gate 1" before
                duplicates[slug] = duplicates.get(slug, 0) + 1
                anchor = f"{slug}-{duplicates[slug]}"
            anchors.add(anchor)
    return anchors


def validate_core_contract_anchors() -> list[str]:
    """Guard local Markdown fragments in the normative engineering contracts."""
    core = [
        ROOT / "AGENTS.md",
        *(ROOT / "docs/development" / name for name in (
            "plasma-development-common.md", "plasma-fpga.md",
            "plasma-embedded.md", "plasma-manager.md", "plasma-web.md",
            "plasma-path2-cli.md", "plasma-path3-codex.md",
        )),
    ]
    errors: list[str] = []
    for source in core:
        text = source.read_text(encoding="utf-8")
        for match in LINK.finditer(text):
            destination = link_destination(match.group(1))
            if "#" not in destination or destination.startswith(("http://", "https://")):
                continue
            target, fragment = destination.split("#", 1)
            if not fragment:
                continue
            target_path = (source.parent / target).resolve() if target else source
            if not target_path.is_file() or target_path.suffix.lower() != ".md":
                continue
            if fragment not in markdown_anchors(target_path.read_text(encoding="utf-8")):
                errors.append(
                    f"{source.relative_to(ROOT)}: missing Markdown anchor: {destination}"
                )
    return errors


def validate_common_gate_ownership() -> list[str]:
    """Global approval policy belongs in AGENTS.md, not the Common contract."""
    common = (ROOT / "docs/development/plasma-development-common.md").read_text(encoding="utf-8")
    errors: list[str] = []
    if "The operating model has **exactly two user approval gate types**" in common:
        errors.append("Common contract duplicates the global Gate policy")
    if "Gate approvals and execution authorization are governed exclusively by" not in common:
        errors.append("Common contract must delegate Gate ownership to AGENTS.md")
    return errors


def validate_index_coverage() -> list[str]:
    index = DOC_INDEX.read_text(encoding="utf-8")
    linked = {
        link_destination(match.group(1)).split("#", 1)[0]
        for match in LINK.finditer(index)
    }
    errors: list[str] = []
    for path in sorted((ROOT / "docs").rglob("*.md")):
        if path == DOC_INDEX:
            continue
        relative = path.relative_to(ROOT / "docs").as_posix()
        if relative not in linked:
            errors.append(f"docs/README.md: missing index entry for {relative}")
    return errors


INDEX_STATUSES = ("Current", "Reference", "Plan", "Historical")
INDEX_ENTRY = re.compile(r"^- \*\*(?P<status>[^*]+)\*\*(?P<after>.*)$")
UNSTATUSED_INDEX_SECTIONS = ("## Component contracts outside `docs/`",)


def validate_index_statuses(index: str) -> list[str]:
    """Each index entry has exactly one lifecycle status and appears once."""
    errors: list[str] = []
    seen: dict[str, int] = {}
    section = ""
    for number, line in enumerate(index.splitlines(), start=1):
        if line.startswith("## "):
            section = line
            continue
        if not line.startswith("- "):
            continue
        match = INDEX_ENTRY.match(line)
        if match is None:
            if section not in UNSTATUSED_INDEX_SECTIONS:
                errors.append(f"docs/README.md:{number}: index entry has no **Status**")
            continue
        status = match.group("status")
        if status not in INDEX_STATUSES:
            errors.append(
                f"docs/README.md:{number}: status '{status}' is not one of {', '.join(INDEX_STATUSES)}"
            )
        after = match.group("after")
        if not re.match(r"^(?: · `[^`]+`)* — ", after):
            errors.append(f"docs/README.md:{number}: expected '- **Status** · `tag` — [link](path)' format")
        link = LINK.search(after)
        if link is None:
            errors.append(f"docs/README.md:{number}: index entry has no link")
            continue
        target = link_destination(link.group(1)).split("#", 1)[0]
        if target in seen:
            errors.append(f"docs/README.md:{number}: duplicate index entry for {target} (first at line {seen[target]})")
        else:
            seen[target] = number
    return errors


def self_test_index_statuses() -> list[str]:
    good = "## A\n\n- **Current** · `PR #1` — [A](a.md)：x\n- **Plan** — [B](b.md)\n"
    bad = "## A\n\n- **Gate 1 Draft** — [A](a.md)\n- **Current** — [A](a.md)\n- [C](c.md)\n"
    errors: list[str] = []
    if validate_index_statuses(good):
        errors.append("index status guard rejects a valid index")
    if len(validate_index_statuses(bad)) != 3:
        errors.append("index status guard misses an invalid status, duplicate or unstatused entry")
    return errors


def source_integer(path: Path, name: str, pattern: str) -> int:
    match = re.search(pattern, path.read_text(encoding="utf-8"), re.MULTILINE)
    if match is None:
        raise ValueError(f"cannot resolve {name} from {path.relative_to(ROOT)}")
    return int(match.group(1))


def validate_contract_facts(markdown: list[Path]) -> list[str]:
    errors: list[str] = []
    config_doc = (ROOT / "docs/architecture/configuration-architecture.md").read_text(encoding="utf-8")
    gateway_doc = (ROOT / "docs/architecture/gateway-communication-recovery.md").read_text(encoding="utf-8")

    config_version = source_integer(
        ROOT / "utilities/plasmactl/backends/plasmactl-integration",
        "deployment config version",
        r"^current_config_version=(\d+)$",
    )
    if f"PLASMA_CONFIG_VERSION={config_version}" not in config_doc:
        errors.append("configuration architecture does not match plasmactl schema version")

    settings_source = ROOT / "software/python/plasma_web/gateway_settings.py"
    timeout = source_integer(
        settings_source,
        "Gateway timeout default",
        r"^DEFAULT_PPU_REQUEST_TIMEOUT_MS\s*=\s*([\d_]+)$",
    )
    retries = source_integer(
        settings_source,
        "Gateway retry default",
        r"^DEFAULT_PPU_RETRY_COUNT\s*=\s*([\d_]+)$",
    )
    minimum = source_integer(
        settings_source,
        "Gateway timeout minimum",
        r"^MIN_PPU_REQUEST_TIMEOUT_MS\s*=\s*([\d_]+)$",
    )
    maximum = source_integer(
        settings_source,
        "Gateway timeout maximum",
        r"^MAX_PPU_REQUEST_TIMEOUT_MS\s*=\s*([\d_]+)$",
    )
    max_retries = source_integer(
        settings_source,
        "Gateway retry maximum",
        r"^MAX_PPU_RETRY_COUNT\s*=\s*([\d_]+)$",
    )
    required_gateway_facts = (
        str(timeout),
        str(retries),
        f"{minimum}–{maximum}",
        f"0–{max_retries}",
        "GET  /api/settings/gateway",
        "POST /api/settings/gateway",
    )
    for fact in required_gateway_facts:
        if fact not in gateway_doc:
            errors.append(f"Gateway communication document is missing executable fact: {fact}")

    errors_source = (ROOT / "software/python/plasma_core/errors.py").read_text(encoding="utf-8")
    errors_doc = (ROOT / "software/python/docs/errors.md").read_text(encoding="utf-8")
    declared_errors = re.findall(r'^\s{4}([A-Z][A-Z0-9_]+)\s*=\s*"(E\d{4})"$', errors_source, re.MULTILINE)
    for error_name, error_code in declared_errors:
        if f"| {error_code} | {error_name} |" not in errors_doc:
            errors.append(f"error documentation is missing {error_code} {error_name}")

    current_documents = [
        path for path in markdown
        if path.relative_to(ROOT).as_posix() != "docs/architecture/multi-programmer-sites.md"
        and path.name != "CHANGELOG.md"
    ]
    for path in current_documents:
        relative = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        if relative.startswith("software/python/tests/"):
            continue
        if "PLASMA32" in text:
            errors.append(f"{relative}: retired PLASMA32 marker in current documentation")
        if re.search(r"Protocol v3\.2|protocol v3\.2", text):
            errors.append(f"{relative}: retired Protocol v3.2 presented as current guidance")

    retired_names = (
        "engineering-programming-ui-v2.md",
        "production-server-batch-ui.md",
        "engineering-firmware-observability-test-plan.md",
        "engineering-firmware-cache-runtime.spec.ts",
    )
    for path in markdown:
        text = path.read_text(encoding="utf-8")
        relative = path.relative_to(ROOT).as_posix()
        for retired in retired_names:
            if retired in text:
                errors.append(f"{relative}: references retired file {retired}")

    gateway_sources = list((ROOT / "software/python").rglob("*.py"))
    for path in gateway_sources:
        text = path.read_text(encoding="utf-8")
        if "gateway_legacy" in text:
            errors.append(f"{path.relative_to(ROOT)}: references retired Gateway base module")
    return errors


def main() -> int:
    markdown = repository_markdown()
    errors = [
        *validate_headings_and_links(markdown),
        *validate_core_contract_anchors(),
        *validate_common_gate_ownership(),
        *validate_index_coverage(),
        *self_test_index_statuses(),
        *validate_index_statuses(DOC_INDEX.read_text(encoding="utf-8")),
        *validate_contract_facts(markdown),
    ]
    if errors:
        print("Documentation integrity: FAIL", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print(f"Documentation integrity: PASS ({len(markdown)} Markdown files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
