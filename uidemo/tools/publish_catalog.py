"""Build-side only: verify existing Product artifact then export all public rows."""
import argparse, json, pathlib
from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository
from export_catalog import export
p=argparse.ArgumentParser()
p.add_argument("artifact",type=pathlib.Path)
p.add_argument("revision",type=pathlib.Path)
p.add_argument("out",type=pathlib.Path)
p.add_argument("--commit",required=True)
a=p.parse_args()
revision=json.loads(a.revision.read_text())["revision_sha256"]
snapshot=CatalogSqliteShadowRepository(a.artifact).read_product_snapshot(expected_revision=revision)
expected={(r.vendor,r.identifier):snapshot.qualifications[(r.vendor.casefold(),r.identifier.casefold())]["catalog_level"] for r in snapshot.catalog.records if snapshot.qualifications[(r.vendor.casefold(),r.identifier.casefold())]["catalog_level"]>=1}
manifest=export(a.artifact,a.out,a.commit)
actual={(r["vendor"],r["icpn"]):r["qualification_level"] for s in manifest["shards"] for r in json.loads((a.out/s["file"]).read_text())}
if actual!=expected or manifest["catalog_revision"]!=revision or len(actual)!=manifest["public_count"]:
    raise SystemExit("public exact ICPN parity failure")
print(json.dumps(manifest))
