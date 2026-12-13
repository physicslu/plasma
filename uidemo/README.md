# PDE-01 Public UI Demo
Browser-only simulation in a separate build. No product changes, hardware, runtime, database, or deployment. Uses the existing product OperatorPanel, ProgrammingJobPanel, BatchSummary, ICPickerField, useICSelection, ThemeSwitch, MockRuntimeSettingsPanel, OperatorLogPanel and CSS, copied at build time; all execution is local to each browser. Scope is the public PMode operator page; product navigation, real programming profiles/receipts and backend or hardware qualification are deliberately not simulated. Local manual repeat, retry, stop threshold, timing, settings, and log history are interactive. Pixel-exact comparison with a deployed production page is not claimed.
## Build (from a fresh repository checkout)
Use Node >=22.13 (CI: 22.16.0), Python 3.12, Git and Bash.
```sh
cd uidemo
npm run build
npm test
npx playwright install chromium
npm run e2e
```
The single build entry point installs locked frontend dependencies, creates a temporary Python environment, publishes the existing canonical Product Catalog from committed HEAD, exports the allowlisted static snapshot, verifies it and builds TypeScript/Vite. Temporary publisher files are removed on exit. Generated JSON is refreshed each build; no live customer database or fallback fixture is accepted. CI exercises the same command with no preinstalled project dependencies or generated Catalog.
Catalog is allowlisted public L1–L3 exact ICPN only, L1 query-only. No evidence or user profiles. All manufacturer shards are loaded on the first IC search and cached in browser memory; exact and partial search uses the existing product picker presentation. Generated static assets are not checked in. No qualification from simulated results. Build fails without Catalog.
Cloudflare Workers Static Assets: Root Directory `uidemo`, Build Command `npm run build`, Deploy Command `npx wrangler deploy`. The existing `SKIP_DEPENDENCY_INSTALL=1` setting is supported; no Cloudflare credential is used by the build. No deployment workflow or DNS change is added by PDE-02. The normal Git integration may deploy after an explicitly authorized merge; previews remain disabled by the operator.
