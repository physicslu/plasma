"""The documentation check accepts a link to a real heading and refuses any other."""
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts/tests/test-documentation-integrity.py"
spec = importlib.util.spec_from_file_location("documentation_integrity", SCRIPT)
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

TEXT = """# Title

## Verification and evidence
## Gates & Locks
## Use `plasmactl <alias>` now ##
## See [the plan](plan.md)
## Gate 1
## Gate 1
## 部署 規則
```sh
# not a heading
```
"""


def test_anchors_follow_the_rules_of_github():
    assert check.markdown_anchors(TEXT) == {
        "title", "verification-and-evidence", "gates--locks", "use-plasmactl-alias-now",
        "see-the-plan", "gate-1", "gate-1-1", "部署-規則"}


@pytest.mark.parametrize("headings,anchors", [
    (["Gate", "Gate-1", "Gate"], {"gate", "gate-1", "gate-2"}),
    (["Gate", "Gate", "Gate-1"], {"gate", "gate-1", "gate-1-1"}),
    (["Gate-1", "Gate", "Gate", "Gate"], {"gate-1", "gate", "gate-2", "gate-3"}),
    (["Gate", "Gate-1", "Gate-2", "Gate", "Gate-1"],
     {"gate", "gate-1", "gate-2", "gate-3", "gate-1-1"})])
def test_two_headings_never_share_an_anchor(headings, anchors):
    found = check.markdown_anchors("".join(f"## {heading}\n" for heading in headings))
    assert found == anchors and len(found) == len(headings)


@pytest.mark.parametrize("link,errors", [
    ("#verification-and-evidence", 0), ("other.md#gate-1-1", 0),
    ("#no-such-heading", 1), ("other.md#not-a-heading", 1)])
def test_core_contract_links(tmp_path, monkeypatch, link, errors):
    docs = tmp_path / "docs/development"
    docs.mkdir(parents=True)
    for name in ("plasma-development-common.md", "plasma-fpga.md", "plasma-embedded.md",
                 "plasma-manager.md", "plasma-web.md", "plasma-path2-cli.md", "plasma-path3-codex.md"):
        (docs / name).write_text(TEXT, encoding="utf-8")
    (docs / "other.md").write_text(TEXT, encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text(TEXT, encoding="utf-8")
    (docs / "plasma-web.md").write_text(TEXT + f"\n[link]({link})\n", encoding="utf-8")
    monkeypatch.setattr(check, "ROOT", tmp_path)
    found = check.validate_core_contract_anchors()
    assert len(found) == errors, found
