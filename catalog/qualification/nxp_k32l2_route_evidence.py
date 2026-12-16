"""PEmicro source evidence for the sixteen existing Canonical NXP K32L2 orders."""
from __future__ import annotations

from functools import partial

from catalog.qualification.nxp_manufacturer_device_evidence import EVIDENCE_RELATIVE_PATH

from plasma_web.device_catalog import DeviceCatalog, DeviceCatalogIntegrityError
from catalog.qualification.route_evidence_admission import AdmittedRouteCandidateRegistry, RouteEvidence


_PEMICRO = "https://www.pemicro.com/arm/device_support/NXP_Kinetis"
_NXP_PACKAGE = "https://www.nxp.com/products/K32-L2?tab=Package_Quality_Tab"
_NXP_PACKAGE_SHA256 = "f795e2e2e28cc310104eae95505753e6c7ab22c1d2c1a4f7337ce953ce0bd07f"
# Exact identity SHA-256 comes from the already locked Canonical NXP evidence.
# Each route SHA-256 belongs to the separate PEmicro exact-device page.
_ORDERS = {
    "K32L2A31VLH1A": ("935394388557", "LQFP64", "64", "256 kB",
        "e5098ce7c8321dabfa866194da63d16338931104235ff381645e80e9c3f83dae",
        "c68e6e407ce7eae7fc34d2b9455159506611595f30ea9c0aa5ab65c55ccf348c"),
    "K32L2A31VLL1A": ("935394389557", "LQFP100", "100", "256 kB",
        "ffa80c3a59f1e87322a58868977e9c90b845a1dba42ea61ee4498cc8b3e50dce",
        "c41802697c4578f79dd5815300d367697f99814c326a2c671ce6322c3b7e4b35"),
    "K32L2A41VLH1A": ("935394391557", "LQFP64", "64", "512 kB",
        "69a559820b0e4e9bbf84500d6af9cc27ccd55f982058f2c0a93297706605171c",
        "35546e1b1bbb2b521cbbe2de2c4ee70bcaa080e48f1fd43e652ed386e89b7d76"),
    "K32L2A41VLL1A": ("935394392557", "LQFP100", "100", "512 kB",
        "554ea91cc81e412fae331d2299def0e261724d8005b93611c65e833a2bfb06c5",
        "feb5d86e90806dd35b296d869596519f008e8bbf155a9112016327b30664701b"),
    "K32L2B11VFM0A": ("935392832557", "HUQFN32", "32", "64 kB",
        "0bfcc19419591bdbb156af1776c4f92d798d0a58f6192bfe288f87dfe2ec512e",
        "204696e7dbe66bd4ee8be040e2f5e3466a525c9fa65eb3c8f5c61dbe8277968d"),
    "K32L2B11VFT0A": ("935392744557", "HUQFN48", "48", "64 kB",
        "18c9ea9fe5e739e802fbedce6bd2daa4e13b7f9e018be001f8ba677d142798cb",
        "56b77fcd067822fe61bbb4280058b09ee2eac00008ec7596c2ea765b0686cf53"),
    "K32L2B11VLH0A": ("935392833557", "LQFP64", "64", "64 kB",
        "327ce12dc16328e196119d38c527da02e3086c1117d6edbb567a81dd48316b24",
        "17f68821912ffbbe43a87d540e68a5ef4e244e572a3951c4fd234a9717e4ee7f"),
    "K32L2B11VMP0A": ("935392834557", "LFBGA64", "64", "64 kB",
        "7e1dcfba638534028485231d3bd8b2862432861ab1005c433363ae04d7bf2c1f",
        "f28c8f82756f666599e934a814c9dcc125273da655781af555817e4be86b07b3"),
    "K32L2B21VFM0A": ("935392835557", "HUQFN32", "32", "128 kB",
        "cd6c8701fe97a1c73a35235eda0a550ebf76b7652d1f732277f53e19ae92c468",
        "e2f8d48334f5332ec5f916196fc1e4bc5a69d2ba9195336730123c21263335f3"),
    "K32L2B21VFT0A": ("935392836557", "HUQFN48", "48", "128 kB",
        "f5c35ab75599a8bc5de5393ba1ebec287ec811de8ad6119a2b9ae7169e1a5937",
        "c377958c63dce50ee74a1e8a01830f5c3f17e64f3817d21174d3c867c27a8373"),
    "K32L2B21VLH0A": ("935392837557", "LQFP64", "64", "128 kB",
        "8dc2040c5377292c1aab2af7f1c027739e7dee5cf508bd8c241ee309c13f9bd0",
        "dccbf549c78cad5fd47d057a53ba9e2923f4acd3ea7ecd99c155cccbab822ac5"),
    "K32L2B21VMP0A": ("935392838557", "LFBGA64", "64", "128 kB",
        "5fca0de8918a0ed2ef4eee685b4122a0419bf4d2bdd7d634191e7f5efd25185e",
        "f1a99cc6745a7afafb4f97b1931eaa19b272410bed350f499eea43e2436a36d8"),
    "K32L2B31VFM0A": ("935392745557", "HUQFN32", "32", "256 kB",
        "64614fa14d2565744403fe5f6db4b85e6fae1bf7259f1718b74147832c9bb2fb",
        "3a387db4b774ffa8be8e43f15dc18e3e1dc765d9236ee61608cc6e07b33132e0"),
    "K32L2B31VFT0A": ("935392746557", "HUQFN48", "48", "256 kB",
        "60d28fb42b07d99f09f94548a470ec98fe161354aa99e9cf8377e8776ffc0af1",
        "67fdc4114a1f9753190595d1c48d8d622af206ca3dbb7b56c2ebe165a023e866"),
    "K32L2B31VLH0A": ("935392747557", "LQFP64", "64", "256 kB",
        "b8d0d46474fe682e8032374f522cfa38b75472b7fb83c263fc03b963fefb89ac",
        "6ca297df22fb213b0fb94b561aa28355d132ad3985e45f21a6961f2d5eafce2e"),
    "K32L2B31VMP0A": ("935392748557", "LFBGA64", "64", "256 kB",
        "3516c8ccee87b6545191207867bf9da26dd9ba6faccd9f651e96d5a8b5cc5698",
        "428584b3decb6aa9725244c4b8f91a449cfb084486505086d68f0a6df5c96f4b"),
}
_ALGORITHMS = {
    "K32L2A31": "nxp_k32l2a31_1x32x64k_pflash.arp",
    "K32L2A41": "nxp_k32l2a41_1x32x128k_pflash.arp",
    "K32L2B11": "nxp_k32l2b11_1x32x16k_pflash.arp",
    "K32L2B21": "nxp_k32l2b21_1x32x32k_pflash.arp",
    "K32L2B31": "nxp_k32l2b31_1x32x64k_pflash.arp",
}


