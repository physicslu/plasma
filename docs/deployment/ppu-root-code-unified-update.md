# PPU Root FPGA code: one update path (#1817 P1)

Status: **Current** · `Host-only` · Gate 2 pending. Not deployed; Z2 NOT_RUN.

## One Root code tree, one deployment authority

The protected Root FPGA code closure (`pl/hil/fpga_image_{root,guard,admission}.py`,
`software/python/plasma_interfaces/{__init__,linux_mmio}.py`) has exactly one
active tree on a PPU: `/opt/plasma/privileged/fpga-root`. The Root entry
(`/opt/plasma/bootstrap/z2/plasma-path2-root-entry`), the pinned OpenOCD
engine's Site admission and Bootstrap B2 static FPGA qualification all import
that tree. The Bootstrap tree carries no copy.

The Runtime release carries the closure as `runtime/root-code` (covered by the
release `SHA256SUMS`), beside — not inside — the control plane. Every PPU
Runtime update installs it in the same Deployment Coordinator transaction as
the Runtime and the Bootstrap control plane:

1. The transaction snapshot covers the Bootstrap control-plane files **and**
   the Root tree's `CODE_FILES` plus `.plasma-privileged-code.json`, and any
   bytecode the installed manifest pins (an older release may not ship it).
2. Under the Root lock (`/run/plasma-z2-swd05/supervisor.lock`) and the PPU
   reload fence (`/run/lock/plasma-mmio.lock`), the Coordinator requires the
   release's `runtime/root-code` to be exactly the verifier's `CODE_FILES`
   (`ROOT_CODE_RELEASE_INVALID` otherwise), removes the manifest, writes each
   file atomically (0644, directories 0755, no symlinks, no unpinned bytecode), then
   writes the root-private manifest **last** (0600) and checks it pins the
   release bytes (`ROOT_CODE_MANIFEST_NOT_RELEASE` otherwise). A busy fence
   refuses the update before any change.
3. Any failure before `runtime_active` restores the snapshot under the same
   fences, manifest removed first and written back last — and only when every
   Root file was restored. A failed restore leaves the tree unpinned (refused
   by the Root and by Site admission) and the deployment `recovery_required`;
   the existing Force / device-local repair runs a new full transaction.
