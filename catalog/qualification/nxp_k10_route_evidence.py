"""Source-locked K10 admission metadata; not an executable backend."""

import hashlib
import re

from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError
from catalog.qualification.route_evidence_admission import AdmittedRouteCandidateRegistry, RouteEvidence

PROVIDER_ID = "pemicro-cyclone-k10-research"
PROVIDER_BASE = "https://www.pemicro.com/arm/device_support/NXP_Kinetis/K1x/"
COHORT_SHA256 = "a68f2029bd2e89fae2b74f7252b2587dff1cae1440a815b0122dab46f3ff5f01"
PE_INDEX_SHA256 = "4c1a6b7a46374f0d16443cd24fcc441bb7bfb7ad7476fef6e43a30e6db112b92"
SOURCE_TYPE = "official_nxp_exact_material_and_reviewed_pemicro_pflash"
_IDENTITY = {
    '100': ('https://www.nxp.com/products/K10_100?tab=Package_Quality_Tab', '1c069636f478db13c10e420ac1ad807564f2def777bfb7f7674bdd9d3e1f868b'),
    '120': ('https://www.nxp.com/products/K10_120?tab=Package_Quality_Tab', '6373e294d40b34c3ad5b2471e91d03e71b26367ea80acc3d4c9aa19a0fd78c37'),
    '50': ('https://www.nxp.com/products/K10_50?tab=Package_Quality_Tab', '471b0e97adb612f2e71cfba957b9e7628e1ed4004ae86c31455744f745ee4580'),
    '72': ('https://www.nxp.com/products/K10_72?tab=Package_Quality_Tab', 'd154c6db289db10895038ac43898c55ef57412a08383000a45cd342525a74d66'),
}
_ALGORITHMS = {
    'K10DN128M5': (128, 'freescale_k10dn128m5_1x32x32k_pflash.arp', '0d7e60c100f7b485b621e81c0fbb6f1bbcf500d900804f9a8ef450009b153f69', '50'),
    'K10DN32M5': (32, 'freescale_k10dn32m5_1x32x8k_pflash.arp', '8e9aa43ac6a1d8283175a507833d4f597d6841e8cda244b1b4d0542257b0958d', '50'),
    'K10DN512M10': (512, 'freescale_k10dn512m10_1x32x128k_pflash.arp', '2cb04094162c8b6ff76c46766f277815bcb72c78f117b8ea4a92b7876bd1f7f3', '100'),
    'K10DN64M5': (64, 'freescale_k10dn64m5_1x32x16k_pflash.arp', '643fd5de7a8d12e845dc15015b8d170e86644a86596200bf6f1d8951c981b8af', '50'),
    'K10DX128M10': (128, 'freescale_k10dx128m10_pflash_dflash_eeprom.arp', '70fb02545679f0a3d40c44ec512e62f5e3d9448ae58e82820b826cab0d4610de', '100'),
    'K10DX128M5': (128, 'freescale_k10dx128m5_pflash_dflash_eeprom.arp', '834528b7e3213d50ec9ed855262e1b30e3be6368a0abffd9dff779a4543ee5ea', '50'),
    'K10DX128M7': (128, 'freescale_k10dx128m7_pflash_dflash_eeprom.arp', 'dde73e8fe49da1e8ec46f913808f83012f943ba67db7b5357f2b7262adcad8cb', '72'),
    'K10DX256M10': (256, 'freescale_k10dx256m10_pflash_dflash_eeprom.arp', 'f7d5357d5fd5a5067b4f2a55ab87a61dec5e3648f746ad3fd8890dfa245fa105', '100'),
    'K10DX256M7': (256, 'freescale_k10dx256m7_pflash_dflash_eeprom.arp', '9638c34c3e2b708a1dee9087b3b98c9cbb28aa7977a53ffa8f040c242ed8f0d2', '72'),
    'K10DX32M5': (32, 'freescale_k10dx32m5_pflash_dflash_eeprom.arp', '5c23da1e7ea64a208a584186eb134137a60bdb1fb6260b2fb5f9f176e68292c6', '50'),
    'K10DX64M5': (64, 'freescale_k10dx64m5_pflash_dflash_eeprom.arp', 'c2632762c5c408fe5073ec0fd8eaf9e47cfbd212e3e7aecfca88ed429df1faca', '50'),
    'K10DX64M7': (64, 'freescale_k10dx64m7_pflash_dflash_eeprom.arp', 'f6a6f483f8492a0c7d381da98a89e9f9fb54fdb8cab0d2aa07436877b3950a0d', '72'),
    'K10FN1M0M12': (1024, 'freescale_k10fn1m0m12_1x32x256k_pflash.arp', '8fd62530d37c260390181d08f6a540bcd936e31dddd0627fadb156b38c20fd3f', '120'),
    'K10FX512M12': (512, 'freescale_k10fx512m12_pflash_dflash_eeprom.arp', 'e2837f3b19b6aebf2cf068cb0b62b83b9fffc75cb7521d16c36cf511d69125c6', '120'),
}
_DOCUMENTS = {
    'https://www.nxp.com/docs/en/data-sheet/K10P100M100SF2V2.pdf': 'a0d2b91b106d58f38727415cd36cde5390e775806561a23612eb07c1c65622a0',
    'https://www.nxp.com/docs/en/data-sheet/K10P100M72SF1.pdf': '23b35d36edf4ce0b252f5052eed77e9d1b45d3de9fce92bb36dcd7836ad60c0c',
    'https://www.nxp.com/docs/en/data-sheet/K10P121M100SF2V2.pdf': '9f657362c5efbb21422f6ad169ec2da754fbb75879104d58e7a7d7de465286ae',
    'https://www.nxp.com/docs/en/data-sheet/K10P144M100SF2V2.pdf': 'e7f8244913e95cc425ed85fa1c17cc377486ac14d7d7d33e8e881f04b76ff9c8',
    'https://www.nxp.com/docs/en/data-sheet/K10P144M120SF3.pdf': '74793ee3817ed8bce06269a196746f602c7211079c7c58c9794f8f35c33f8557',
    'https://www.nxp.com/docs/en/data-sheet/K10P32M50SF0.pdf': 'd6d66b6075c58aa6a023e6a24aecd4108e54d31144c2e9f7decb1e13daebea1a',
    'https://www.nxp.com/docs/en/data-sheet/K10P48M50SF0.pdf': '31d56e303fbb329ac5a2e197203afd5ab133939fab380df844facb2bea1e6832',
    'https://www.nxp.com/docs/en/data-sheet/K10P64M50SF0.pdf': 'e842505b0fdf738f1e7dc4532c45e83db60ebb84e875f39cdaa097143fd18626',
    'https://www.nxp.com/docs/en/data-sheet/K10P64M72SF1.pdf': '450ff241f661dd27cd7da64eb528c43e60b7417de79f10053eee11fbe08ded39',
}
_EXACT = re.compile(r"MK10(DN|DX|FN|FX)(32|64|128|256|512|1M0)(V[A-Z]{2})(5|7|10|12)R?")
_PACKAGE_PINS = re.compile(r"(?:LQFP|HVQFN|LFBGA|LBGA)([0-9]+)")


