from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

import pytest
import yaml

from plasma_core.config import PPUConfig, PlasmaConfig, ServerConfig, SiteConfig, load_config
from plasma_core.errors import ErrorCode, PlasmaError


class ConfigTests(unittest.TestCase):
    def test_default_file_enables_two_of_eight_sites(self) -> None:
        config = load_config(Path(__file__).parents[1] / "config" / "plasma.yaml")
        self.assertEqual(config.server.max_supported_sites, 8)
        self.assertEqual(config.ppu.id, "z2-dev-01")
        self.assertEqual(config.ppu.facility_id, "swpc-lab")
        self.assertEqual(config.ppu.model, "PYNQ-Z2")
        self.assertEqual(config.site_count, 8)
        self.assertEqual(config.enabled_site_count, 2)
        self.assertEqual([item.id for item in config.sites if item.enabled], [1, 2])
        self.assertEqual([item.id for item in config.sites], list(range(1, 9)))
        self.assertTrue(config.server.output_root.is_absolute())

    def test_domain_identity_is_one_based(self) -> None:
        config = PlasmaConfig(
            server=ServerConfig(max_supported_sites=4, max_concurrent_jobs=1),
            sites=[SiteConfig(id=1, enabled=True), SiteConfig(id=2)],
        )
        config.validate()
        self.assertEqual(config.ppu.id, "local-ppu")
        self.assertEqual(config.ppu.facility_id, "default-facility")
        self.assertEqual(config.site_count, 2)
        self.assertEqual(config.enabled_site_count, 1)

    def test_site_zero_is_rejected(self) -> None:
        config = PlasmaConfig(
            server=ServerConfig(max_supported_sites=2, max_concurrent_jobs=1),
            sites=[SiteConfig(id=0, enabled=True)],
        )
        with self.assertRaises(PlasmaError) as caught:
            config.validate()
        self.assertEqual(caught.exception.code, ErrorCode.CONFIG_INVALID)

    def test_site_id_requires_integer_without_coercion(self) -> None:
        for value in (True, 1.0, 1.5, "1"):
            with self.subTest(site_id=value):
                config = PlasmaConfig(
                    server=ServerConfig(max_supported_sites=2, max_concurrent_jobs=1),
                    sites=[SiteConfig(id=value)],  # type: ignore[arg-type]
                )
                with self.assertRaises(PlasmaError) as caught:
                    config.validate()
                self.assertEqual(caught.exception.code, ErrorCode.CONFIG_INVALID)

    def test_retired_configuration_vocabulary_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "plasma.yaml"
            path.write_text(
                "programmer:\n  id: old-node\n"
                "server:\n  max_supported_sites: 4\n  max_concurrent_jobs: 1\n"
                "channels:\n  - {id: 0, enabled: true, interface: mock}\n",
                encoding="utf-8",
            )
            with self.assertRaises(PlasmaError) as caught:
                load_config(path)
            self.assertEqual(caught.exception.code, ErrorCode.CONFIG_INVALID)
            self.assertEqual(
                caught.exception.context["unknown_fields"],
                ["channels", "programmer"],
            )

    def test_unknown_configuration_root_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "plasma.yaml"
            path.write_text(
                "server:\n  max_supported_sites: 2\n  max_concurrent_jobs: 1\n"
                "unexpected: true\n",
                encoding="utf-8",
            )
            with self.assertRaises(PlasmaError) as caught:
                load_config(path)
            self.assertEqual(caught.exception.code, ErrorCode.CONFIG_INVALID)
            self.assertEqual(caught.exception.context["unknown_fields"], ["unexpected"])

    def test_invalid_ppu_identity_rejected(self) -> None:
        config = PlasmaConfig(
            server=ServerConfig(max_supported_sites=2, max_concurrent_jobs=1),
            sites=[SiteConfig(id=1)],
            ppu=PPUConfig(id="bad ppu id"),
        )
        with self.assertRaises(PlasmaError) as caught:
            config.validate()
        self.assertEqual(caught.exception.code, ErrorCode.CONFIG_INVALID)

    def test_empty_facility_identity_rejected(self) -> None:
        config = PlasmaConfig(
            server=ServerConfig(max_supported_sites=2, max_concurrent_jobs=1),
            sites=[SiteConfig(id=1)],
            ppu=PPUConfig(id="ppu-1", facility_id=""),
        )
        with self.assertRaises(PlasmaError) as caught:
            config.validate()
        self.assertEqual(caught.exception.code, ErrorCode.CONFIG_INVALID)

    def test_duplicate_site_rejected(self) -> None:
        config = PlasmaConfig(
            server=ServerConfig(max_supported_sites=8, max_concurrent_jobs=1),
            sites=[SiteConfig(id=1), SiteConfig(id=1)],
        )
        with self.assertRaises(PlasmaError) as caught:
            config.validate()
        self.assertEqual(caught.exception.code, ErrorCode.CONFIG_INVALID)

    def test_more_than_eight_sites_rejected(self) -> None:
        config = PlasmaConfig(
            server=ServerConfig(max_supported_sites=9),
            sites=[],
        )
        with self.assertRaises(PlasmaError):
            config.validate()

    def test_hex_register_base(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "plasma.yaml"
            path.write_text(
                "server:\n  max_supported_sites: 8\n  max_concurrent_jobs: 1\n"
                "sites:\n  - {id: 1, enabled: true, interface: fpga, register_base: '0x100'}\n",
                encoding="utf-8",
            )
            config = load_config(path)
            self.assertEqual(config.sites[0].id, 1)
            self.assertEqual(config.sites[0].register_base, 0x100)


# ------------------------------------------------- every wrong value is refused (#2108)

VALID = {
    "ppu": {"id": "p1", "facility_id": "lab", "model": "PYNQ-Z2", "display_name": "A"},
    "server": {"host": "127.0.0.1", "port": 9900, "max_supported_sites": 8,
               "max_concurrent_jobs": 2},
    "sites": [{"id": 1, "enabled": True, "interface": "openocd"}, {"id": 2}],
}


def load(tmp_path: Path, document: object):
    path = tmp_path / "etc" / "ppu.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return load_config(path)


def changed(section: str, name: str, value: object) -> dict:
    document = copy.deepcopy(VALID)
    (document["sites"][0] if section == "sites[0]" else document[section])[name] = value
    return document


WRONG = {
    "server": {
        "host": ["", 5, None, ["127.0.0.1"]], "port": [0, -1, 65536, 99999, "9900", "abc", 9900.0, True],
        "max_supported_sites": [0, 9, 4.0, "8", None], "max_concurrent_jobs": [0, 9, 1.5, "2", True],
        "max_queue_depth_per_site": [0, 1.5, "many"], "output_root": ["", 5, None],
        "log_root": ["", 5, None], "receipt_pass_ttl_days": [0, "7", float("nan")],
        "receipt_abnormal_ttl_days": [0, -1, "30", float("inf"), True],
        "receipt_max_count": [0, 1.5, "10"], "receipt_max_storage_bytes": [0, 1.5],
        "receipt_maintenance_interval_s": [0, "60"], "server_log_max_days": [0, float("nan")],
        "server_log_max_bytes": [0, 1.5], "max_metadata_bytes": [0, -1, "big", 1.5],
        "max_map_bytes": [-1, None], "max_binary_bytes": [-1, 0, True], "receipt_max_cuont": [5]},
    "sites[0]": {
        "id": [0, 9, "1", True, 1.0, 2], "enabled": ["no", 1, None], "interface": ["swd", 1, None, ["mock"]],
        "target": ["", 103], "operation_timeout_s": [0, -1, "fast", float("nan"), float("inf"), True],
        "max_retries": [-1, 2.5, "1"], "retry_backoff_s": [-1, "x", float("nan")],
        "register_base": [-1, "here", 1.5], "mock": [[], "x", None], "openocd": [5], "timeout": [5]},
    "ppu": {"id": ["bad id", 5, ""], "facility_id": ["", None], "model": [" ", 5],
            "display_name": ["x" * 257], "name": ["A"]},
}


@pytest.mark.parametrize("section,name,value", [
    (section, name, value) for section, names in WRONG.items()
    for name, values in names.items() for value in values])
def test_a_wrong_value_is_refused_with_its_field_and_reason(tmp_path, section, name, value):
    with pytest.raises(PlasmaError) as caught:
        load(tmp_path, changed(section, name, value))
    error = caught.value
    assert error.code is ErrorCode.CONFIG_INVALID
    # "2" is the id of the second Site: that one is then the duplicate.
    where = "sites[1]" if (name, value) == ("id", 2) and type(value) is int else section
    assert error.context["field"] == f"{where}.{name}" and error.context["reason"]
    assert str(error).count(f"{where}.{name}") == 1


@pytest.mark.parametrize("document,field", [
    ({**VALID, "server": None}, "server"), ({**VALID, "server": []}, "server"),
    ({**VALID, "ppu": "p1"}, "ppu"), ({**VALID, "sites": None}, "sites"),
    ({**VALID, "sites": {"id": 1}}, "sites"), ({**VALID, "sites": [5]}, "sites[0]"),
    ({**VALID, "sites": [{"enabled": True}]}, "sites[0].id")])
def test_a_wrong_section_is_refused(tmp_path, document, field):
    with pytest.raises(PlasmaError) as caught:
        load(tmp_path, document)
    assert caught.value.code is ErrorCode.CONFIG_INVALID and caught.value.context["field"] == field


def test_every_field_has_a_rule_and_deprecated_ones_stay_valid(tmp_path):
    from dataclasses import fields
    from plasma_core import config as module
    known = {f"server.{item.name}" for item in fields(ServerConfig)}
    known |= {f"sites[].{item.name}" for item in fields(SiteConfig)}
    assert module.DEPRECATED_FIELDS < known
    assert {item.name for item in fields(ServerConfig)} == set(module._SERVER_RULES) | {
        "output_root", "log_root"}
    assert {item.name for item in fields(SiteConfig)} == set(module._SITE_RULES) | {"id"}
    document = copy.deepcopy(VALID)
    document["server"]["receipt_pass_ttl_days"] = 7
    document["sites"][0].update(operation_timeout_s=30, max_retries=1, retry_backoff_s=0)
    loaded = load(tmp_path, document)
    assert (loaded.sites[0].operation_timeout_s, loaded.sites[0].max_retries) == (30, 1)
    assert load(tmp_path, VALID).sites[1] == SiteConfig(id=2)
    assert load(tmp_path, {}).sites == []


if __name__ == "__main__":
    unittest.main()
