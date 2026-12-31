# PPU Deployment — Start Here

This page owns the current API-first provisioning and update route for a PYNQ-Z2 PPU. [AGENTS.md](../../AGENTS.md) governs owner approval; executable admission and recovery guards remain authoritative.

**Admission ≠ deployment completion ≠ Job READY.** B2 admission does not install. Standard B3 Install/Activate selects the verified Set; exceptional `stage_only` does not. Active identity is not proof of FPGA configuration or Site/Job readiness.

## DPS-01 — PPU Operation State (implemented)

**One PPU, one authoritative `operation_state`.** The PPU Bootstrap is the only PPU-wide Operation State authority. Runtime keeps Site, Job and Batch Reservation execution safety; Manager keeps Production Batch/Job management and only reads the state. No new service, deployment engine, recovery engine, credential store or duplicate journal: the gate is one small published file under the Bootstrap's existing state, written under a short flock shared with the device-local Coordinator.

| State | Admission / transition |
| --- | --- |
| BOOTING | No programming. POST (below) PASS → IDLE; FAIL → RECOVERY; services still starting are retried until the BOOTING timeout (180 s), then RECOVERY. Not an OS reboot. |
| IDLE | Atomically admits either a Runtime Batch Reservation (→ PROGRAMMING) or a Deployment (→ DEPLOYMENT), never both. |
| PROGRAMMING | Published as IDLE plus a held Runtime Reservation or execution lease (one coherent Runtime snapshot), so the gaps between a Batch's Jobs stay PROGRAMMING and all Sites of the Batch run in parallel. Deployment is refused. A Runtime that becomes unobservable or a sealed Site → RECOVERY; the Site Worker's own `OPERATION_IN_PROGRESS` marker is not a seal while the Runtime reports a Job executing on that same Site, and is one as soon as none does, whatever other Sites execute (POST applies the same rule); an ordinary DUT failure with proven SAFE_OFF is not a PPU fault. |
| DEPLOYMENT | Held from upload create through commit, install, restart and verification by one owner (API upload/transaction, FPGA resolve or local Coordinator). New Reservations are refused. Success → BOOTING; failure, worker exit or a dead owner process → RECOVERY. An upload or B2 hold with no running transaction expires (120 s idle / 1800 s) to BOOTING. |
| RECOVERY | No programming. POST is retried every 30 s (PASS → BOOTING → IDLE). Authorized Force Deployment → DEPLOYMENT through the same engine. |

