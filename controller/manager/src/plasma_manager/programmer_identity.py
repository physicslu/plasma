"""Which Programmers this Controller trusts, and whether a PPU runs one of them (#2052).

Compared before anything of a Batch reaches a PPU. The PPU's own report is read
over the authenticated Platform status; the Site session of every Job proves the
Programmer again on the PPU, so this check replaces nothing there.
"""
from __future__ import annotations

from typing import Any, Mapping

NATIVE_PROVIDER = "plasma-native-stm32f1"

#: Component of the Platform Inventory -> the released Programmers. OpenOCD: the
#: armv7l pin of release/plasma-openocd-engine-artifacts.json. The native program
#: has no version of its own; CI compares every built PPU Runtime with this digest.
TRUSTED: dict[str, tuple[dict[str, Any], ...]] = {
    "openocd-engine": ({
        "version": "0.12.0+dev-5088db4c9154-1699c7d9214fcc33",
        "executable_sha256": "e33bbd59f72615323fecb08b172a0fbce08e2718abaeb6be7d9b6f1f6782c483",
        "admission_sha256": "042166c22d0bbb1417d5162c0393a64c301cdef9a84fc8471e851f29d7e7051f",
        "package_sha256": "1699c7d9214fcc333d7439c6078745a571f476a06e9dc2beee517c6c9de6319c",
        "driver_abi": "plasma_swd:5"},),
    "native-programmer": ({
        "executable_sha256": "d08358f05b40146f599a7ca1a73afce248330945336db8e876260d5141b61a81",
        "driver_abi": "plasma_swd:5"},),
}

#: Component -> the Programmer Package file of its released Programmer (the first one
#: in TRUSTED), as scripts/programmer-package.py builds it.
PACKAGES: dict[str, dict[str, Any]] = {
    "openocd-engine": {
        "sha256": "f8575aad7b37d33416eec6f6682d1d1aacc77cf8a3c4dfbb2ca1eb5c73629a09", "size": 11127794},
    "native-programmer": {
        "sha256": "28e64443c215c482f9c3f7ed3bcedef165c8e62ad2e586f281de3e0c8a8e883b", "size": 383873},
}


class ProgrammerRefused(ValueError):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code


def component_of(route: Any) -> str | None:
    """The Programmer a Route runs; None: a Mock or an interface without one."""
    if route.flash_profile is None or route.site_interface != "openocd":
        return None
    return "native-programmer" if route.provider_id == NATIVE_PROVIDER else "openocd-engine"


def check(route: Any, platform: Mapping[str, Any],
          expected: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """The proven identity, for the record of the Run; refuses any doubt.

    ``expected``: the one Programmer of a Project; another released one is refused."""
    name = component_of(route)
    if name is None:
        return None
    inventory = (platform.get("bootstrap") or {}).get("inventory")
    components = inventory.get("components") if isinstance(inventory, Mapping) else None
    if not isinstance(components, list):
        raise ProgrammerRefused("programmer_identity_unavailable",
                                "the PPU did not answer with its installed components")
    found = [item for item in components if isinstance(item, Mapping) and item.get("id") == name]
    if len(found) != 1 or not isinstance(found[0].get("programmer"), Mapping):
        if len(found) == 1 and found[0].get("installed") is False and "programmer" in found[0]:
            raise ProgrammerRefused("programmer_not_installed",
                                    f"{name} is not ready on the PPU: {found[0].get('detail')}")
        raise ProgrammerRefused("programmer_identity_not_reported",
                                f"the PPU software does not report the identity of {name}; "
                                "update the PPU")
    seen = found[0]["programmer"]
    pins = TRUSTED[name] if expected is None else (
        {key: value for key, value in expected.items() if key != "component"},)
    differ = [sorted(key for key, value in pin.items() if seen.get(key) != value)
              for pin in pins]
    if [] not in differ:
        nearest = min(differ, key=len)
        raise ProgrammerRefused(
            "programmer_version_mismatch" if "version" in nearest else "programmer_identity_mismatch",
            f"{name} on the PPU is not "
            f"{'a released Programmer of this Controller' if expected is None else 'the Programmer of this Project'} "
            f"(different: {', '.join(nearest)})")
    return {"component": name, **{key: seen.get(key) for key in (
        "version", "executable_sha256", "admission_sha256", "package_sha256", "driver_abi",
        "not_proved")}}
