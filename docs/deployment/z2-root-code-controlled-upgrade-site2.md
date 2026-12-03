# Z2 Root Privileged Code — controlled PS-only maintenance

Status: **implementation and Host-only tests only**. No Z2 deployment, DUT, OpenOCD, FPGA reload or MMIO action is authorized by this document.

## Why this maintenance exists

Runtime Site Admission no longer requires a dmesg FPGA Manager history record (PR #1326); its protected Python source and the packaged OpenOCD Site Admission entry must match this release. Refreshing the Bootstrap/Runtime alone does not replace `/opt/plasma/privileged/fpga-root`: the original `ppu-privileged-source-install.py` deliberately fails when it already exists.

A software source update **does not** need to reload the already-qualified FPGA. Keep the existing paired Image/JOURNAL so long as Boot, live FPGA Manager, hardware ABI and Site ownership checks continue to pass.


## 2026-11-07 Site 2 verified minimal fix (no Root reinstall required)

Real SWPC Path 2 [Run #42348102004](https://github.com/physicslu/plasma/actions/runs/42348102004)
proved the two installed protected Python Root modules already match current
`main` and their installed manifest. A fresh native Python process imported the
same protected sources, without obsolete bytecode references or `.pyc` files.
The **separately installed selected OpenOCD Engine Site Admission entry** was
SHA-matched to its old Engine Selection record **but still referenced**
`DEVMEM_INDEPENDENT_IMAGES` removed by PR #1332. This is an **Engine/Root
interface mismatch**, not an OPF Bundle defect or evidence of an unupdated
protected Root tree.

The smallest correction is to repackage the **current** reviewed
`scripts/z2/plasma_swd_site_admission.py` with the existing qualified
OpenOCD binary, install the complete new SHA-verified Engine artifact **side
by side**, then select the new immutable Engine identity under the existing
Job/Owner guards. `scripts/ppu_site_engine.py` now includes the Admission
script SHA in the installed `runtime_id` to prevent immutable directory
collisions. Preserve the previous Engine as rollback candidate. Do **not**
perform the Root-code upgrade steps below when the installed protected Root
already matches. Do not patch a root-owned Engine file in place.

Selection/Worker restart is a separate device maintenance action: **not
authorized by this read-only diagnosis**. No FPGA reload, OPF Bundle reinstall
or DUT Flash belongs to this source repair. Post-maintenance acceptance:
selected Engine admission SHA and current Root API match, Site 2 one-shot
admit/revoke + no residual owner PASS, then separately authorized single
physical Flash/readback. Host-only/CI artifact alone is not Z2 acceptance.

## Sequence: one explicit operator maintenance transaction

1. **Release preparation (outside Z2):** qualify the target Runtime factory, pinned Root code closure and new OpenOCD ARMv7 candidate/admission SHA. The target `ppu_privileged_source.py` verifier must include the exact five protected source files. Preserve the existing selected engine for rollback. Confirm latest merged commit and corresponding installer/engine checksums. Host-only CI is not a physical qualification.
2. **Read-only baseline (before touching a service):** identify current Boot ID, root-owned IMAGE Journal SHA256, FPGA Manager `operating`, current verified Root Code Manifest SHA256, Engine record and Site 2 REST status. Confirm Site 2 has no Seal, current Job, admission record or OpenOCD owner. An existing Seal requires its normal recovery process and must not be deleted.
3. **Controlled maintenance window:** prevent new Job admission; deliberately stop `plasma-server`, `plasma-site-worker`, `plasma-bootstrap`, `plasma-package-control` via their approved service controls. Confirm each service is `loaded/inactive/dead`. This is deliberate user-visible PPU downtime, not a normal online Runtime update. Do not stop/restart unreviewed services, run `pkill`, delete a seal or perform FPGA reset.
4. **Factory refresh:** install/verify the newly reviewed factory Bootstrap scripts and full Root closure at the fixed `/opt/plasma/bootstrap` path. It is a source staging operation; do not reactivate Jobs yet. Make sure the installed upgrade command belongs to this release.
5. **Controlled Root activation:** under the existing operator root channel, run the fixed command:

   ```bash
   sudo /opt/plasma/python/3.12.13/bin/python3 \
     /opt/plasma/bootstrap/ppu-privileged-source-install.py \
     upgrade <EXACT_CURRENT_ROOT_CODE_MANIFEST_SHA256>
   ```

   **Root-only maintenance (no step 7 Engine/Runtime change):** the same tool's `maintain` form performs steps 3, 5 and 8 as one operator transaction, `sudo … ppu-privileged-source-install.py maintain upgrade|rollback <SHA256>`. It records the pre-maintenance `ActiveState` of Bootstrap, Package Control, Site Worker, Runtime, the activation helper and `plasma-web.service` (stderr, then the receipt), stops them in reverse dependency order, calls the unchanged service-mutation-free `upgrade`/`rollback` (which still verifies quiescence itself), then starts **only** the previously active, non-masked units in dependency order and verifies Gateway `/api/health/ready` (`gateway: alive`, `execution: ready`). Exit 0 only for `MAINTENANCE_SERVICES_RESTORED`; a Root refusal, unit start failure (first failing unit, `Result`, stderr; dependents listed as `not_attempted`) or Gateway not ready is `MAINTENANCE_FAILED`, exit 2. Services are returned even after a Root refusal. When step 7 is needed, use the separate steps instead. Host-side mock-systemd regression only; Z2 execution NOT_RUN.

   Replace the placeholder with the **verified existing** `.plasma-privileged-code.json` SHA256, never a Git commit or FPGA BIN digest. The tool refuses non-root, invalid/mismatched digest, loaded/active services, unverified current IMAGE/Boot, non-operating FPGA Manager, OpenOCD/admission owners, missing locks, untrusted old/new code No custom path is accepted by the CLI. A successful receipt is `UPGRADED_NOT_EXECUTED`. The tree that was running before this upgrade stays under `/opt/plasma/privileged/fpga-root.previous`; repeated upgrades rotate it (V1→V2 keeps V1, V2→V3 keeps V2, …). An existing valid `.previous` is **not** a pending recovery: it is moved to `.retired` and deleted only after the new tree is post-verified and a durable `COMMITTED` record is written to `fpga-root.transaction.json` (tmp + fsync + rename + directory fsync). If the upgrade is interrupted (power loss, kill), the next `upgrade` or `rollback` run under the same maintenance locks recovers from that record first: `PREPARED` rolls back to the old active tree and old backup, `COMMITTED` rolls forward. A post-verify failure restores the active tree and the previous backup, and quarantines the candidate as `.next` (discarded by the next upgrade).
6. **Verify without target I/O:** run the installed `ppu_privileged_source.py` verifier; prove the new Code Manifest SHA256 equals the upgrade receipt. Confirm the Root Journal SHA256 and Boot ID are unchanged and FPGA Manager still `operating`. No FPGA Image reload or DUT Flash is part of this step.
7. **Install/select the compatible Engine and Runtime:** use the standard SHA-verified side-by-side OpenOCD Engine install/selection mechanism for the candidate whose `plasma_swd_site_admission.py` matches merged code, and install/activate the matching C-3 Runtime Adapter. Perform engine selection while the Runtime's Job admission gate remains closed; avoid implicit service restart until all components are consistent. The existing engine must be retained for rollback. **The Root upgrade command by itself does not do this.**
8. **Service return and read-only readiness:** record the approved pre-maintenance active service set before stopping the Runtime (including `plasma-web.service`, which is stopped by `Requires=plasma-server.service`, and its Runtime activation helper). Start the four reviewed services in dependency order under normal maintenance controls, then explicitly restore the previously active `plasma-web.service` (its helper follows its existing unit dependency). Verify their actual MainPID and Gateway `/api/health/ready`; do not declare completion on only the four-service return, and do not start intentionally disabled services. Run the source-pinned `plasma_site2_path2_preflight.py` from a clean checkout matching deployed source. A clean observation proves readiness only in observed fields, not a DUT PASS. Then the non-DUT `plasma_site2_admission_diagnose.py` may be authorized separately for one bounded `admit 2` + automatic `revoke 2` and verifies no residual admission record. This is NOT a Flash test.

## Rollback (not normal job execution)

For a failed PS-only software activation, stop all four services and prove no owners. Use the verified *previous* Root manifest SHA256 from the upgrade receipt:

```bash
sudo /opt/plasma/python/3.12.13/bin/python3 \
  /opt/plasma/bootstrap/ppu-privileged-source-install.py \
  rollback <EXACT_PREVIOUS_ROOT_CODE_MANIFEST_SHA256>
```

The tool atomically returns `fpga-root.previous` to the active path (or recovers when the active directory was missing after interruption), and retains the rejected tree as `fpga-root.rejected` (replacing an older rejected tree). An interrupted rollback can simply be rerun. Restore previous compatible Runtime/Engine **before** restarting services. An unknown admission/FPGA/OS state must remain unavailable rather than be forced to PASS.

## Acceptance statuses

| Gate | Claim |
| --- | --- |
| Host-only tests + CI | Software implementation PASS only if observed |
| Root upgrade receipt | `UPGRADED_NOT_EXECUTED` with fixed code SHA, old SHA and unchanged journal |
| Engine/Runtime integration | Independently verified by installed selection/runtime identities |
| Site 2 read-only preflight | `NO_KNOWN_BLOCKER_IN_OBSERVED_FIELDS` only; physical Site lock remains unverified |
| Site 2 admission diagnosis | `ADMITTED` and `revoke=PASS` (or no residue), not physical Flash |
| STM32F103C8T6 Flash | **NOT_RUN** until separately authorized real DUT operation |

The upgrade does **not** assert hardware ABI identity by itself. Root Site Admission and the native PS owner retain that responsibility when subsequently authorized to run.
