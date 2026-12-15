# PPU Root FPGA code: one update path (#1817 P1)

Status: **Current** · `Host-only` · Gate 2 pending. Not deployed; Z2 NOT_RUN.

## What changed

The protected Root FPGA code (`pl/hil/fpga_image_{root,guard,admission}.py`,
`software/python/plasma_interfaces/{__init__,linux_mmio}.py`) and the Root
entry (`z2/plasma-path2-root-entry`) are part of the Bootstrap control plane
in `/opt/plasma/bootstrap`. Every PPU Runtime update replaces them in the
same Coordinator transaction as the rest of the release:

1. The control-plane copy (`ppu-bootstrap-installer.py::_copy_scripts`) writes
   the closure, then **last** `/opt/plasma/bootstrap/.plasma-privileged-code.json`
   (file SHA256s, written by `ppu_privileged_source.manifest_bytes`).
2. The Coordinator checks every pinned SHA256 equals the release control-plane
   manifest (`ROOT_CODE_MANIFEST_NOT_RELEASE` otherwise), and snapshots /
   restores the manifest with the other control-plane files.
3. Copy and restore run under the Root lock
   (`/run/plasma-z2-swd05/supervisor.lock`) and the PPU reload fence
   (`/run/lock/plasma-mmio.lock`): no Root operation or Site admission sees a
   half-replaced closure. A busy fence refuses the update before any change.
4. Every Root operation (`trusted_local()`) re-verifies the closure against the
   manifest (`ROOT_CODE_CLOSURE_UNVERIFIED`): a mixed or unpinned closure fails
   closed.
5. After `runtime_active`, the retired `/opt/plasma/privileged/fpga-root*`
   trees and `/usr/local/libexec/plasma/z2-path2-root-entry` are deleted.
   `/var/lib/plasma-privileged` (the Root FPGA journal) is never touched.

## Retired

- `ps/root/ppu-privileged-source-install.py` (`upgrade` / `rollback` /
  `maintain`) and its separate transaction, backups and service stop/start.
  Root code is no longer updated by hand and never depends on the FPGA
  journal's Boot ID, FPGA image identity or Programming readiness.
- `docs/deployment/z2-root-code-controlled-upgrade-site2.md`.

## Authorization (D-1)

A Runtime update now carries the paired owner's Owner Operation Authorization
`runtime.deploy`, bound to the device, the exact archive SHA256 and the upload
(`plasmactl ppu update` / Manager / `ppu_deploy_api` issue it). This is the
existing owner-operation scheme, not publisher authenticity: SHA256 and CI PASS
do not prove who published a release.

## Migration and rollback limits

- Order (no compatibility path): a pre-P1 PPU refuses the new `authorization`
  field and a P1 PPU refuses an update without it. The first P1 Runtime goes to
  each PPU with a **pre-P1** `plasmactl ppu update` / Manager; after that, all
  Runtime updates use P1 clients (`plasmactl`, Control Station Manager).

- The first P1 update runs the previous Coordinator. Its snapshot does not
  contain the Root manifest, so a rollback inside that first transaction leaves
  no manifest and Root operations fail closed until the next successful update.
- After the retired tree is deleted, rolling back to a pre-P1 release leaves
  that release's Root entry without its code root: FPGA operations fail closed
  (`PPU_FPGA_TRUSTED_EXECUTOR_NOT_INSTALLED`) until a P1 release is redeployed.
- Factory images provision only the target profile and the empty
  `/var/lib/plasma-privileged`; the Root code arrives with the Bootstrap tree.

## Not in P1

Job-driven FPGA load from Golden (L3, P2); cross-boot `*_IN_FLIGHT` Root
journal recovery (L4); Runtime `RECOVERY_REQUIRED` clear (L5); sealed-Site plus
broken-Runtime repair cycle (L6). See Issue #1817.
