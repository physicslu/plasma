"""The Kit uses the same-run pin-verified artifact from the sole Engine producer."""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[3]
Z2 = (ROOT / ".github/workflows/z2-ps-release.yml").read_text(encoding="utf-8")
ENGINE = (ROOT / ".github/workflows/plasma-openocd-engine.yml").read_text(encoding="utf-8")
PINS = "release/plasma-openocd-engine-artifacts.json"


def test_kit_calls_the_only_automatic_engine_producer():
    job = Z2.split("\n  plasma-openocd-engine:\n", 1)[1].split("\n  z2-ps-kit:\n", 1)[0]
    assert "uses: ./.github/workflows/plasma-openocd-engine.yml" in job
    assert "reproducibility: false" in job
    assert "workflow_call:" in ENGINE and "workflow_dispatch:" in ENGINE
    assert "\n  pull_request:" not in ENGINE and "\n  push:" not in ENGINE
    # The protected build compares these files as Git pathspecs without
    # invoking them. Check the remaining shell for another producer.
    shell = re.sub(
        r'^ +git diff --quiet "\$GITHUB_SHA" "\$CANDIDATE_BUILD" --(?: +[\w./-]+)+$',
        "", Z2.replace("\\\n", ""), flags=re.MULTILINE)
    assert "scripts/build-plasma-openocd.sh " not in shell
    assert "scripts/package-plasma-openocd.sh " not in shell
    kit = Z2.split("\n  z2-ps-kit:\n", 1)[1].split("\n  swpc-release-archive:\n", 1)[0]
    needs = next(line.strip() for line in kit.splitlines() if line.startswith("    needs: "))
    assert needs.startswith("needs: [") and needs.endswith("]")
    assert set(needs[len("needs: ["):-1].split(", ")) == {
        "scope-ps-kit", "ppu-release", "z2-python-runtime", "plasma-openocd-engine",
    }
    assert "if: needs.scope-ps-kit.outputs.kit == 'true'" in kit
    for forbidden in ("build-openocd-runtime.sh", "release/openocd-artifacts.json", "openocd-runtime.json"):
        assert forbidden not in Z2


def test_shared_producer_preserves_cache_order_and_pin_checks():
    order = [ENGINE.index(name) for name in (
        "Restore the pinned ARMv7 engine artifact",
        "Restore qualified ARMv7 artifact by immutable pin",
        "Restore sealed ARMv7 compile by exact input identity",
        "Compile ARMv7 on cold miss or explicit reproducibility",
        "Verify candidate and record actual reuse mode",
        "Verify pinned primary and any required independent replica",
        "Upload the Kit-pinned Unified engine",
    )]
    assert order == sorted(order)
    assert "plasma-openocd-engine-artifact-v1-armv7l-" in ENGINE
    assert "plasma-openocd-compile-v1-armv7l-" in ENGINE
    assert "steps.compile-cache.outputs.cache-matched-key == ''" in ENGINE
    assert "check-pin" in ENGINE and PINS in ENGINE
    assert "github.ref == 'refs/heads/main'" in ENGINE


def test_kit_ships_only_the_exact_verified_same_run_artifact():
    assert "name: plasma-openocd-${{ steps.compare.outputs.engine_id }}-linux-armv7l-${{ github.sha }}" in ENGINE
    kit = Z2.split("\n  z2-ps-kit:\n", 1)[1]
    assert "pattern: plasma-openocd-*-linux-armv7l-${{ github.sha }}" in kit
    assert 'test "${#openocd_archives[@]}" -eq 1' in kit
    assert "check-pin" in kit and PINS in kit
