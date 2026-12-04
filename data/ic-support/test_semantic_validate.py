#!/usr/bin/env python3
from __future__ import annotations

import copy
import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent
VALIDATOR_PATH = HERE / "semantic_validate.py"


def load_validator_module():
    spec = importlib.util.spec_from_file_location("ic_support_semantic_validate", VALIDATOR_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load semantic_validate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def expect_failure(module, rule_id: str, fn, *args) -> None:
    try:
        fn(*args)
    except module.SemanticValidationError as exc:
        assert str(exc).startswith(f"{rule_id}:"), str(exc)
        return
    raise AssertionError(f"expected {rule_id} failure")


def profile_by_kind(profiles, kind: str, profile_id: str | None = None):
    matches = [profile for profile in profiles.values() if profile.get("kind") == kind]
    if profile_id is not None:
        exact = [profile for profile in matches if profile.get("profile_id") == profile_id]
        assert len(exact) == 1, (kind, profile_id, len(exact))
        return exact[0]
    if kind == "memory_geometry":
        return matches[0]
    assert len(matches) == 1, (kind, len(matches))
    return matches[0]


def test_current_profiles_pass(module) -> None:
    registry = module.load_json(module.RULES_FILE)
    module.validate_rule_registry(registry)
    profiles = module.load_profiles()
    module.validate_profile_set(profiles)


def test_v001_rejects_qwen_bad_mask(module) -> None:
    profiles = module.load_profiles()
    for profile_id in (
        "stm32f1-medium-density-flash-v0",
        "stm32f1-high-density-flash-v0",
    ):
        programming = copy.deepcopy(
            profile_by_kind(profiles, "programming", profile_id=profile_id)
        )
        programming["data"]["operation_mode_mask"] = "0x3B"
        expect_failure(module, "V001", module.validate_numeric_masks, programming)


def test_v007_rejects_representation_mix(module) -> None:
    profiles = module.load_profiles()
    security = copy.deepcopy(profile_by_kind(profiles, "security"))
    security["data"]["read_protection"]["representations"]["encoded_halfword"] = "0x00A5"
    expect_failure(module, "V007", module.validate_security_representations, security)


def test_v008_rejects_bad_geometry(module) -> None:
    profiles = module.load_profiles()
    geometry = copy.deepcopy(profile_by_kind(profiles, "memory_geometry"))
    geometry["data"]["page_count"] *= 2
    expect_failure(module, "V008", module.validate_geometry, geometry)

    f4 = copy.deepcopy(profile_by_kind(profiles, "memory_geometry",
                                       profile_id="stm32f4-1024k-sector-v1"))
    module.validate_geometry(f4)
    f4["data"]["variants"][1]["sectors"][12]["address"] = "0x08000001"
    expect_failure(module, "V008", module.validate_geometry, f4)


def test_v009_rejects_unaligned_and_out_of_range_access(module) -> None:
    profiles = module.load_profiles()
    geometries = [profile for profile in profiles.values() if profile.get("kind") == "memory_geometry"]
    c8 = next(profile for profile in geometries if profile["profile_id"] == "stm32f103c8-64k-v0")
    data = c8["data"]

    module.validate_program_address(data, 0x08000000, width_bytes=2, alignment_bytes=2)
    module.validate_program_address(data, 0x0800FFFE, width_bytes=2, alignment_bytes=2)
    expect_failure(module, "V009", module.validate_program_address, data, 0x08000001, 2, 2)
    expect_failure(module, "V009", module.validate_program_address, data, 0x08010000, 2, 2)
    expect_failure(module, "V009", module.validate_program_address, data, 0x0800FFFF, 2, 2)


def _g4_page_geometry(size):
    variants = []
    for dbank in (0, 1):
        count = dbank + 1
        page = 4096 if not dbank else 2048
        variants.append({"bank_mode": "dual" if dbank else "single", "dbank": dbank,
                         "erase_unit_bytes": page, "page_count": size // page,
                         "banks": [{"bank": index + 1,
                                    "start": f"0x{0x08000000 + index * 0x40000:08X}",
                                    "size_bytes": size // count,
                                    "page_count": size // count // page,
                                    "first_page_index": index * (size // count // page)}
                                   for index in range(count)]})
    return {"main_flash_start": "0x08000000", "main_flash_size_bytes": size,
            "main_flash_end": f"0x{0x08040000 + size // 2 - 1:08X}",
            "erase_unit": "page", "program_unit": "doubleword", "program_unit_bytes": 8,
            "variants": variants}


def test_g4_dbank_geometry_and_gap(module):
    for size in (128 * 1024, 256 * 1024, 512 * 1024):
        data = _g4_page_geometry(size)
        profile = {"kind": "memory_geometry", "data": data}
        module.validate_geometry(profile)
        module.validate_program_address(data, 0x08000000 + size - 8, 8, 8, dbank=0)
        module.validate_program_address(data, 0x08040000 + size // 2 - 8, 8, 8, dbank=1)
        module.validate_program_address(data, 0x08040000, 8, 8, dbank=1)
        for bad in (None, True, 2):
            try:
                module.validate_program_address(data, 0x08000000, 8, 8, dbank=bad)
            except module.SemanticValidationError as exc:
                assert str(exc).startswith("V009:")
            else:
                raise AssertionError("invalid DBANK accepted")
        if size < 512 * 1024:
            for start, width in ((0x08000000 + size // 2, 8),
                                 (0x08000000 + size // 2 - 8, 16)):
                try:
                    module.validate_program_address(data, start, width, 8, dbank=1)
                except module.SemanticValidationError as exc:
                    assert str(exc).startswith("V009:")
                else:
                    raise AssertionError("Flash gap accepted")
        else:
            module.validate_program_address(data, 0x0803FFF8, 16, 8, dbank=1)
        broken = copy.deepcopy(profile)
        broken["data"]["variants"][1]["banks"][1]["start"] = "0x08020000"
        expect_failure(module, "V008", module.validate_geometry, broken)
        broken = copy.deepcopy(profile)
        broken["data"]["variants"][1]["banks"][1]["first_page_index"] = 0
        expect_failure(module, "V008", module.validate_geometry, broken)


def test_rule_registry_tracks_execution_ir_boundary(module) -> None:
    registry = module.load_json(module.RULES_FILE)
    by_id = {entry["id"]: entry for entry in registry["rules"]}
    for rule_id in {"V001", "V002", "V003", "V004", "V005", "V006", "V007", "V008", "V011", "V012", "V013"}:
        assert by_id[rule_id]["status"] == "implemented"
    assert by_id["V009"]["status"] == "partial"
    assert by_id["V010"]["status"] == "requires_execution_ir"
    assert by_id["V014"]["status"] == "requires_review_artifact_contract"


def main() -> int:
    module = load_validator_module()
    test_current_profiles_pass(module)
    test_v001_rejects_qwen_bad_mask(module)
    test_v007_rejects_representation_mix(module)
    test_v008_rejects_bad_geometry(module)
    test_v009_rejects_unaligned_and_out_of_range_access(module)
    test_g4_dbank_geometry_and_gap(module)
    test_rule_registry_tracks_execution_ir_boundary(module)
    print("IC Support semantic-validator tests PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
