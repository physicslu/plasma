# Standalone PMode Mock — product boundary

The standalone Mock page uses the same local Control Station and Manager. Mock and physical selections remain separate and are derived from the enrolled PPU class.

| Component | Decision | Reason |
| --- | --- | --- |
| `plasma_server.mock_ppu` launcher, Runtime, Bootstrap, Gateway, Virtual Flash, Mock Settings | REUSE | Built-in product Mock PPU with separate device identity, real admission and Site workers. |
| `plasma_manager` FastAPI, registry, Batch coordinator, reservation, job binding, receipt, statistics, SSE | KEEP / REUSE | Sole authoritative programming engine and observation path. |
| `app/fleet/factory-console-v2.tsx`, shared programming UI, EventSource and REST reconciliation | MODIFY / REUSE | Add a Mock-class filtered entry without a second frontend programming lifecycle. |
| `/fleet/mock` | NEW | Distinct route to the shared PMode component. |
| Mock CD and Browser Mock fixtures | KEEP | Test infrastructure, not a user-facing runtime. |
| Physical PPU admission and safety | KEEP | No modification or new hardware authority. |

The shared PMode component exposes `/fleet/mock` and labels results `MOCK RESULT`.
The Manager remains the single authority for Batch, Job, reservation and receipts.
Mock Settings are snapshotted at admission and delivered only to enrolled Mock
targets. The configured 8×8 topology is optional for local Mock and does not
change the default engineering topology or authorize physical programming.
EventSource is an authenticated read-only update signal, while Manager/REST
reconciliation remains authoritative. Mock CD and Browser Mock remain offline
acceptance, not a second deployment or product implementation.
