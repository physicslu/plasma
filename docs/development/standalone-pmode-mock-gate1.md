# Standalone PMode Mock and public demo — Gate 1 inventory

Baseline: `823118dcf58eb68a095322bf1decbd293742f714` (main, 2026-12-03). Owner Gate 1: standalone Mock PMode page and Mock-only public demo; no deployment or hardware. PR #1597 is an open documentation TODO and does not implement this scope. #1552, #1557, #1580, #1599 and #1616 are merged. The existing Mock CD and Browser Mock tests are acceptance fixtures, not the demo product.

| Component | Decision | Reason |
| --- | --- | --- |
| `plasma_server.mock_ppu` launcher, Runtime, Bootstrap, Gateway, Virtual Flash, Mock Settings | REUSE | Built-in product Mock PPU with separate device identity, real admission and Site workers. |
| `plasma_manager` FastAPI, registry, Batch coordinator, reservation, job binding, receipt, statistics, SSE | KEEP / REUSE | Sole authoritative programming engine and observation path. |
| `app/fleet/factory-console-v2.tsx`, shared programming UI, EventSource and REST reconciliation | MODIFY / REUSE | Add a Mock-class filtered entry without a second frontend programming lifecycle. |
| `/fleet/mock` | NEW | Distinct route to the shared PMode component. |
| `scripts/render-start.sh`, `render.yaml`, Render acceptance | MODIFY | Replace old demo PPU assembly with the built-in product launcher and constrain public routing. |
| `software/python/config/render-demo.yaml` | DELETE | Old independently configured Mock runtime duplicates product Mock PPU provisioning. |
| Mock CD and Browser Mock fixtures | KEEP | Test infrastructure, not a user-facing runtime. |
| Physical PPU admission and safety | KEEP | No modification or new hardware authority. |

Before: public Console/BFF → Manager with a fixed registry entry → directly started Mock Runtime and Gateway; no Bootstrap product enrollment. PMode used `/fleet` for both classes.

After: public Console/BFF → same Manager FastAPI and Batch API → enrolled Built-in Mock PPU (Runtime + Bootstrap + Gateway) → Mock Site Workers and Virtual Flash. `/fleet/mock` filters the enrolled Mock class, and results carry an explicit `MOCK RESULT` label. SSE remains an invalidation signal; REST/Manager Journal remains authoritative. The public startup uses a fresh private `/tmp` run directory and refuses any Fleet other than exactly one enrollment-proven Mock PPU before opening the listener. Public BFF denies registry, Physical alias, Site/network and catalog mutations and bounds Batch Repeat/Retry/Site count. An orderly restart deletes its run directory and resets Virtual Flash.

The Mock Settings panel is reused on `/fleet/mock`. The public launcher shares a private profile file between Gateway Settings and Manager; the Manager freezes revision and seed at Batch admission and sends the snapshot only in enrollment-proven Mock Jobs. The PPU Runtime's existing `MockInterface` applies it. The local product startup test observes a two-Site PASS, then sets program error rate to 100% and observes a distinct FAIL Batch with the new revision.

The public service admits one visitor cookie at a time across `/fleet/mock` and all `/api` paths; a second visitor receives HTTP 423 before reading Batch history or changing Settings. The Manager already allows only one active Batch on this Mock PPU, and the public BFF caps repeat, retries and Site count. After 15 idle minutes the server checks every accepted Batch directly with the Manager. It closes admission before the asynchronous Manager check and rejects late writes at the BFF forwarding boundary; a mutation lease holds reset until the upstream response has been consumed. It resets the entire isolated stack only when all are terminal with known outcomes (PASS, FAIL, PARTIAL or BLOCKED). `OUTCOME_UNKNOWN`, an unreadable Manager, or an active Batch keeps the session locked and preserves its journal for reconciliation. The supervisor starts a new private run root, which resets Registry, credentials, assets, statistics, Settings and Virtual Flash together. The local acceptance uses a five-second idle period to prove a second visitor is denied, old Batch history disappears only after safe reset and Settings return to their initial state. Concurrent independent visitors are intentionally queued rather than simultaneously served on Render Free.