4. Every consumer verifies the tree with the one existing verifier
   (`ppu_privileged_source.verify_source`, the Bootstrap's copy): manifest
   present, every pinned SHA256, no other file.
   - Root entry: every operation (`trusted_local()` → `verify_code_closure`,
     `ROOT_CODE_CLOSURE_UNVERIFIED`), fresh `python -B -m` process.
   - Site admission (engine, unchanged): root-owned tree and root-private
     manifest, then the Root's `trusted_local()` before the reload fence, Site
     lock or record; fresh `python -I -B` process per admission.
   - Bootstrap B2 (long-running service): verifies before import
     (`FPGA_ROOT_CODE_UNVERIFIED`), drops any cached `pl.hil` Root modules,
     imports without bytecode, requires every Root module to come from the
     tree (`FPGA_ROOT_MANIFEST_PARSER_UNTRUSTED`) and the manifest digest and
     identity to be unchanged after import (`FPGA_ROOT_CODE_CHANGED`).
5. After `runtime_active` the retired standalone-upgrade state
   (`fpga-root.{previous,next,retired,rejected}`, `fpga-root.transaction.json`),
   `/usr/local/libexec/plasma/z2-path2-root-entry` and the Root-closure copies
   an earlier Bootstrap tree carried are deleted. Never the active tree; never
   `/var/lib/plasma-privileged` (the Root FPGA journal). A cleanup error never
   fails a committed release.

Software deployment never reads the FPGA journal, its Boot ID, the FPGA image
identity or Programming readiness, and never writes the PL.

## Release-built bytecode (#2096 P1)

Every Root process is new and runs with `-B`, so it used to compile the whole
closure at each start. The release therefore ships one bytecode file per source,
`__pycache__/<module>.cpython-312.pyc`, built by the pinned Python 3.12 like the
bytecode inside `ppu.pyz`. They are part of `CODE_FILES`: pinned, verified,
snapshotted and restored exactly like the sources. They are checked-hash, so
Python compares them with the source at every import and compiles the source if
they differ. `product-release.py` admits exactly these five `__pycache__` paths
in a payload and no other.

The header of a bytecode file only names a source, so it proves nothing about
the rest. The release build and its validation (`ppu-runtime.py`) therefore
compile every source again and require the same code, byte for byte after
normalisation; they refuse to run on any Python but the pinned 3.12.

The Bootstrap's Deployment Engine has no bytecode file at all. The system Python
differs from the one that builds a release, so the service compiles the installed
source itself, keeps the code in memory and hands it to each Engine process
through standard input.

## Retired

- `ps/root/ppu-privileged-source-install.py` (`provision` / `upgrade` /
  `rollback` / `maintain`) and its separate transaction, backups, Boot-ID
  check and service stop/start.
- `docs/deployment/z2-root-code-controlled-upgrade-site2.md`.

## Unchanged

The OpenOCD engine artifact, its qualification evidence, the Site admission
bytes and the Device Catalog accepted results (zero re-qualification).

## Authorization (D-1)

A Runtime update carries the paired owner's Owner Operation Authorization
`runtime.deploy`, bound to the device, the exact archive SHA256 and the upload
(`plasmactl ppu update` / Manager / `ppu_deploy_api` issue it). This is the
existing owner-operation scheme, not publisher authenticity: SHA256 and CI PASS
do not prove who published a release.

## First migration

**A first Runtime update PASS is not a completed P1 migration.**

| After | Runtime + Bootstrap control plane (Root entry, B2, verifier) | Root code tree | Per-operation closure check | libexec entry, Bootstrap closure copy |
|---|---|---|---|---|
| 1st update (pre-P1 Coordinator) | P1 | **pre-P1** (main's bytes and manifest, unchanged) | **not active** (main's Root code; install-time verification only, as before) | still present (unused) |
| 2nd update (P1 Coordinator) | P1 | P1 | active | removed |

The P1 Root entry differs from main's only in comments (same commands, tree
and interpreter flags) and needs nothing from P1 Root code. The P1 B2
verifies main's tree with the existing verifier and loads main's parser.
Migration is complete when the manifest's file digests equal the release's
`runtime/root-code` SHA256SUMS entries and
`/usr/local/libexec/plasma/z2-path2-root-entry` is absent. The second
ordinary Runtime update completes it; no manual file change, upgrade tool or
compatibility layer.

- main's Coordinator installs the P1 release with the release's own
  `_copy_scripts`; it snapshots and restores only the Bootstrap files, and P1
  keeps the Root closure out of them, so it never writes the Root tree. The
  main-provisioned tree stays as it was and stays pinned; the new Root entry and
  the unchanged Site admission accept it.
- The next update, by the P1 Coordinator, replaces the Root tree under the
  fences with snapshot and rollback, and retires the legacy state.
- Order (no compatibility path): a pre-P1 PPU refuses the new `authorization`
  field and a P1 PPU refuses an update without it. The first P1 Runtime goes to
  each PPU with a **pre-P1** `plasmactl ppu update` / Manager; after that, all
  Runtime updates use P1 clients.
- Factory images no longer contain the Root tree: a fresh device's first
  Runtime update installs it. Before that, B2 for an FPGA Bundle
  (`FPGA_ROOT_MANIFEST_PARSER_MISSING`) and the Root entry fail closed.

## Not in P1

Job-driven FPGA load from Golden (L3, P2); cross-boot `*_IN_FLIGHT` Root
journal recovery (L4); Runtime `RECOVERY_REQUIRED` clear (L5); sealed-Site plus
broken-Runtime repair cycle (L6); automatic Python Runtime REPLACE (UA02).
See Issue #1817.
