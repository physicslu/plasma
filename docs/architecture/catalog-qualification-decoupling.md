# Catalog / Qualification Decoupling (CD)

Owner-approved Gate 1, baseline `a65654e1490e848eaea66c4da2c695a479e9f08f` (#1670). One Draft PR; no merge, deployment, hardware, CBO, programming Runtime or engine changes.

## CD-01–03: independent family evidence

Production Manifest remains the sole aggregate entrypoint (37 sources, 6,171 exact rows). It already contains manufacturer, family, relative path, row count, Git blob and SHA-256. No new parallel registry or duplicate manifest. F2/F4/G0 previously tied immutable qualification packets to the live aggregate manifest SHA. Use the existing family descriptor and packet's canonical CSV SHA instead; retain packet/lock bytes, profiles, source review and route receipts unchanged. The old baseline_manifest_sha256 is historical provenance, not live authority. Global DeviceCatalog.from_manifest still verifies every source and duplicate identity. Family loaders verify exact descriptor identity, path, count and bytes plus their existing per-row semantics. G4 already checks its own blob; do not rewrite frozen evidence.

## CD-04–08: integration and acceptance

L0.5 historical Git-blob replay fixed in #1670, reuse. Audit remaining broad CI triggers and frozen replay paths; narrow only proven independent dependencies; shared or unknown changes retain full relevant checks. Global projection, SQLite/Selector/Job Picker and execution denial unchanged. Verify all exact levels and projections against the trusted base, and test unrelated-family updates and malformed/missing/duplicate own source descriptors. CI comparison uses #1670's 34 workflows as observed baseline, not a promise of an arbitrary test count. Preserve #1657/#1662 source qualification evidence and provide migration notes; do not modify their branches. Gate 2 requires actual exact-head acceptance.

Delta planner: compare actual before/after manifest descriptors plus changed source paths. Only pure known catalog-data changes narrow F3/F7/G4/L4/L0 staging; unknown/shared changes run all. Global validation, source locks, ARMv7 route checks, SQLite and other research contracts remain. One-time migration parity compares full record payload and qualification description for each exact identity against the trusted base in a detached worktree. Existing #1657/#1662 may touch IC Support workflow; when rebasing preserve their added family steps, and extend the explicit planner family list only after reviewing their dependencies. Their branches and evidence are not modified. CI execution and measured savings remain pending.