def qualification_rows(catalog: DeviceCatalog):
    return tuple(r for r in catalog.records
                 if (r.vendor, r.family) == ("NXP", "K32L2") and r.identifier in _ORDERS)


def admitted_nxp_k32l2_programming_routes(catalog: DeviceCatalog) -> AdmittedRouteCandidateRegistry:
    rows = qualification_rows(catalog)
    if not rows:
        return AdmittedRouteCandidateRegistry(catalog, ())
    if len(rows) != len(_ORDERS) or {r.identifier for r in rows} != _ORDERS.keys():
        raise DeviceCatalogIntegrityError("K32L2 admission: reviewed exact cohort changed")

    reviewed = []
    for row in rows:
        n = row.identifier
        material, package, pins, flash, exact_hash, pe_hash = _ORDERS[n]
        source = row.source_reference or ""
        if (
            row.base_device != n or row.mapping_status != "no_mapping" or row.target_config
            or (row.package, row.pin_count, row.flash_size) != (package, pins, flash)
            or row.source_type != "official_nxp_independent_exact_part_html_replay"
            or row.source_authority != f"https://www.nxp.com/part/{n}"
            or f"manufacturer HTML SHA256 {exact_hash};" not in source
            or f"page /part/{n};" not in source
        ):
            raise DeviceCatalogIntegrityError(f"K32L2 admission: identity or route drift: {n}")
        reviewed.append(RouteEvidence(
            manufacturer="NXP", exact_icpn=n, base_device=n,
            identity_source=row.source_authority, identity_sha256=exact_hash,
            base_device_source=source,
            provider_id="pemicro-cyclone-k32l2-swd-research",
            provider_version="Published exact-device algorithm listing (2026-12-12)",
            provider_source_commit="", route_kind="OFFICIAL_PATH",
            route_source_path=f"{_PEMICRO}/{n[:6]}xx/{n[:8]}/{n}/index.cfm",
            route_source_blob="", route_source_sha256=pe_hash,
            applicability="EXACT_ICPN",
            applicability_source=(
                f"NXP exact 12NC {material}, {package}/{pins}, {flash}: "
                f"{_NXP_PACKAGE} SHA256 {_NXP_PACKAGE_SHA256}. "
                f"PEmicro Cyclone / SWD: {_ALGORITHMS[n[:8]]} for ordinary on-chip P-Flash. "
                "No OpenOCD mapping, executable PLASMA provider, or physical qualification."
            ),
        ))
    return AdmittedRouteCandidateRegistry(catalog, tuple(reviewed))


def qualification_source_bindings(catalog: DeviceCatalog):
    yield (("data/device-catalog/research/NXP_K32L2_16_PEMICRO_L1.md",
            EVIDENCE_RELATIVE_PATH.as_posix(), "catalog/qualification/nxp_k32l2_route_evidence.py",
            "catalog/qualification/programming_qualification.py"),
           lambda: frozenset((r.vendor, r.identifier) for r in qualification_rows(catalog)),
           partial(admitted_nxp_k32l2_programming_routes, catalog), True)