**Free space (#2050).** The PPU refuses what its disk cannot hold, before it changes anything. The values are in one place, `ps/bootstrap/ppu-bootstrap.py`; `force` and a Mock PPU follow the same rule.

| When | Free space needed |
|---|---|
| Before an upload | 8 × upload size + 1 GiB |
| Before a kept upload is used again | 7 × upload size + 1 GiB (the archive is already there) |
| Before a Bundle is installed | size of its files + 1 GiB; only 1 GiB when it is already stored |
| Before a Runtime Kit is unpacked | its unpacked size + 1 GiB |
| Before a Runtime Kit is installed | 2 × unpacked size of its three artifacts + 1 GiB |

- The 8 is made of: compressed archive 1, temporary files 4, installed files 3. It is an estimate from one Runtime Kit (7.3 times its size), not a guarantee for later packages. That is why the installation measures again with real sizes.
- 1 GiB is the reserve. New Jobs stop at the same level.
- Uploads, temporary files and the product may be on different file systems. Then each one is asked only for its own part. The reserve counts once for each file system with uploads or the product; a separate temporary one needs no reserve.
- The answer has `code`, `free_bytes` and `required_bytes`. Codes: `UPLOAD_STORAGE_INSUFFICIENT`, `UPLOAD_STORAGE_UNKNOWN` (free space cannot be read), `UPLOAD_STORAGE_WRITE_FAILED` (the disk failed during the upload; send it again), `INSTALL_STORAGE_INSUFFICIENT`, `INSTALL_STORAGE_UNKNOWN`. None of them needs a recovery.

**Atomic admission.** Bootstrap publishes DEPLOYMENT under the gate lock, then observes the Runtime's coherent `status` snapshot (Reservation, execution lease, quiesce under one `_execution_lock`) over the existing control socket and reverts if the Runtime is busy. The Runtime admits a Reservation only while the gate reads IDLE, under that same `_execution_lock`; an absent or unreadable gate is not IDLE. Exactly one side wins a simultaneous request. Different PPUs are independent. Bootstrap's `mutation_lock` (upload/chunk/commit/retention), the restart fence, `deployment.lock` and the journals are unchanged and are not the Operation State.

**POST (host observation).** Aggregates the existing checks: deployment journal and Coordinator safety, Runtime Release identity/integrity, control-plane and Site Worker/adapter compatibility, Runtime admission snapshot, Gateway readiness with G13 bound to this Bootstrap (`ppu_runtime_local_readiness.py`), controller authentication, Site seals and unknown safety observations. FPGA and programming-engine evidence are reported, not required. A systemd-active or Runtime-running service is not POST PASS; POST never claims electrical SAFE_OFF or FPGA qualification.

**Restart reconciliation.** Bootstrap start writes BOOTING unless a live device-local owner holds DEPLOYMENT; durable API records and the Coordinator journal are recovered as before. Timeout, process exit or reboot never imply SAFE_OFF: seals, OUTCOME_UNKNOWN and unresolved records are never cleared by a state change.

### Deployment and recovery routes

- **Normal:** `plasmactl ppu update|bundle` → Bootstrap API → existing Coordinator, signed in-process with the controller's enrolled credential (HMAC, generation, response MAC); no Manager service. The Console uses Browser → BFF → Manager as a stateless signed transport (the credential never reaches the browser); the Manager holds no ownership, lock or completion check. Both are clients of the one Bootstrap deployment path. Completion = the transaction's terminal record **and** a settled `operation_state` after POST.
- **Force:** `plasmactl ppu update --force` or the Console in RECOVERY sends `force: true`; Bootstrap admits it only from RECOVERY, as controller action `runtime.force_deploy` (also permitted in the controller's `RECOVERY_ONLY` authentication mode, which stays separate from `operation_state`). It works with the Runtime or Gateway absent or broken: with no Runtime listening, the Coordinator takes no Runtime asset lease or restart quiesce only under its own live Force DEPLOYMENT gate and only when the existing hardware observations show the hardware quiet (no Site seal, no per-Site admission record, no OpenOCD process, FPGA reload fence free); any of them present or unobservable refuses the upgrade (`runtime_quiesce_denied`) before activation. A missing Runtime socket is never SAFE_OFF by itself, and a listening Runtime (BUSY, UNKNOWN or IDLE) always decides through its own lease. It may supersede an unresolved Runtime-kind API record or Coordinator journal only by archiving it verbatim to `deployment-superseded/`; an unresolved Bundle/FPGA (possible PL write) record stays fenced. Artifact integrity, authentication and hardware safety checks are unchanged.
- **SSH rescue:** authorized engineer → Linux SSH → existing local installer/Coordinator. It claims the same gate (from IDLE, RECOVERY, BOOTING or a DEPLOYMENT whose owner process is dead), needs no PLASMA service, and ends in BOOTING (success) or RECOVERY. From a non-IDLE gate it is a local Force (same Runtime-down rule as Force); a failed local attempt leaves RECOVERY, from which the next local attempt is a Force. It is explicit maintenance, never an automatic API fallback. **First DPS-01 deployment onto a pre-DPS-01 Runtime:** that Runtime cannot answer the Operation State `status` snapshot, so the claim is refused (`RUNTIME_ADMISSION_UNKNOWN`) while it runs. Confirm no Job, Reservation, seal or FPGA reload, stop it with `systemctl stop plasma-server.service` (Gateway and activation helper stop with it), then run the new Kit's `scripts/plasmactl deploy z2-ps` locally over SSH with the Kit's release, Python and OpenOCD artifacts and sidecars. No compatibility path exists; an unresolved Runtime API record of the old Bootstrap is then archived by the first `plasmactl ppu update --force`. Broken Linux/storage uses the existing OS/SD rescue.

**No permanent software lockout:** with Linux, storage, Bootstrap, authentication and hardware safety intact, every non-IDLE state is bounded (BOOTING timeout, DEPLOYMENT owner liveness and expiry, RECOVERY POST retry) and Force Deployment or SSH rescue remains available independently of Manager, Gateway and Runtime. Host-only qualification is not physical Z2/SD/FPGA/electrical acceptance.

## Deployment route

The PPU Bootstrap API accepts the current Runtime Kit and Bundle v3 payloads. `plasmactl ppu update` and `plasmactl ppu bundle` call it directly; the Console reaches the same API through its BFF/Manager signed transport. Everything else listed below is a prerequisite, an internal step, a payload format or a design record.

| Route | Purpose | Entry | Transaction | Authoritative document |
| --- | --- | --- | --- | --- |
| **A. Product deployment** | Install / upgrade / roll back the PPU Runtime + OpenOCD and deliver Bundle v3 Asset Sets. | `plasmactl ppu update` / `bundle` → Bootstrap on `:18081` (Console via BFF/Manager signed transport), admitted by `operation_state`: upload (`POST /v1/uploads`, `…/chunks`, `…/commit`), then `POST /v1/deployments` | One Bootstrap Deployment Coordinator: one `deployment.lock`, one `deployment.json` journal | [Bootstrap factory and HIL](ppu-bootstrap-factory-and-hil.md#console-first-install--upgrade-path) |

### What sits inside Route A

| Item | Role within Route A | Authoritative document |
| --- | --- | --- |
| **Factory Bootstrap** (`plasma-bootstrap.service`) | **Step 0 prerequisite**, not a route: one-time local/SSH installation of the factory/recovery service that later receives every Route A deployment. Independent of the Product Runtime. | [Bootstrap factory and HIL](ppu-bootstrap-factory-and-hil.md#factory-bootstrap-installation) |
| **`plasmactl install z2-ps`** | **Internal executor**: Bootstrap verifies the release kit and invokes the kit-local `plasmactl z2-ps`. Running it by hand is the manual clean-install / recovery form of the *same* transaction — it routes through the same `ppu-bootstrap-deployment.py` Coordinator and journal. | [Z2 PS release kit](z2-ps-installer.md), [Shared CLI / Console transaction model](ppu-bootstrap-factory-and-hil.md#shared-cli--console-transaction-model), [plasmactl profiles](plasmactl-deployment-profiles.md) |
| **Bundle v3 assets (B1–B3)** | **Payload format**, not a route: Asset Sets (Python, native C, FPGA BIN/HWH + Manifest, Programming Profiles, firmware) go through the same Bootstrap API and Coordinator as the Runtime kit: **B1** upload via `POST /v1/uploads` + `/v1/uploads/<id>/chunks` + `/v1/uploads/<id>/commit`; **B2** Admission via `POST /v1/deployments`; **B3** `POST /v1/deployments` with `kind:bundle`, explicit `mode:activate|stage_only`, and boolean `fpga_load`. Standard success selects one Active Set under Runtime quiescence; an FPGA Image is loaded either by Job FPGA resolution or by explicit `fpga_load:true`, which needs separate authorization and Root Identity PASS before publication. **Current evidence: Host-only only; Z2/FPGA HIL NOT_RUN for this contract.** | [Bundle v3 contract](../architecture/ppu-canonical-bundle-packages.md), [Generic Asset Set B3](ppu-bundle-v3-generic-assets-gate1.md), [Single Active Asset Set](ppu-single-active-asset-set-gate1.md), [FPGA Image Asset Handoff](ppu-fpga-asset-handoff-gate1.md) |
| **Single deployment entry** | **Design record** of Route A: the decision for one installation endpoint and one Coordinator lock/journal. Reference only; it is realized by Route A. | [Single deployment entry](../architecture/ppu-unified-deployment-gate1.md) |

Before B1, Manager requires an authenticated PPU status with exact `capabilities.contracts` versions `bootstrap_api: 1` and `job_fpga_resolution: 1`; a mismatched interface is refused before upload. Controller and PPU release SHAs remain independent.

The Runtime release kit (`plasma-z2-ps-kit-*.tar.gz`) and Bundle v3 are currently two payload formats accepted by the same Route A Bootstrap API: both are uploaded via `/v1/uploads` and then submitted to `POST /v1/deployments`, which dispatches by request body (`ps/bootstrap/ppu-bootstrap-service.py` `start_deployment`). Unifying them into one format is a separate decision and is not part of this page.

## Provisioning order for a PPU

1. **Factory Bootstrap (Route A step 0).** Install or refresh the factory Bootstrap once from an accepted `main` build (`ppu-bootstrap-factory-bundle` CI artifact). See *Factory Bootstrap installation* and *Single-Z2 R&D refresh* in [Bootstrap factory and HIL](ppu-bootstrap-factory-and-hil.md).
2. **Device enrollment.** Verify the board/FPGA identity yourself, then provision the root-owned `/etc/plasma/ppu-package-target.json` (mode `0600`: `platform`, `board`, `fpga_part`) and the device pairing credential. See [Target platform identity](../architecture/ppu-target-platform-identity.md).
3. **Manager registry.** Add the PPU connection (Gateway endpoint `:18080`) to the Manager registry; Manager derives the Bootstrap endpoint on `:18081`. A registry entry is not programming registration.
4. **Runtime deployment (Route A).** Install/upgrade the PPU Runtime + OpenOCD from the Console (EMode → PPU Sites → Runtime Deployment). Rollback and reboot persistence are evidenced on the physical Z2 per the Bootstrap document. The normal Product, Engineering, CI/CD acceptance, Path 2/3, same-version Update and performance route is Client → Bootstrap API → the existing Deployment Coordinator (DPS-01); `plasmactl ppu update` is its CLI entry and needs no Manager service. Device-local CLI uses the same Coordinator only for factory provisioning, authorized maintenance, manual clean installation, recovery and explicit Local CLI qualification. A failed API deployment is investigated and reported as FAIL/BLOCKED, never automatically retried through SSH or Local CLI. Local CLI timing is not end-to-end API timing. Completion is the transaction's terminal record plus a settled PPU `operation_state` after POST, while historical API records and unresolved transactions remain intact.
5. **Assets (Route A, Bundle v3).** Deliver Asset Sets: Bundle stage B1 upload/commit (`/v1/uploads`) → B2 admission (`POST /v1/deployments`) → B3 install/verify and standard Active publication (`POST /v1/deployments`, `mode:activate`, `fpga_load` explicit); use `stage_only` only for deliberate staging. Identity and Runtime/Job quiescence remain mandatory. Independent physical activation and guarded B4 recovery have separate technical checks, not extra owner approval gates (see [glossary](../glossary.md#b1b2b3)).
6. **FPGA image.** Not a deployment step. An explicitly authorized B3 FPGA Bundle can load its Image through the existing protected Root Entry with the [six necessary checks](z2-minimal-six-check-admission.md). Programming-flow resolution by the PS FPGA Hardware Manager ([ADR-0004](../adr/0004-fpga-image-lifecycle-and-job-driven-loading.md)) reuses a compatible qualified Image or switches to one from the default FPGA Library before a Batch Reservation; host-only, physical switch NOT_RUN.
7. **Engineering modules.** Package an eligible resource as Bundle v3 and use the Manager Bootstrap route under its normal admission and authorization. The retired SSH engineering installer is not an alternate deployment route.

## Complete software activation ownership (#1817 P2)

The authenticated Bootstrap v1 upload contract remains compatible with deployments that already require a signed `runtime.deploy` operation but predate the `runtime_deploy_authorization: 1` advertisement. Absence of the advertisement is not an authorization grant; explicitly incompatible versions are refused. Every Runtime deployment still sends the same upload-bound owner authorization and the PPU verifies it before execution. The pre-P1 strict request parser rejects the authorization field before launching a deployment; uploading bytes does not prove deployment compatibility or acceptance. Never strip authorization, downgrade the request or automatically retry via SSH.

The existing Coordinator also owns automatic Python REPLACE (including different payloads of the same version) and the Bootstrap/Enrollment systemd units. Python verification/staging does not change active selection. Before a swap, the same transaction snapshots the prior interpreter binding, activation files and unit enablement, then stops/reaps actual interpreter consumers under the existing admission and Root/MMIO fences. Interrupted activation and rollback reuse that snapshot and journal; an unprovable restore stays in RECOVERY. No manual interpreter-tree move, additional updater or journal is part of normal Update.

Unit-only Bootstrap changes participate in the existing restart receipt/fence. Completion requires loaded-unit and running-code evidence as well as Runtime readiness/POST. Enrollment's definition is updated for its next boot without consuming a ticket during Update. First boot, device identity/enrollment, system/PYNQ Python and OS/SD recovery retain their owners. Physical FPGA initialization, stale-boot journal recovery and P1 device migration remain separate acceptance; software Update does not perform them.

## Ports

Real `z2-ps`: `:18080` Plasma Product Runtime Gateway, `:18081` independent Bootstrap/recovery service. The former SWPC host `127.0.0.1:18081` diagnostics ingress is retired. Full matrix: [Port profile matrix](port-profile-matrix.md).

## Not qualified

Bootstrap HTTP is qualified only on a controlled private commissioning link; transport confidentiality and publisher authenticity are not qualified (SHA-256 proves integrity only). FPGA/PL behaviour, Site electrical behaviour, target power and real IC programming are not qualified by any deployment route.
