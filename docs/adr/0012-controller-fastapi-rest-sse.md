# ADR-0012: Controller API modernization with FastAPI and SSE

Status: Owner-approved Phase 1A production migration (PR #1580, 2026-11-30). Phase 1B SSE and Phase 1C React EventSource are separate follow-up PRs, excluded from this merge gate. Implementation and final qualification pending; not merged or deployed.

## Context

The inspected baseline is d3679f42c0bc4b5e79e5050035691e52e3da3fd5. The installed plasma-manager entrypoint is plasma_manager.bootstrap_server:main. Its handler extends plasma_manager.server.PlasmaManagerHandler; both participate in the HTTP contract. The base serve function owns registry recovery, observation persistence, poller startup and shutdown. The Python distribution is shared with the PPU.

## Decision

1. Phase 1A replaces the Controller Manager HTTP transport with FastAPI/Uvicorn, retaining the existing REST paths, methods, status codes, error envelopes, binary responses, security headers and exact managed relay allowlist. No permanent parallel legacy server.
2. Keep existing domain ownership, durable journals, operation gates, PPU authentication and unknown-outcome reconciliation. Use one service process with shared coordinator state; do not run blocking domain operations on the ASGI event loop.
3. Install FastAPI dependencies only for Controller deployments, not the PPU package installation path. Preserve service entrypoint and configured bind addresses.
4. Phase 1B adds authenticated same-origin SSE via Manager and BFF; Phase 1C migrates the affected React polling consumers. Preserve REST snapshots and durable Cycle History as authoritative. Reconnect must recover gaps; slow subscribers must not block execution. Events are notifications, not commands.
5. No PPU API, runtime, FPGA, hardware or deployment changes in this Gate 1. Manager-to-PPU polling remains unchanged.

## Acceptance

Preserve applicable existing test assertions, including DNS-independent bind, managed relay denial, binary output, persistence and lifecycle safety. Adapt transport-specific fixtures only as necessary. Verify existing REST behavior in Phase 1A. Subsequent Phase 1B/1C PRs own SSE reconnect, authorization, bounded subscriber resources and snapshot recovery before removing corresponding UI polling. Run affected host-only CI and Mock PPU integration; report exact-head evidence and any unrun checks. No physical HIL claim. Gate 2 governs merge.

## Consequences

OpenAPI documentation and typed schemas can reduce hand-maintained HTTP infrastructure. Framework defaults must not silently change validation or error semantics. New dependencies and streaming lifecycle introduce regression risk. No claim of measured latency, CPU, RAM or programming throughput improvement until measured.

## Controller packaging decision (owner approved 2026-11-30)

Replace the Controller Manager zipapp with a platform/CPython-ABI-specific Wheelhouse and versioned venv. Publisher resolves dependencies and builds the first-party wheel in the connected build environment, records every resolved version and SHA-256, ships the dependency closure, third-party licenses and required data/assets. Installer creates the venv at its final path and installs exclusively from the verified local wheelhouse using pip --no-index --only-binary=:all: --require-hashes. No target source builds, external URLs, package indexes or ambient site-packages. The compatible interpreter, venv and pip prerequisites must be locally available; installation cannot bootstrap them from the Internet. Never relocate a venv between machines or version directories. The Linux source-reference deployment builds a local wheelhouse in its publisher phase, installs offline into the final release directory, and only activates after validation. Existing legacy release directories and saved units remain valid rollback inputs; new Linux Manager services and Mock CD use ASGI. The existing Windows MSI embeds CPython using python312._pth and the Manager zipapp; this is not a qualified venv/pip base. Publisher and Installer must supply or select a compatible full CPython runtime with offline venv/ensurepip support, verify its identity, and fail closed without downloading missing prerequisites. Windows Publisher stages the pinned full CPython 3.12.10 x64 from the build interpreter, excludes build site-packages, records the staged payload digest, and probes the copied interpreter. MSI prepares its version-specific venv before SCM StartServices; target machines never fetch Python or wheels. The existing macOS interpreter prerequisite must likewise be checked. No unsupported platform may be silently advertised as qualified.

Zero Internet Dependency is a mandatory product property for Controller and PPU. Factory LAN remains available for local REST/SSE and programming. All Swagger UI JS/CSS/favicon and other required browser assets must be shipped locally; no CDN, account, licensing or cloud dependency for local operation. Phase 1A pins the fastapi-offline 1.7.7 wheel by SHA-256 as a static-asset source only, exposes exactly three local asset files, disables remote schema validation and interactive submission, and retains existing Manager policy. The initial OpenAPI overview documents stable Manager-owned endpoints; dynamic relay and full request/response schema coverage remain to be validated. Preserve local Catalog and evidence roots. Existing PPU runtime/package/ABI are unchanged.

Install into a new version directory without altering the active runtime. Verify before switching the active service; maintain the previous version and compatible durable-data/schema rollback contract. Retire manager.pyz only after product packaging, install, upgrade and rollback acceptance. Do not enable a permanent alternate production transport.

## Catalog clean-cutover acceptance (existing CQES owner decision)

The 2026-11-29 CQES decision in [Catalog Database v1 §8](../architecture/catalog-database-v1-data-only-publication.md) explicitly excludes conversion of disposable v2/v3/v4 development Catalogs and legacy Profile history. This transport PR must not introduce a migration engine, fallback reader, automatic deletion or implicit replacement. A separately authorized clean cutover must identify the disposable database, preserve unique engineering evidence and quiesce conflicting writers and unresolved batches. The packaged launcher seeds a verified product v5 snapshot only into a nonexistent path. An existing unsupported database remains unchanged and is rejected with the clean-replacement diagnostic. Existing product v5 data, current local Profiles and overlays must not be reseeded. Native legacy-to-wheel installer upgrade acceptance uses a disposable host with no pre-existing Catalog requiring replacement; it verifies config/registry preservation and a fresh v5 seed, not legacy database migration. Native rollback injected before candidate service startup verifies service activation recovery, not post-write database rollback.

## CI trigger governance (owner decision 2026-11-30)

The full three-platform Controller runtime packaging acceptance remains workflow_dispatch only. This supersedes the briefly approved automatic packaging trigger because its repeated cost during PR iteration is excessive. The normal Python host-only CI continues to exercise Linux offline wheelhouse installation and isolated Uvicorn loopback smoke automatically. Run full packaging acceptance manually against the final candidate HEAD before Gate 2; select the PR branch rather than main and record the exact source SHA. Native MSI/pkg acceptance remains manual. No deployment, publishing or hardware authorization follows from these tests.

## Air-gapped acceptance (required before Gate 2)

- Produce the platform-specific locked wheelhouse in Publisher and verify dependency closure and hashes.
- Clean target environment, external network denied by OS-level isolation, install using local wheels only; pip check, imports, native extensions and service entrypoint must pass. Reject missing/corrupt wheels and external URL requirements.
- Qualify supported Controller OS/architecture/Python ABI combinations; no claim that a Linux namespace test certifies Windows or macOS.
- Verify packaged Console/BFF, Manager REST and local Swagger assets, Catalog, Mock PPU programming, upgrade and rollback under denied Internet access while allowing required local communication.
- Preserve existing tests and PPU release contract; do not equate a candidate wheelhouse smoke test with product installer acceptance.

This ADR is a decision record, not evidence that implementation or acceptance is complete. Update the affected development contracts alongside implementation.
