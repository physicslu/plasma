# ADR-0004 — FPGA Image Lifecycle and Programming-Flow Loading

> **Status: Accepted** (owner decision 2026-11-02). Programming-flow FPGA resolution is **implemented host-only** (DEP-B, PR #1703); physical load through it is NOT_RUN. See *Implementation*.
>
> **Supersedes:** [ADR-0003](0003-runtime-fpga-driver-reconfiguration-boundary.md) where it treats runtime bitstream reload / A/B images as deferred or excluded by design.
>
> **Related:** [FPGA contract](../development/plasma-fpga.md), [Embedded contract](../development/plasma-embedded.md), [Bundle v3](../architecture/ppu-canonical-bundle-packages.md), [Single Active Asset Set](../architecture/ppu-job-driven-package-resolution.md), [FPGA Image Asset Handoff](../deployment/ppu-fpga-asset-handoff-gate1.md), [OpenOCD architecture](../architecture/ic-support-openocd-plan-executor.md).
>
> This ADR authorizes no deployment, FPGA load or DUT operation.

## Context

ADR-0003 (Proposed, 2026-10-17 amendment) made one fixed Universal FPGA image the first-generation baseline and listed FPGA Manager reload and A/B images as deferred alternatives. Since then the project loads distinct paired images through Linux FPGA Manager (for example the Blue Pill SWD image), and Bundle v3 can deliver `fpga-image` Packages inside a PPU Asset Set. The repository had no accepted record of the image lifecycle rules or of when a required image is loaded.

## Decision

### 1. Current rules (restated from the current contracts)

- **Image + Manifest pairing.** Every FPGA BIN is delivered with its companion Manifest (`plasma.fpga.image.v1`). Before an authorized load, the protected Root checks the actual SHA256, board/FPGA part, ABI/identity, ownership/leases and Golden recovery prerequisites.
- **Keep Loaded.** After a proven successful FPGA Manager Download (genuine receipt, same-boot identity, exclusive ownership, safe state) the image stays loaded by default. A downstream MMIO/ABI or DPIDR FAIL is a test result, not a Golden Restore trigger.
- **Golden Restore** is invoked only on explicit selection or a documented fault-recovery need. Failed/unknown load, unsafe or in-flight state, or an unreaped owner fail closed without blind retry.
- **Execution boundary.** Z2 PS runs live OpenOCD with the `plasma_swd` adapter for the physical ABI-v5 SWD route. Z2 PL performs SWD/SPI pin I/O. SWPC builds and verifies host-side artifacts.

### 2. Programming-flow loading (new decision)

1. **Console decides delivery.** The Console/Controller selects which FPGA Package is delivered to a PPU, as part of the Asset Set carried by a Bundle v3 archive (`fpga-image` Package: prebuilt BIN + HWH + paired Manifest).
2. **PS loads on entering the programming flow.** When a programming flow starts, before any Site begins hardware work, the PS **FPGA Hardware Manager** (the single PPU FPGA configuration owner) compares the bitstream currently loaded in PL with the image the Job requires. If they differ, it loads the required image through Linux FPGA Manager, replacing the current image directly; no intermediate Golden load is required. No separate Console "load FPGA" command is needed.
3. **Checks before loading.** All Sites quiescent and no hardware consumers; exclusive ownership; Manifest/BIN SHA256, board/part and ABI/identity match; safe electrical/PL output state; recovery prerequisites. If any check fails the PPU reports **NOT_READY**, no Site work starts, and no substitute image is chosen.
4. **PPU level, not Site level.** Loading is a PPU-wide step. A SiteWorker never reloads the FPGA.
5. After a successful load, the Keep Loaded rules in §1 apply.

## Consequences

- ADR-0003's "runtime reload not required / excluded by design" position no longer governs. Its UIO/driver analysis remains reference material.
- [ppu-job-driven-package-resolution.md](../architecture/ppu-job-driven-package-resolution.md) is aligned with this ADR: an FPGA image mismatch is resolved by the PS FPGA Hardware Manager when the programming flow starts, not by a separate Console-authorized operation.
- Asset Set activation and FPGA configuration remain distinct steps; activating a Set does not by itself reload the FPGA.

## Implementation (DEP-B, host-only)

- **Default FPGA Image Library.** The Library is the set of immutable staged Sets on the PPU that carry exactly one `fpga-image` Package. A status read hashes only the Active Set and lists the others from their Manifest as `NOT_VERIFIED`; Job resolution hashes the catalogued Sets, and activation and the Root load verify the Set they use (#2050). After an activation, still inside the Runtime lease, the oldest Sets above 100 are removed; the Active Set, the one before it and catalogued Sets stay. `scripts/ppu_asset_set.py` `FPGA_LIBRARY` pins the owner-approved PYNQ-Z2 defaults by exact Bundle/BIN/Manifest SHA-256, with their actual validation level: `z2-swd-opp-v1-cd216fca3509` is granted programming use for SWD Sites 1–2 E/P/V; `plasma-multi-v3-pynq-z2-4s-m15-b7b35543600d` is installable but **not** qualified for programming (E/P/V NOT_RUN). Golden `base.bin` stays under the protected Root. The factory image stages them (`--fpga-bundle`, stage_only); Platform Inventory shows installed / loaded / qualified separately.
- **Before DEP-1817.** A missing, non-Image or stale Root checkpoint blocked resolution before the target was selected. The implicit factory qualification also applied to explicitly selected Images. A managed Programming Bundle could contain only Provider, Profile and firmware.
- **Exact selection.** A Controller-selected Bundle v3 may carry one `fpga-image` Package, referenced by the selected Profile and bound by the same Resource Set digest as its Provider and Profile. Manager accepts the exact submitted archive if its Provider and Profile match the selected route. The reference path supports the installed `plasma_swd` adapter and ABI-v5 Site resources. Root validates the paired BIN, HWH, Manifest, and device policy. The default Library still determines implicit selection and the programming grants on factory Images.
- **Resolution and switch.** A same-boot checkpoint must match Image ID, BIN SHA-256 and Manifest SHA-256 to reuse. Otherwise the Coordinator may plan a switch for the exact compatible Set. It re-plans under the deployment lock, holds the Runtime quiesce lease and calls the protected Root `bundle-load`. Root checks the live baseline, reservation, Site seals, owner fence, resource census and the pinned Golden recovery Image before writing PL. The completed load must pass Root identity and ABI readback. The Manager reserves the PPU after resolution and each Site uses its own existing admission. Sites in one PPU share the result and leave the selected Image loaded.

## Remaining gap

- Already existed: Bundle v3 admission and install of Asset Sets, and read-only FPGA handoff resolution reporting `VERIFIED_NOT_LOADED` (see the handoff document).
- A current-boot, verified Golden baseline allows the guarded load and can supersede an FPGA journal of an earlier boot, also one that a power loss left in flight (#1956). A same-boot in-flight entry or UNKNOWN remains fenced. The current Root can observe FPGA Manager state on a cold PYNQ-Z2, but has no independent electrical isolation or SAFE_OFF observation for unconfigured PL. Automatic load from that condition remains blocked.
- Physical Job-driven switching and Universal v3 E/P/V qualification (UV3-HIL-01) remain NOT_RUN. The separate protected engineering and recovery operations retain their documented purpose.
