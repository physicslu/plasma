# PPU Deployment — Start Here

Entry page for how a PYNQ-Z2 PPU is provisioned and updated today. It summarizes the D09–D13 API-first route in [AGENTS.md](../../AGENTS.md) and links its detailed contracts. Executable admission and recovery guards remain authoritative.

**Admission ≠ deployment completion ≠ Job READY.** B2 admission does not install. Standard B3 Install/Activate selects the verified Set; exceptional `stage_only` does not. Active identity is not proof of FPGA configuration or Site/Job readiness.

## DPS-01 — owner-approved replacement target (2026-12-13)

Gate 1 approved for ChatGPT Direct, one integration PR, Host-only qualification. No merge, deployment, SWPC/Z2 or DUT operation. This section defines the replacement target; the current route below describes the baseline until the complete producer/consumer replacement is verified.

**One PPU, one authoritative `operation_state`.** Bootstrap owns the PPU-wide admission state. Manager observes it and retains Production Batch/Job management, not deployment ownership. No new service, deployment engine, recovery engine, credential store or duplicate transaction journal. Keep existing Root Guard, Site Worker, SAFE_OFF, seals, controller authentication/generation, Reservation and execution guarantees. Reuse existing locks/journals and local control interfaces; a state value by itself is not mutual exclusion.

| State | Admission / transition |
| --- | --- |
| BOOTING | No programming; initialize services and aggregate existing readiness/safety checks. PASS → IDLE; failure/timeout → RECOVERY. |
| IDLE | Atomically admit either a Programming reservation or a Deployment (including upload), never both. |
| PROGRAMMING | Allow the owning Batch's Sites; refuse deployment until the reservation and Jobs are safely settled. Ordinary DUT failure with proven SAFE_OFF is not a PPU fault. Safe completion → IDLE; unresolved unsafe outcome → RECOVERY. |
| DEPLOYMENT | Refuse new programming for the entire transaction, including upload, installation, restart and verification. Success → BOOTING (recheck, not necessarily OS reboot); failure → RECOVERY. |
| RECOVERY | No programming. Permit diagnosis, existing safe reconciliation and explicitly authorized software repair. Automatic recovery success → BOOTING; Force Deployment → DEPLOYMENT using the same engine. Failed checks stay RECOVERY. |

### PPU initialization and POST

Current generated units order enrollment boot before Bootstrap; Site Worker and Package Control before Server; Server before Runtime Activation and Web. Bootstrap and Runtime branches are not fully ordered against one another. Service active is not Job READY. Reuse the existing Bootstrap release/transaction inspection, Runtime config and incomplete Job/Reservation reconciliation, Worker engine/provider/seal observations, Gateway readiness and G13 identity challenge, and existing Root/hardware checks. Aggregate required checks into one POST result; distinguish absent, failed and unknown evidence. Do not introduce new physical tests or claim FPGA/electrical qualification from Host-only evidence. No programming admission before POST success; allow Bootstrap diagnosis even if Runtime/Gateway cannot start.

### Deployment and recovery

- Normal: authorized Console/BFF or `plasmactl ppu update|bundle` → Bootstrap → existing Coordinator, without a live Manager. Keep one canonical network path and the existing authenticated device/generation/response proofs.
- Force: RECOVERY → DEPLOYMENT after authenticated, safe local admission. Runtime/Gateway health cannot be a precondition for repairing Runtime. Reconcile unresolved transactions using existing evidence; no blind replay or clearing seals. A timeout or process exit is not proof of SAFE_OFF.
- Independent SSH rescue: authorized engineer → Linux SSH → existing local Bootstrap installer/Coordinator; no PLASMA Service dependency. Explicit maintenance only, not an automatic API fallback. Preserve electrical and OS ownership guards. If Linux/storage is broken, use the existing OS/SD rescue outside DPS-01.
- Preserve authentication mode (NORMAL/RECOVERY_ONLY) as a separate existing authorization boundary; permit only the necessary repair actions in recovery, never production or uncontrolled FPGA writes.
- State changes must be atomic across processes, including local CLI and programming admission; reconstruct from durable transaction/Reservation evidence after restart, not a stale flag. Bound BOOTING/DEPLOYMENT progress without assuming expired ownership proves safety. Bind upload ownership and concurrent requests to existing admission/integrity mechanisms. No permanent software lockout: a safe PPU with functioning Linux, storage, Bootstrap and valid authority retains a repair route even if Manager, Gateway or Runtime is down.
- Replace superseded Manager Update Ownership and duplicate completion decisions only after the PPU-local admission invariant is proven; do not retain a compatibility deployment path.