def admitted_nxp_k10_programming_routes(catalog: DeviceCatalog) -> AdmittedRouteCandidateRegistry:
    rows = sorted(
        (r for r in catalog.records if (r.vendor, r.family) == ("NXP", "K10")),
        key=lambda row: row.identifier,
    )
    if not rows:
        return AdmittedRouteCandidateRegistry(catalog, ())
    if len(rows) != 64 or len({row.identifier for row in rows}) != 64:
        raise DeviceCatalogIntegrityError("K10 admission: exact 64-row cohort drifted")

    reviewed = []
    exact_identity = []
    material_numbers = set()
    for row in rows:
        src = row.source_reference or ""
        base = row.base_device or ""
        route = _ALGORITHMS.get(base)
        exact = _EXACT.fullmatch(row.identifier)
        material = re.search(r"Material/12NC ([0-9]{12}), Active;", src)
        package = _PACKAGE_PINS.fullmatch(row.package or "")
        document = re.search(r"NXP ordering P-Flash (https://www.nxp.com/\S+) SHA256 ([0-9a-f]{64});", src)
        if not route or not exact or not material or not package or not document:
            raise DeviceCatalogIntegrityError("K10 admission: missing exact source evidence: " + row.identifier)
        size, alg, route_hash, freq = route
        identity_url, identity_hash = _IDENTITY[freq]
        source_url = f"{PROVIDER_BASE}{base}/index.cfm"
        exact_provider_url = f"{PROVIDER_BASE}{base}/{row.identifier}/index.cfm"
        if (
            base != f"K10{exact[1]}{exact[2]}M{exact[4]}" or material[1] in material_numbers
            or row.mapping_status != "no_mapping" or row.target_config
            or row.source_type != SOURCE_TYPE or row.source_authority != identity_url
            or f"manufacturer HTML SHA256 {identity_hash};" not in src
            or f"basePartNumber={base};" not in src
            or f"https://www.nxp.com/webapp/chemical-content/{row.identifier}.html;" not in src
            or _DOCUMENTS.get(document[1]) != document[2]
            or f"PEmicro Exact {exact_provider_url}; device index SHA256 {PE_INDEX_SHA256}" not in src
            or row.pin_count != package[1] or row.flash_size != f"{size} KiB"
        ):
            raise DeviceCatalogIntegrityError("K10 admission: identity/route drift: " + row.identifier)
        material_numbers.add(material[1])
        exact_identity.append("|".join((row.identifier, base, row.package or "", row.flash_size, src)))
        reviewed.append(RouteEvidence(
            manufacturer="NXP", exact_icpn=row.identifier, base_device=base,
            identity_source=identity_url, identity_sha256=identity_hash, base_device_source=src,
            provider_id=PROVIDER_ID, provider_version="not published; HTML source locked by SHA-256",
            provider_source_commit="", route_kind="OFFICIAL_PATH",
            route_source_path=source_url, route_source_blob="", route_source_sha256=route_hash,
            applicability="EXACT_ICPN",
            applicability_source=(
                f"PEmicro Cyclone ARM SWD/JTAG, exact device {exact_provider_url}, {alg}; "
                f"{size} KiB normal on-chip P-Flash per NXP ordering source {document[1]}. "
                "Data Flash, FlexNVM, EEPROM and protected regions excluded; not an OpenOCD mapping."
            ),
        ))
    if hashlib.sha256("\n".join(exact_identity).encode()).hexdigest() != COHORT_SHA256:
        raise DeviceCatalogIntegrityError("K10 admission: reviewed identity custody digest drift")
    return AdmittedRouteCandidateRegistry(catalog, tuple(reviewed))
