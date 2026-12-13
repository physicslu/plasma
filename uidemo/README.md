# PDE-01 Public UI Demo
Browser-only simulation in a separate build. No product changes, hardware, runtime, database, or deployment. Uses the existing product OperatorPanel, ProgrammingJobPanel, BatchSummary, ICPickerField, useICSelection and CSS, copied at build time; all execution is local to each browser. Product navigation, complete profile/receipt/manual-repeat UI, exact screenshot parity and full interaction parity remain open for Draft review.
## Build (from repo root)
Use Node >=22.13 and Python 3.12. Install existing product Python package for Catalog publication only. Restore the approved Product artifact or use its existing Publisher.
```sh
python -m pip install -e './software/python[dev]'
mkdir -p /tmp/uidemo-catalog
python controller/packaging/tools/control-station-runtime.py publish-catalog --output /tmp/uidemo-catalog/product.sqlite3 > /tmp/uidemo-catalog/product-revision.json
python uidemo/tools/publish_catalog.py /tmp/uidemo-catalog/product.sqlite3 /tmp/uidemo-catalog/product-revision.json uidemo/public/catalog --commit "$(git rev-parse HEAD)"
cd uidemo
npm ci
npm test
npm run build
npx playwright install chromium
npm run e2e
```
Catalog is allowlisted public L1–L3 exact ICPN only, L1 query-only. No evidence or user profiles. All manufacturer shards are loaded on the first IC search and cached in browser memory; exact and partial search uses the existing product picker presentation. Generated static assets are not checked in. No qualification from simulated results. Build fails without Catalog.
Cloudflare Workers Static Assets configuration is provided, but no deployment workflow or DNS change is authorized. Deploy only the CI-validated uidemo/dist after explicit owner approval; no auto-deploy on PR. Cloudflare Git integration needs a build-side Catalog export or equivalent verified artifact handoff before npm run build.