### Implementation and exit

M1 state/transition contract; M2 reuse POST checks and startup wiring; M3 local atomic State admission and recovery; M4 CLI/BFF direct deployment and Manager cleanup; M5 focused tests, required exact-HEAD CI and Gate 2 preflight. Test boot PASS/FAIL, both directions of programming/deployment exclusion (including simultaneous admission and upload), restart/timeout and transaction reconciliation, Normal/Force deployment, Manager absent, authorized independent SSH/local rescue, and regressions in authentication, SAFE_OFF/seals and UNKNOWN/no-resend. Host-only acceptance is not physical qualification. Report actual additions/deletions/net LOC. No new approval gate; Gate 2 remains explicit merge approval.

## Deployment route

The Manager Bootstrap route accepts the current Runtime Kit and Bundle v3 payloads. `plasmactl ppu update` and `plasmactl ppu bundle` use the same route as the Console. Everything else listed below is a prerequisite, an internal step, a payload format or a design record.

| Route | Purpose | Entry | Transaction | Authoritative document |
| --- | --- | --- | --- | --- |
| **A. Product deployment** | Install / upgrade / roll back the PPU Runtime + OpenOCD and deliver Bundle v3 Asset Sets. | Console or `plasmactl ppu update` / `bundle` → Plasma Manager API → Bootstrap on `:18081`: upload (`POST /v1/uploads`, `…/chunks`, `…/commit`), then `POST /v1/deployments` | One Bootstrap Deployment Coordinator: one `deployment.lock`, one `deployment.json` journal | [Bootstrap factory and HIL](ppu-bootstrap-factory-and-hil.md#console-first-install--upgrade-path) |

### What sits inside Route A

| Item | Role within Route A | Authoritative document |
| --- | --- | --- |
| **Factory Bootstrap** (`plasma-bootstrap.service`) | **Step 0 prerequisite**, not a route: one-time local/SSH installation of the factory/recovery service that later receives every Route A deployment. Independent of the Product Runtime. | [Bootstrap factory and HIL](ppu-bootstrap-factory-and-hil.md#factory-bootstrap-installation) |
| **`plasmactl install z2-ps`** | **Internal executor**: Bootstrap verifies the release kit and invokes the kit-local `plasmactl z2-ps`. Running it by hand is the manual clean-install / recovery form of the *same* transaction — it routes through the same `ppu-bootstrap-deployment.py` Coordinator and journal. | [Z2 PS release kit](z2-ps-installer.md), [Shared CLI / Console transaction model](ppu-bootstrap-factory-and-hil.md#shared-cli--console-transaction-model), [plasmactl profiles](plasmactl-deployment-profiles.md) |
| **Bundle v3 assets (B1–B3)** | **Payload format**, not a route: Asset Sets (Python, native C, FPGA BIN/HWH + Manifest, Programming Profiles, firmware) go through the same Bootstrap API and Coordinator as the Runtime kit: **B1** upload via `POST /v1/uploads` + `/v1/uploads/<id>/chunks` + `/v1/uploads/<id>/commit`; **B2** Admission via `POST /v1/deployments`; **B3** `POST /v1/deployments` with `kind:bundle`, explicit `mode:activate|stage_only`, and boolean `fpga_load`. Standard success selects one Active Set under Runtime quiescence; FPGA-containing Bundle needs explicit `fpga_load:true` and separate authorization, with Root Identity PASS before publication. **Current evidence: Host-only only; Z2/FPGA HIL NOT_RUN for this contract.** | [Bundle v3 contract](../architecture/ppu-canonical-bundle-packages.md), [Generic Asset Set B3](ppu-bundle-v3-generic-assets-gate1.md), [Single Active Asset Set](ppu-single-active-asset-set-gate1.md), [FPGA Image Asset Handoff](ppu-fpga-asset-handoff-gate1.md) |
| **Single deployment entry** | **Design record** of Route A: the decision for one installation endpoint and one Coordinator lock/journal. Reference only; it is realized by Route A. | [Single deployment entry](../architecture/ppu-unified-deployment-gate1.md) |

Before B1, Manager requires an authenticated PPU status with exact `capabilities.contracts` versions `bootstrap_api: 1` and `job_fpga_resolution: 1`; a mismatched interface is refused before upload. Controller and PPU release SHAs remain independent.

The Runtime release kit (`plasma-z2-ps-kit-*.tar.gz`) and Bundle v3 are currently two payload formats accepted by the same Route A Bootstrap API: both are uploaded via `/v1/uploads` and then submitted to `POST /v1/deployments`, which dispatches by request body (`ps/bootstrap/ppu-bootstrap-service.py` `start_deployment`). Unifying them into one format is a separate decision and is not part of this page.

## Provisioning order for a PPU

1. **Factory Bootstrap (Route A step 0).** Install or refresh the factory Bootstrap once from an accepted `main` build (`ppu-bootstrap-factory-bundle` CI artifact). See *Factory Bootstrap installation* and *Single-Z2 R&D refresh* in [Bootstrap factory and HIL](ppu-bootstrap-factory-and-hil.md).
2. **Device enrollment.** Verify the board/FPGA identity yourself, then provision the root-owned `/etc/plasma/ppu-package-target.json` (mode `0600`: `platform`, `board`, `fpga_part`) and the device pairing credential. See [Target platform identity](../architecture/ppu-target-platform-identity.md).
3. **Manager registry.** Add the PPU connection (Gateway endpoint `:18080`) to the Manager registry; Manager derives the Bootstrap endpoint on `:18081`. A registry entry is not programming registration.
4. **Runtime deployment (Route A).** Install/upgrade the PPU Runtime + OpenOCD from the Console (EMode → PPU Sites → Runtime Deployment). Rollback and reboot persistence are evidenced on the physical Z2 per the Bootstrap document. The normal Product, Engineering, CI/CD acceptance, Path 2/3, same-version Update and performance route is Client → Manager API → Bootstrap API → the existing Deployment Coordinator; the API-based `plasmactl ppu update` is its CLI entry. Device-local CLI uses the same Coordinator only for factory provisioning, authorized maintenance, manual clean installation, recovery and explicit Local CLI qualification. A failed API deployment is investigated and reported as FAIL/BLOCKED, never automatically retried through SSH or Local CLI. Local CLI timing is not end-to-end API timing. Completion is observed from the latest verified PPU deployment evidence while historical API records and unresolved transactions remain intact.
5. **Assets (Route A, Bundle v3).** Deliver Asset Sets: Bundle stage B1 upload/commit (`/v1/uploads`) → B2 admission (`POST /v1/deployments`) → B3 install/verify and standard Active publication (`POST /v1/deployments`, `mode:activate`, `fpga_load` explicit); use `stage_only` only for deliberate staging. Identity and Runtime/Job quiescence remain mandatory. Independent physical activation and guarded B4 recovery are separate gates (see [glossary](../glossary.md#b1b2b3)).
6. **FPGA image.** Not a deployment step. An explicitly authorized B3 FPGA Bundle can load its Image through the existing protected Root Entry with the [six necessary checks](z2-minimal-six-check-admission.md). Programming-flow resolution by the PS FPGA Hardware Manager ([ADR-0004](../adr/0004-fpga-image-lifecycle-and-job-driven-loading.md)) reuses a compatible qualified Image or switches to one from the default FPGA Library before a Batch Reservation; host-only, physical switch NOT_RUN.
7. **Engineering modules.** Package an eligible resource as Bundle v3 and use the Manager Bootstrap route under its normal admission and authorization. The retired SSH engineering installer is not an alternate deployment route.

## Ports

Real `z2-ps`: `:18080` Plasma Product Runtime Gateway, `:18081` independent Bootstrap/recovery service. The former SWPC host `127.0.0.1:18081` diagnostics ingress is retired. Full matrix: [Port profile matrix](port-profile-matrix.md).

## Not qualified

Bootstrap HTTP is qualified only on a controlled private commissioning link; transport confidentiality and publisher authenticity are not qualified (SHA-256 proves integrity only). FPGA/PL behaviour, Site electrical behaviour, target power and real IC programming are not qualified by any deployment route.
