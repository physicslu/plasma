# CI/CD Validation Architecture

Status: **Current repository validation and delivery contract**

## 1. Purpose

Plasma CI/CD is organized by **risk boundary and authority**, not by directory size or workflow count.

The governing question is:

> For this change, which executable contract can realistically regress, and what is the cheapest gate that proves it?

A workflow must run because it owns a real dependency. It must not run merely because a broad path glob happens to include an unrelated data file.

Priority:

```text
correctness
  -> authority / dependency ownership
  -> isolation of failure domains
  -> reproducibility / auditability
  -> feedback latency
  -> runner efficiency
```

## 2. Top-level validation domains

The repository has several independent validation domains:

```text
Repository / docs
    -> repository-contracts

Web / Control Station software
    -> web source / browser / runtime / installer gates

Python / PL software
    -> Python + PL source tests
    -> software runtime acceptance

Device Catalog
    -> historical catalog regression
    -> current catalog regression
    -> family-specific bounded discovery/policy/admission

AI IC Support research
    -> manufacturer evidence processing
    -> Evidence Pack / applicability
    -> AI extraction benchmarks
    -> candidate programming-method research

PPU / Z2 release
    -> packaging
    -> ARMv7 / QEMU acceptance
    -> installer / network / release qualification
```

These domains can reference one another's facts without sharing the same CI gate.

A PASS in one domain does not imply a PASS in another:

```text
Device Catalog admission
    != OpenOCD programming support
    != PPU implementation
    != Socket support
    != physical IC qualification

AI IC Support research PASS
    != software runtime support
    != PPU implementation
    != real-IC programming validation

GitHub software CI PASS
    != SWPC deployment acceptance
    != Z2 / FPGA hardware acceptance
```

## 3. Device Catalog authority

`data/device-catalog/` owns commercial IC identity and user-selectable catalog admission.

A Production ICPN means the exact commercial part is admitted to the selectable catalog with its canonical identity/metadata evidence. It does **not** mean every programming backend supports it.

Primary workflows:

```text
.github/workflows/device-catalog-validation.yml
.github/workflows/device-catalog-current-validation.yml
.github/workflows/device-catalog-stm32-family-validation.yml
```

The STM32 family workflow classifies the changed paths and dispatches only the affected deterministic family profiles for STM32F0, STM32F2, STM32F3, STM32F7, STM32G0, and STM32G4. Shared catalog infrastructure changes fail closed to all managed profiles. The command profiles remain explicitly family-specific so distinct validation semantics, such as the STM32F2 bounded replay/shadow contract, are not hidden behind a false assumption that every family lifecycle is identical.

Catalog changes may run targeted catalog-facing adapter tests when those tests are part of the catalog contract. They must not fan out into the complete Python/PL suite, PPU release, or Z2 release merely because the Production manifest gained rows.

The governing invariant is:

> ICPN count is inventory/selectability. Backend capability is status.

Examples of orthogonal capability status include:

```text
OpenOCD mapping / execution support
Plasma native programming support
PPU qualification
Socket availability
Electrical qualification
HIL / physical programming verification
```

## 4. AI IC Support research authority

`data/ic-support/` is an AI-assisted **research/pilot** domain for deriving evidence-backed programming knowledge and candidate programming methods from manufacturer documentation.

Primary deterministic workflow:

```text
.github/workflows/ic-support-validation.yml
```

Networked manufacturer-source validation remains separately bounded, for example:

```text
.github/workflows/ic-evidence-live-validation.yml
```

AI IC Support research does not own:

- commercial ICPN admission;
- Plasma software runtime behavior;
- OpenOCD execution implementation;
- PPU implementation;
- Socket support;
- physical programming qualification.

Therefore ordinary AI IC Support research changes must not trigger Python/PL runtime tests or release qualification.

The research workflow may depend on a **precise retained reference input** when the benchmark itself binds that input. For example, the STM32F103C research pilot pins the STM32F1 commercial catalog. That precise data-to-data dependency is valid; it is not permission to trigger the workflow for every new ICPN in every family.

Research output is not automatically promoted into runtime support. Promotion requires a separate capability/runtime contract.

## 5. Python and PL source tests

Workflow:

```text
.github/workflows/python-tests.yml
```

Primary responsibility:

- Python source regressions;
- PL source regressions;
- software-owned repository/configuration checks executed by this workflow.

The regression tests run in three parallel jobs. `software/python/tests/conftest.py` owns the file lists:

| Job | Suite | Content |
| --- | --- | --- |
| `test` | `general` | every file that is not listed, and all non-pytest checks |
| `test-integration` | `integration` | the slowest files that use the Manager and the PPU Runtime together |
| `test-ps-ppu` | `ps-ppu` | the slowest PS/PPU files; the job removes `controller/manager` first, so a file that needs it fails |

- A new test file runs in `general` until someone lists it. List a file only to balance the job times.
- Only a PR may skip `test-ps-ppu`, and only when every changed file is a Manager test or one of the Manager modules named in the `scope` job. Safety, shared, deleted, renamed and unknown paths run everything. Main never uses this rule.
- Each job has its own validation receipt. A skipped job has none, so main runs it.
- `python-result` fails when a job failed, was cancelled, was skipped without that rule, or reported no test result.

Device Catalog data-only changes do not trigger this workflow. Catalog-specific Python adapter behavior is validated by the Device Catalog domain where required.

AI IC Support research data does not trigger this workflow merely because research artifacts exist in the same repository.

## 6. Runtime, installer and release gates

Software/release workflows validate executable or deployable artifacts, not catalog inventory counts.

Examples:

```text
.github/workflows/control-station-runtime.yml
.github/workflows/ppu-release.yml
.github/workflows/z2-ps-release.yml
.github/workflows/product-release.yml
.github/workflows/windows-control-station-installer.yml
.github/workflows/macos-control-station-installer.yml
```

PPU and Z2 gates own risks such as:

- immutable release payload construction;
- ARMv7 userspace execution;
- QEMU qualification;
- installer behavior;
- PPU networking acceptance;
- release artifact integrity.

Within the PPU release gate, **packaging/runtime qualification and heavy network qualification are separate risk surfaces**. A change can legitimately alter the packaged PPU payload without changing network commissioning semantics. The PPU release workflow therefore keeps package construction and ARMv7 runtime acceptance active for real packaged-runtime changes, while Network Phase 1/2, Virtual PPU Network Lab and Static IPv4 fault/repeatability gates are additionally routed by `tools/ci/ppu-network-trigger.py`.

The routing contract is deliberately fail-closed for foundational PPU/network code and fail-open only for reviewed non-network surfaces. For example, `catalog/qualification/openocd_software_qualification.py` and `release/openocd-qualification/**` can change the packaged OpenOCD qualification projection and therefore still require the normal PPU package/runtime gate, but they do **not** by themselves justify Static IPv4 or privilege-parity acceptance.

A Device Catalog row addition does not alter those artifacts by itself and therefore does not trigger those release gates.

Conversely, changes to PPU/Z2 software, packaging scripts, deployment contracts, or explicitly executed release tests must still trigger the appropriate heavy release validation.

## 7. Capability status is separate from catalog admission

The product model is:

```text
Manufacturer identity evidence
        |
        v
Device Catalog
        |
        +--> ICPN selectable = yes
        |
        v
Capability / qualification state
        +-- OpenOCD
        +-- Plasma native / PPU
        +-- Socket
        +-- electrical
        `-- physical/HIL
```

A catalog ICPN can therefore be valid and selectable while a capability is `unsupported`, `unqualified`, `unknown`, or `not tested`.

CI must preserve that separation. Missing backend support is not a reason to hide a valid commercial ICPN from the catalog.

## 8. Research–Product separation (CIDA-B)

The former pilot bridge (a Product-side `ic_support` resolver) is removed.
Research and Qualification code lives only under `catalog/` and is a Catalog CI
input; Product code never imports it and Product artifacts never contain it.

| Change domain | Validation |
|---|---|
| `catalog/research/`, `catalog/qualification/`, `catalog/*.py`, `catalog/tests/` | Python ICPN SQLite (Catalog CI); never PS Full Suite, Mock CD or Mock Browser |
| Product Catalog data the Publisher reads (traced) | Catalog CI (`catalog/tests/test_publisher_input_routing.py`) |
| Shared Product contracts (Data Model, Projection, SQLite reader) | Catalog CI and the Product consumers |
| Controller / Manager / PS Runtime | Runtime CI only |

Product CI and the Mock stacks consume the verified Product Catalog artifact
(trusted-main Component Artifact Cache, or the explicit Engineering Publisher
on a cache miss). See `research-product-decoupling.md`.

## 9. Trigger ownership rules

1. **Authority first.** Decide which domain owns the changed fact before choosing a workflow.
2. **Executable dependency beats directory convention.** A path glob is evidence of dependency only when the workflow actually owns the risk.
3. **ICPN inventory is not a release artifact.** Device Catalog additions do not trigger Python/PL, PPU, or Z2 release qualification by default.
4. **AI research is not runtime.** `data/ic-support/**` research changes do not automatically trigger software runtime validation.
5. **Capability is orthogonal to identity.** OpenOCD/PPU/Socket/HIL status does not gate catalog selectability unless a separate product policy explicitly says so.
6. **Use precise cross-data dependencies.** A benchmark may trigger on one pinned catalog source it actually binds; do not replace that with a whole-family or whole-production glob.
7. **Tests are not deployable runtime by default.** Release workflows follow only tests/helpers they execute directly.
8. **Documentation is not runtime by default.** Markdown belongs to documentation integrity unless a release process consumes it.
9. **Route heavy sub-gates by risk, not package membership alone.** If a module is packaged into the PPU but cannot affect network commissioning, package/runtime acceptance may still be required while heavy network fault-injection is skipped.
10. **Do not weaken a real dependency to save runners.** If a true code-level dependency exists, fix the architecture rather than hiding it with a path exclusion.
11. **Historical evidence stays historical.** Current catalog growth must not rewrite old phase boundaries.

## 10. Concurrency and superseded runs

PR-oriented workflows that can be superseded by a newer commit should use workflow-level concurrency such as:

```yaml
concurrency:
  group: ${{ github.workflow }}-${{ github.event.pull_request.number || github.ref }}
  cancel-in-progress: true
```

The invariant is:

> Once a newer commit supersedes an older PR commit, the obsolete run should not continue consuming runners unless the workflow has an explicit evidence reason to complete every run.

Manual/live evidence workflows may intentionally use different concurrency semantics.

## 11. Required validation for CI topology changes

A CI topology PR should prove its own boundary:

- modified workflows self-trigger when practical;
- retained validation commands remain owned somewhere appropriate;
- no software/runtime test is deleted merely to obtain a green result;
- no historical evidence is rewritten to present-day numbers;
- documentation integrity remains green;
- a later data-only catalog PR should demonstrate that Python/PL, PPU and Z2 no longer fan out;
- a later AI IC Support research-only PR should demonstrate that software/runtime gates no longer fan out.

## 12. Historical evidence boundary

`data/device-catalog/research/**` contains admission plans, baselines, retained evidence and audit records whose counts represent the repository state at those historical checkpoints.

Do **not** rewrite old numbers to match the current Production catalog. They are transaction evidence, not current coverage documentation.

The authoritative current catalog count belongs to:

```text
data/device-catalog/production/icpn-v1-manifest.json
```

## 13. Related documents

- [Documentation Maintenance](../development/documentation-maintenance.md)
- [Operator Acceptance Test Matrix](../development/operator-acceptance-test-matrix.md)
- [Mock Continuous Delivery](../development/mock-cd.md)
- [Runtime Acceptance](../testing/runtime-acceptance.md)
- [IC Support Coverage Normalization](ic-support-coverage-normalization.md)
- [IC Support Runtime Resolver Foundation](ic-support-runtime-resolver.md)
- [Product Deployment Foundation](../deployment/product-deployment-foundation.md)
- [Product Release Format v1](../deployment/product-release-format.md)

## Component build domains (CBO-1A)

Build routing is narrower than the four existing CI workstreams; those
workstream owners are unchanged. A trigger may select a source/compatibility
test without authorizing a production build or deployment.

| Domain | Actual input boundary | Producer / acceptance |
| --- | --- | --- |
| Console / IC Selector UI | Web sources, npm lock, Node and build config | Web validation; explicit Controller packaging |
| Manager | Shared Python distribution, Python ABI, platform, dependency resolution | Controller wheelhouse; explicit packaging |
| ICPN | Catalog data, source-reviewed qualification, SQLite publisher/schema | Catalog / ICPN SQLite CI; independent publication |
| PS Runtime | PPU packages minus the explicit Catalog-only exclusion list; full-copy control plane | Reusable PPU release producer; Z2 PS kit consumes same-run archive |
| Bootstrap | Factory control-plane source inventory and diagnostic kit | Bootstrap regression and factory bundle |
| FPGA Root | Privileged code closure, protected entry and verifier/installer | Bootstrap and full-copy payload validation; separate installed Root identity |
| CPython | Source pin, version, toolchain and build recipe | Z2 PS release; exact build cache |
| OpenOCD | Native/compiler inputs and separate packaging/qualification inputs | Existing reusable Engine workflow; #1626 |
| PL | Project RTL, XDC, IP/BD, Tcl, board and Vivado | PL host CI; explicit authorized host build |
| Engineering Tools | SWPC-specific operators, runner, dispatcher and archive tools | Existing tool/contract tests; no product build unless actually shipped or a build input |
| Demo Mock | Demo-only configuration and harness vs shared product Mock implementation | Mock CD / browser and explicit demo build; shared shipped code remains a product input |
| Test Infrastructure | Fixtures, tests, CI harnesses and source contracts | Relevant existing test owner; build only if needed to exercise the affected contract |

The Z2 kit ships only the Z2 PS backend of plasmactl, not every backend.
PPU Runtime excludes the exact Catalog-only modules declared by its existing
packager. The existing Bootstrap installer control-plane inventory is the
authority for positive release triggers; do not drop full-copy dependencies
when narrowing paths. The product Mock PPU currently lives in the shared
Python distribution and PPU package tree: it is not yet a physically separate
demo artifact, and cannot be excluded by its filename. No demo behavior or
packaging format is changed here.

The Controller wheelhouse acceptance runs only on distribution or relevant
packaging inputs; generic source/CLI regression still runs. Web's integration
backend source contract can run alone without the Web build. Unknown Git
diff identity defaults to validation, not skipping. Release-only and
platform-specific package acceptance remains explicit. CBO-1B unifies the PPU producer and preserves the existing Engine cache contract. Cross-run component artifact caching remains separate CBO work.

### RAO-5A — Controller storage dependency boundary

Physical source isolation must follow persistence authority rather than the file
extension or the use of SQLite. Current source and artifact boundaries:

| Responsibility | Current source / authority | Isolation treatment |
| --- | --- | --- |
| Product Catalog and customer Profile revisions | `plasma_web/catalog_sqlite_repository.py`, `catalog_sqlite_selector.py`, `plasma_manager/programming_profiles.py`; Manager-owned product SQLite | Controller storage; retain independent ICPN publication and exact revision semantics. Move with Manager package/import closure. |
| Last-known PPU observations | `plasma_manager/persistence.py`, `observation.py`; optional `observation_db_path` | Controller-local observation cache, never physical Job authority; move with Manager wiring. |
| PPU registry and Manager programming recovery | `plasma_manager/registry.py`, `programming.py`, `programming_batch.py` | Preserve durable admission and receipt identity; coordinate the source-path migration with PERF-03R. |
| Console D1 scaffold | `controller/web/db/index.ts`, `schema.ts`; empty default schema | Not the production Catalog or Manager storage; no migration or additional DB infrastructure warranted. |
| PPU execution | verified Active Bundle, Job binding, local Job state and safety | No Controller Catalog/Manager persistence dependency; retain the existing PPU zipapp exclusions and Catalog-free execution tests. |

RAO-5A extends the existing actual PPU zipapp membership and Controller staging
regressions to check these ownership boundaries. This is a source/artifact
contract check, not a database schema change or a physical migration of the
shared Python packages. RAO-5A.1 initially deferred those moves until PERF-03R
PR #1658 integrated; the owner subsequently approved RAO-5A.2 to proceed first.
No new database, schema, gate or production data migration.

### RAO-5A.2 — Manager source ownership and parallel integration

Baseline: RAO-5A.1 merge `c2091502e5b76845855b237c697b23d10298e2a3`.
The Manager example configuration is Controller-owned at
`controller/manager/config/manager.example.yaml`; operational configuration
and persisted databases remain operator-local. The canonical checkout source
root for the existing `plasma_manager` package is `controller/manager/src/`.
Keep the installed namespace, entry point, wheel/zipapp contracts and the
existing PPU-side protocol mirrors. Do not use symlinks or duplicate modules
as permanent import compatibility. All 21 Manager Python modules have been
relocated from `software/python/plasma_manager` to
`controller/manager/src/plasma_manager` with identical Git blob bytes and
file modes. The existing wheelhouse stages packages by their logical namespace.
The approved source mapping uses setuptools' explicit
`[tool.setuptools.package-dir]` table in the existing distribution manifest.
The wheelhouse, legacy Manager zipapp and Catalog/Controller exact-input
inventory consume this mapping; staging removes only this checkout-layout
table and verifies all other manifest metadata is unchanged. Installed
namespace and artifact membership remain flat. The mapping regression moves a
Manager fixture, compares staged bytes and checks that mapped-source changes
invalidate its exact-input key. The known direct source consumers, source-only
tests and equivalent CI trigger paths have been updated with the move;
full candidate acceptance is still required. Manager observation and registry
persistence move with the package, not with PPU Gateway durability. No CBO policy, cache
algorithm, trust rule or PPU source inventory change is authorized.

PERF-03R snapshot `bdaf05bb838fa4fd2a6548f0fc181037c0ff4cef` (#1658) remains
independently owned. Of its 30 changed paths, the following 12 map to relocated
canonical paths:

| Previous repository path | Canonical repository path |
| --- | --- |
| `software/python/plasma_manager/asgi.py` | `controller/manager/src/plasma_manager/asgi.py` |
| `software/python/plasma_manager/bootstrap_server.py` | `controller/manager/src/plasma_manager/bootstrap_server.py` |
| `software/python/plasma_manager/fleet.py` | `controller/manager/src/plasma_manager/fleet.py` |
| `software/python/plasma_manager/programming.py` | `controller/manager/src/plasma_manager/programming.py` |
| `software/python/plasma_manager/programming_batch.py` | `controller/manager/src/plasma_manager/programming_batch.py` |
| `software/python/tests/test_manager_fleet.py` | `controller/manager/tests/test_manager_fleet.py` |
| `software/web/app/api/manager/bootstrap-bff.ts` | `controller/bff/src/bootstrap-bff.ts` |
| `software/web/app/engineering/bundle-programming-api.ts` | `controller/web/app/engineering/bundle-programming-api.ts` |
| `software/web/app/engineering/managed-programming-workspace.tsx` | `controller/web/app/engineering/managed-programming-workspace.tsx` |
| `software/web/app/fleet/factory-console-v2.tsx` | `controller/web/app/fleet/factory-console-v2.tsx` |
| `software/web/app/programming/batch-statistics.ts` | `controller/web/app/programming/batch-statistics.ts` |
| `software/web/tests/read-binary-bff-manager-http.test.mjs` | `controller/integration/tests/read-binary-bff-manager-http.test.mjs` |

The remaining 18 paths retain their names: six shared production modules
(client, Core job logging, Server, SiteManager, Gateway and Gateway base),
nine shared test files, the REST contract and two PERF-03R evidence/handover
files. Do not move cross-product fixtures merely because a test exercises
Manager. Validate the committed patch in an isolated fixture; never rewrite
the PERF-03R branch or claim unpushed local changes are tested. Preserve Batch,
Receipt, Recovery and no-blind-resend semantics.

The earlier 20-path replay at checkpoint `f127dec3fd4e` remains historical
evidence. The 30-path replay at checkpoint `6c3666af63219` independently
verified three context merges. Against subsequent RAO checkpoint
`1f7a1ff44aed658746f35390d8cc5781a59e17e4`, all 30 mapped preimages and
resulting blob identities/modes were verified in isolated Git tree
`758e4705404f88589ce76b841fc5f143d4981e07`, including the additional Fleet
test relocation. No unrelated differences or retired Manager paths were
introduced. This is content replay evidence only, not integrated runtime
acceptance; recheck if either snapshot changes.

### RAO-5A.2 — Controller test ownership and remaining storage boundary

Eleven independent Manager regressions (configuration, read-only contract,
observation persistence, schema safety, server persistence wiring, client,
transport state, poller startup, invalidation broker, Cloudflare transport and
Site configuration allowlist) are relocated to
`controller/manager/tests/` without modifying their assertions. The canonical
local pytest `testpaths` includes both roots; the existing general CI suite
explicitly collects both, retaining the existing conftest suite classifier.
The integrated development test command also includes both roots. Targeted
old-directory commands no longer discover moved tests; use the canonical
full-suite invocation rather than a stale explicit path. Preserve historical
immutable evidence references. Test-only path routing follows the original
Python/Mock/Repository owners. LOC method v4 adds the Controller-owned test
root with equivalent historical classification; compare both revisions under
v4, not against historical reports with different method versions.

Fourteen further Manager-owned tests (ASGI, managed transport, Console B3,
managed relay, network commissioning and REST, PS loopback and PS-only
topology, registry seeds, runtime activation and registry, Site CAS, SSE,
and Fleet) move with identical blob bytes and modes. The existing targeted
PPU network, Controller packaging and SSE commands/trigger predicates follow
the new test paths; their owners and assertions remain unchanged. The
Manager Bootstrap test stays at its original shared test path because the
PPU unified-deployment test imports its fixtures via a package-relative
import. The Bootstrap REST and Batch cohorts similarly supply shared test
fixtures across Manager, PPU, EEPROM, Mock, Profile and Site safety tests;
retain that shared test package and its existing CI selection. Since the
PERF-04-01 production log (#1671), the journal serialization test also
supplies `store_journal`/`stored_journal`/`log_snapshot` to nine shared
programming/Batch tests via package-relative imports, so it stays at
`software/python/tests/` with main's exact blob. The two
Catalog selector tests retain their ICPN/packaging split. No duplicate test
implementation, fixture forwarding shim, or assertion change is required.
The Fleet test relocation requires mapping the committed #1658 patch to
controller/manager/tests/test_manager_fleet.py in the isolated replay.

The Manager observation SQLite persistence and programming journal code are
already physically Controller-owned through the moved Manager package.
The Product Projection implementation is physically Controller-owned at
`controller/storage/src/plasma_web/catalog_product_projection/__init__.py`.
The existing import name is retained via an explicit setuptools child mapping
under the native `plasma_web` namespace (no parent initializer or duplicate
module). Source-only callers include both checkout roots; staged Wheel and
Manager ZIPAPP compose the logical package paths. The PPU ZIPAPP denies both
the retired flat Projection module and the relocated package. LOC v4 resolves
the same logical Python module across the move. The SQLite Selector is also
physically Controller-owned at `controller/storage/src/plasma_web/catalog_sqlite_selector/__init__.py`, retaining
its original import identity and read-only revision/qualification semantics.
The Catalog repository implementation is now at
`controller/storage/src/plasma_web/catalog_sqlite_repository/__init__.py`. The original
`python -m plasma_web.catalog_sqlite_repository` entrypoint is retained through
its package-local `__main__.py`; no duplicate implementation or old-path shim.
Product Mock remains a
shared product capability, not a Demo-only tool: `SiteManager` imports
`plasma_interfaces.mock`, Server uses `plasma_core.mock_image_store`, and
Gateway/Manager import runtime settings. Their physical ownership migration
is not completed by the Projection move. No schema or execution behavior
change is authorized; actual candidate CI and artifact evidence are required.

### RAO-5A — Local Mock acceptance ownership

Mock CD and Mock Browser continue to exercise the candidate on isolated local
processes. The packaged Manager Selector and offline Controller release
checks remain in their existing workflows. Retired public-service checks do
not gate repository acceptance.

### RAO-5A — Product Mock dependency closure

The installed Product Mock is not the Demo acceptance harness. Current source
inspection establishes these dependency edges:

- `site_manager.py` imports `plasma_interfaces.mock`, which imports Mock Flash,
  image store, profile and profile IO from `plasma_core`.
- `runtime_server.py` imports `mock_resources.install_bootstrap_asset_set` for
  Mock startup; this preserves Active Set and Job Binding admission.
- `gateway.py` imports `shared_image_mock_provider` and `mock_runtime_settings`;
  the provider uses the same runtime settings controller. These are product
  Gateway dependencies, not only browser Demo helpers.
- `mock_ppu.py` is the installed launcher and `mock_fleet_role.py` imports its
  provisioning/command contract; the launcher invokes the shared-role module.
  The local acceptance harness consumes this product launcher.

The existing PPU zipapp and Controller staging contain the eleven current Mock
modules, whereas the Demo harness and deployment scripts are not PPU payload
members. The existing artifact regression now checks these boundaries; CI path
regression retains coverage for representative shared Mock sources. This is a
current shipment compatibility assertion, not a permanent requirement to ship
all eleven modules in every future product. Any future removal or relocation
must replace the assertion with actual role-specific artifact and import
closure evidence, preserve the installed launcher, and coordinate with the
PERF-03R changes to SiteManager/Gateway/Server. The first shared Product Mock
implementation, `plasma_web.mock_runtime_settings`, is physically located at
`software/mock/src/plasma_web/mock_runtime_settings/__init__.py`. The existing setuptools child mapping is the physical source
authority; PPU packaging explicitly admits the shared package, not Controller
Catalog packages. The exact-input inventory uses the PPU packaging resolver,
so the same committed bytes enter the PPU ZIPAPP and Controller Wheel. No
duplicate implementation, old-path shim, or CBO policy/algorithm change.
The configured and shared-image Mock Providers use the same shared source
root, retaining their installed import names and product membership. The
activation utility recognizes both historical and relocated archive layouts.
The four Core Mock implementations use the same shared source root. Unlike
plasma_web, the regular plasma_core parent retains its public exports and uses
standard pkgutil.extend_path to compose explicit checkout roots. The product
Wheel and PPU ZIPAPP flatten the mapped children beneath that same parent.
No retired source module or import forwarding shim is retained. The Interface
and three Server Mock implementations now use the same shared source root;
the regular Interface and Server parents preserve their public exports.
The existing Mock PPU and shared fleet role module CLI commands retain their
entry points through package-local __main__.py files. All eleven inventoried
implementations are physically relocated; actual acceptance remains required.

### RAO-5A — Controller LOC measurement across source moves

The existing `tools/diagnostics/controller-source-loc.py` inventory now reports method
version 2: classify historical `software/web` and current `controller/web`
paths equivalently, count relocated BFF, integration and Demo deployment tests,
and recognize old/new packaging and installer roots. Read each original Git
blob at its own revision; never substitute current source for historical source.
A synthetic parity regression verifies an unchanged logical source set has zero
LOC delta across moves. Real code edits and retained external wrappers still
count. Previously reported method-v1 measurements are historical evidence and
are not overwritten; compare only like-for-like method-v2 results. RAO-5A.2 introduces method v3
with the Manager source root and duplicate module detection. It reads
old and new paths from their original immutable revisions and compares them
under the same method; historical method-v2 results remain unchanged.

### CBO-1B single PPU producer

The existing Z2 PS workflow owns the union of the former automatic PPU and Z2 inputs. Its original Z2 paths retain Kit scope; the marked PPU-only additions select acceptance without unnecessary Python/Engine/Kit jobs. Unknown diff identity and manual Z2 dispatch select the full Kit. The existing PPU release workflow is reusable/manual only; standalone dispatch remains explicit. The PPU producer builds and qualifies once, then publishes immutable same-run bytes. ARMv7, Network Phase 1/2 and the Kit use those bytes (tests may still create isolated packager fixtures). The Kit verifies exact source SHA, producer identity and digest. No deployment, new Root authority, or cross-run cache follows from a CI PASS.

### CBO-1C — exact-input component cache (PPU candidate)

The engineering-only component helper derives the PPU input identity from the
existing package and Catalog-only exclusion inventory, canonical Bootstrap
closure, actual PyYAML files/license, recipe and build host toolchain. It checks
copied repository bytes against the checkout rather than using Git SHA as the
cache key. The cached object is the Runtime payload, not a release archive;
the existing single producer creates a fresh Release Identity v2 and all
same-run consumers continue to verify its exact archive digest.

Use the existing Actions immutable artifacts as a bounded cross-run cache:
only the existing PPU producer may publish after its acceptance, on trusted
main, first run attempt. Restore looks up an exact input key and independently
validates the producing repository, workflow, completed successful main run,
ancestor source, artifact ID and GitHub-provided ZIP digest before opening the
sealed TAR. Missing or expired eligible artifacts are misses; malformed or
inconsistent trusted artifacts fail closed. Every restore runs the canonical
Runtime verifier; the normal current-release tests, QEMU and kit qualification
remain mandatory. The receipt retains the original source SHA, run and digest,
and is separate engineering evidence, not a new deployed format. The PR
cold/warm fixture does not publish a trusted cache. The first trusted main
candidate must still complete its run before reuse. No cross-platform reuse,
manual device operations, new publishing authority or change to Root policy.

The independent ICPN SQLite workflow can use the same exact-key transport for
an immutable schema-v5 product snapshot. Its conservative input inventory
reuses the publisher's committed data/evidence export and all Python package
sources. Existing Catalog tests still run before candidate publication. The
snapshot verifier reads the artifact against its trusted revision and never
updates a Manager database. Controller consumer integration and the
Wheelhouse, Console and PL contracts remain in progress.

### CBO-1D — owner-approved CI deduplication (follow-on to CBO-1C)

Merge approval remains the second and final owner gate. A successful merge
closes the PR; post-merge publication is not a new approval or completion gate.
PR acceptance is the authoritative validation path. For an already accepted
merge tree, do not repeat identical build/test work on branch push and main
push. Evidence reuse is conditional on the exact tested checkout/tree,
workflow and input identities, successful required jobs, trusted producer,
and immutable artifact digests. Preserve manual, scheduled, hardware and
explicit research workflows and validation that has no equivalent PR
evidence. Branch pushes without a PR require a deliberate routing decision;
do not silently disable uncovered validation.

Observed duplicate example: PR #1632's tested merge tree and actual main
merge share tree d725fe3ad7a3ca8d63e0116a836789e642fa7925; both executed
seven workflows successfully. The post-merge runs also have main-only
archive/cache responsibilities. CBO-1D must separate those responsibilities
from repeated validation and integrate CBO-1C's trusted artifact promotion.
A PR artifact does not become trusted merely by being named main: promotion
must bind the actual merged PR and validated source tree, verify original
producer run/job/attempt/artifact identities, and execute only the existing
authorized publisher. Preserve original producer provenance and current
Release Identity; if identity depends on the commit SHA, repack or perform
the affected necessary check rather than falsely relabeling an old artifact.

Work remaining: inventory all workflow event/branch/path routes and distinguish
pure validation, mixed validation/publication, manual and unique jobs;
remove duplicate entrypoints only where coverage is proven; integrate
publication/archives with CBO-1C and validate merge-tree match/mismatch,
missing evidence, direct-main changes and untrusted artifacts. No third Gate,
deployment or physical operations. This is an approved follow-on scope, not a
claim that duplicate triggers have already been removed.

#### CBO-1D candidate — first validation-only cohort

The initial cohort is Mock CD, Mock Browser and Web validation. Keep their
existing PR, branch and manual routes; on main push only, check whether the
push is one actual two-parent PR merge, with the same first parent as the push
before SHA. Match the merged same-repository PR, successful first-attempt
workflow and named jobs, exact workflow blob and synthetic checkout tree and
parents. A small per-job immutable JSON receipt is bound to GitHub's artifact
digest and successful upload step; its original run/job/artifact identities
remain visible in the main summary. No downloaded executable is run.
The event's PR base SHA is only a snapshot: the receipt records the actual
first Git parent, accepted when it equals the snapshot or provably descends
from it on main. A job that cannot produce a receipt emits a warning.
Missing, expired, unavailable or mismatched evidence is a MISS and runs
the existing checks. This is historical exact-source validation, not a claim
that external toolchains or dependencies have just been requalified. Manual
dispatch and non-main pushes retain their original behavior. No production
component promotion or archive changes in this cohort. Mixed validation and
publication are addressed separately below.

Catalog promotion candidate: a successful PR cold build may upload its sealed
snapshot and original receipt under a non-trusted candidate name. A main push
can skip the ICPN pytest suite only after the same exact-tree validation proof,
matching Catalog input/toolchain key, successful candidate upload and immutable
artifact digest, canonical snapshot verification, and successful preparation of
the original payload and a distinct main promotion receipt. Main publishes via
the existing Catalog workflow; future restores still require a successful
trusted-main publisher and its digest and check the original source/run identity.
Missing or invalid candidates run the original tests/build. No PR receives
publication authority; no snapshot is activated in Manager. Controller input locks and wheelhouses plus PPU runtime components now use
the same candidate/promoted envelope contract with an explicit per-component
producer workflow, job and upload step. Existing main-only publishers keep
the original candidate TAR and receipt; a separate promotion receipt binds
the accepted PR and current publisher. Controller offline installation and
Manager smoke remain mandatory. PPU release/installer/PS kit are still
repacked for the actual main SHA and undergo archive-bound verification and
ARMv7 acceptance; no relabeling or direct promotion of PR release archives.

Mock Browser is deliberately not deduplicated on main while the #1634
post-merge incident (run 47247113602, job 144753083385) remains unresolved:
The original Playwright trace (artifact 15795026494, SHA256
b47b4a43152ef58792250e4f6e0d5f332a580bbe3e49b341c685268a623296e5)
proves that the first Batch contained Sites 1/2 and passed both. Fleet at
6425 ms still reported Site 2 running. The second POST at 8495 ms carried
only Site 1; Fleet did not report Site 2 idle until 9454 ms. The EMode
selection was filtered by current programmability, silently shrinking
the requested Target Set. Preserve operator selection, block Start until
every chosen Site is ready, allow explicit deselection, and regress stale
Fleet between two Batches. Do not extend assertion timeouts or hide the
incident. Preserve original full browser verification.
PS general pytest and PPU packaging-source regressions may reuse only the
verified exact-tree job result; this does not suppress their current-main
publisher or archive-specific verification. Hosted image identity is part of
the validation receipt. Mixed Python jobs also bind interpreter and installed
distribution RECORD fingerprints; environment changes are a MISS for test reuse.
The Python PS source job therefore installs the exact versions in
`software/python/ci-constraints.txt`, including the build backend. Refresh
those pins in a dedicated PR; do not exclude a package from the fingerprint.
For Controller/PPU component-only promotion, the hosted image must match and
the canonical component key verifies actual target, recipe, dependency lock
and toolchain inputs independently of later test-only package installation.
Catalog promotion also skips pytest and therefore retains full environment
equality. Component-only evidence cannot authorize source-test skipping.
If installed distribution RECORD metadata is missing in a Controller/PPU
job, emit an explicitly restricted component-only receipt (same hosted
image, exact successful PR job and original candidate provenance still
required), not a fabricated full environment fingerprint. On main, source
tests continue to run without full equality. The Catalog requires complete
environment evidence and does not use this fallback.

The complete routing inventory is emitted by the existing Repository
Contracts job using the existing Engineering Safety static trigger parser.
Every checked-in workflow receives a disposition; unreviewed or ambiguous
routes are retained, not silently disabled. The raw event routing blocks
preserve branch/path/type filters for later review.

Baseline #1634 actual main push 4fe522e4d911: ten workflows, 3106 non-skipped
job-seconds (51.77 aggregate runner-minutes, including 185 seconds of failed
Mock Browser and 46 seconds of SWPC archive jobs). Measured duplicate-heavy
steps: PS pytest 449 seconds, ICPN pytest 595, Web E2E 758, Web source/SSR 7,
Mock CD full-stack 36. Combined 1845 seconds is a conditional gross upper
bound for these measured steps only, not realized savings or elapsed CI time;
promotion/verification overhead and MISS paths remain. Main-only publication,
archive-bound checks, manual dispatch, protected workflows, unique routing,
and historical failures remain live where equivalent evidence is unavailable.

Catalog consumer: the existing manual Control Station Linux packaging job
can resolve a verified exact-input snapshot before entering its isolated
loopback namespace, then supply the artifact and revision to the canonical
runtime packager. On miss it retains canonical publication. macOS/Windows
and SWPC live preparation are unchanged; no cross-platform cache
compatibility or live deployment claim. The ICPN workflow also exercises
local cold-to-warm restore of actual product snapshot bytes on a miss.

Controller C04 input locking: the existing wheelhouse producer now offers
an explicit connected resolve-inputs operation. It resolves runtime and
build-backend binary wheels into separate exact-hash locks before the
application build. The optional locked build creates a temporary isolated
builder, installs the locked backend without an index, builds the
application from clean staging without dependency resolution/build
isolation, then assembles the unchanged offline wheelhouse format and
verifies dependency bytes. Existing build callers remain compatible.
Python PS CI uses this path and retains its network-denied installation
and Manager smoke. This is a pre-build lock for a resolved candidate, not
yet a persistent cross-run dependency lock or C05 cache: an index
resolution still occurs for each candidate until qualified input reuse
is implemented. No dependency version or hash was invented.

C04 regression correction: setuptools may contain nested vendored distribution
metadata. The canonical wheel lock/license parser must select exactly one
top-level distribution METADATA and continue rejecting ambiguous roots.
The CI scope contract includes the new pre-build resolution step.

C05 candidate extends the same qualified immutable artifact transport to
two Controller components on hosted Linux x86_64: resolved binary
runtime/backend inputs and the complete application wheelhouse. The former
uses the recipe, platform, Python/pip and effective resolver configuration
identity; it deliberately freezes the accepted resolved inputs for the
artifact retention window (30 days) rather than silently selecting the
latest index versions for unrelated commits. Expiry or input identity
change invokes canonical connected resolution. The latter additionally
binds the actual resolved lock digests and application source closure.
Both cache candidates are verified by the canonical wheelhouse tool;
the full wheelhouse must match the resolved runtime lock exactly.
Existing OS-network-denied install and Manager ASGI smoke remain
mandatory on hits and misses. Main publication follows the complete
existing Python PS job and isolated cold/warm byte equality. No PR
publishes a trusted cache, and no live main hit is claimed. Other
platforms and local deployment publishers retain their original path.
The explicit dependency-refresh and CBO-1D promotion policy remain
follow-on work; no perpetual freshness claim.

C06 candidate: product standalone Console cache (Linux x86_64 only) uses
the existing manual Controller packaging workflow, not the Cloudflare/Worker
or Demo build. It binds committed Web source/lockfile, product manifest,
recipe, Node/npm, host ABI, and a fixed isolated build profile. A miss
builds the actual checkout in a disposable detached local clone, with a
restricted environment and the canonical npm ci / build:product commands.
The optional product build profile records the genuine embedded Console
build identity in the validated payload; its receipt must agree with the
original producer SHA. A hit preserves those exact bytes and the original
Console build ID, while the containing Controller Release Identity v2
continues to use the current release source. The Console tooltip labels
the original ID as Console Build ID rather than implying that it is the
current Controller release ID. No bundle rewriting. The same existing
runtime packaging and offline smoke run on a hit or miss. Other platforms,
SWPC and Worker builds keep their existing behavior. Actual
manual packaging cold/warm, size bounds and toolchain qualification
remain to be observed; the source test alone is not runtime acceptance.

C08 host-only PL contract: the current generic Path 2 Vivado build passes
PLASMA_SOURCE_SHA into Tcl. In particular z2-swd-independent verify_hwh.py
requires the hardware-visible BUILD_ID derived from the original SHA and
pairs the BIN/manifest Image ID with that SHA. Therefore source-independent
PL closure equality is not sufficient for a cross-commit build bypass.
The read-only inventory derives a conservative full PL closure using the
existing authenticate_host_inputs and project contract, binds the reviewed
driver, board repository and independently observed full toolchain identity,
and includes source SHA in the actual build key. Candidate inspection checks
matching identities, original receipt, BIT/HWH/report and log digests and
the existing paired-image verifier. Results are review-required or rebuild,
not trusted publication or Root admission. The hosted tests are synthetic
contract fixtures, not synthesis/timing/HIL evidence. No automatic Vivado
cache bypass, producer trust promotion, build dispatch, or FPGA load is
introduced. Until exact source-bound hardware identity and actual trusted
host toolchain/producer evidence allow reuse, retain canonical run_generic.

C06/C07 acceptance entrypoint: retain explicit full platform Controller
runtime packaging and use the existing workflow for Linux-only PR
qualification of changes to the narrowly enumerated packaging recipes
and component helper. No main push trigger or new workflow; ordinary
Web, Manager and ICPN source/data changes do not trigger this packaging
matrix. On Console cold miss the real sealed payload is restored, compared
byte for byte, and used for the existing offline smoke and clean-extract
Controller release acceptance. Linux Controller packaging also consumes
the existing verified C05 dependency/complete-wheelhouse artifacts or
uses the canonical locked build on a miss. The Catalog consumer uses a
trusted HIT or an isolated canonical publisher/restore fixture on MISS,
then supplies the actual snapshot/revision pair to the current release
assembler. Only the designated component producers may publish trusted
cache artifacts; the secondary packaging consumer and PR cannot do so.
Manual macOS/Windows acceptance, SWPC live deployment, actual
trusted-main HIT and future CBO-1D publication promotion remain separate.

### RAO M2 — PS source roots, relocated tools and D01–D12 shadow projection

M2-01 (#1699) moves PS-only control-plane sources to `ps/{bootstrap,runtime,root,providers,utilities/install}`. The installed layout, the Z2 PS kit and the factory bundle keep their flat `$root/scripts/<name>` destinations. Every source consumer (packager, PPU component cache, ownership validator, CI domain contract) resolves an installed name through the one resolver, `ps/bootstrap/ppu-bootstrap-installer.py::control_plane_source()`. Because the component cache keys on committed paths, the first run after merge is a one-time MISS (correct invalidation). Workflows trigger on `ps/**`. Identity-bound and Host-shared sources stay in `scripts/` by Decision Register entries M2-DR-04 and M2-DR-05.

M2-04/05/06 (#1697) move build, CI, Catalog, qualification and diagnostic tools to `tools/` and `catalog/tools/`. Workflow triggers and route regexes follow them. Path-triggered host-only jobs that only set `PYTHONPATH=software/python` also need `software/mock/src` after the M1 Mock move; without it they fail on `main` 0b1101fd2 once triggered.

M2-02 (#1701, M2-DR-01) moves PL platform configuration to `pl/7010/constraints/` and `pl/7020/constraints/`. `pl-site-pin-mux` triggers on both platform directories. `pl-swd-independent-v5` and `opp-common-host-only` trigger on `pl/7020/constraints/z2-swd-independent.xdc`. `pl-z2-swd-gpio` already covers `pl/**`. The `repository-contracts` component-ownership job also runs on platform changes and rejects the retired `pl/constraints/` root. All PL platform paths project to D09.

M2-07 updates the CBO-1E shadow classifier to the M1+M2 layout and adds a per-path D01–D12 projection ([CBO-1E change ownership](../development/cbo-1e-e02-change-ownership.md#rao-m2-07-layout-update-and-d01d12-projection)). It remains Shadow Mode: no job is selected, skipped or suppressed by the projection, and savings remain NOT_VERIFIED.

RAO/CBO closed on 2026-12-09: #1653, #1697, #1699, #1701 and #1700 are merged. CBO-1E stays in Shadow Mode: there is no active CI suppression, and actual savings are NOT_VERIFIED (Owner accepted). The full-validation fallback and the workflow archive audit remain the routing baseline for routine maintenance.

### CBO Active Mode rollout (AM-01 through AM-04, unmerged)

The CBO-AM series is staged in PRs #1744, #1746, #1747 and #1748.
The historical CBO-1E report remains a read-only impact diagnostic. It does
not control jobs. Active reuse is limited to explicit jobs in
`.github/cbo-impact-graph.json` and the existing
`tools/ci/merged-validation-evidence.py` verifier. A prior successful
same-repository, same-PR job must have executed its actual test step and
published a digest-checked receipt for the exact tested tree. The current
workflow blob, runner identity and permitted tree delta are checked before
reuse. Missing or invalid proof runs the original test. Web and Mock CD permit
the reviewed `AGENTS.md` content-only delta; Python PS and PPU packaging
require identical trees because Python tests read `AGENTS.md`. Mock Browser
live verification, Z2 kit, Engine, ABI, FPGA/PL and release acceptance stay
active under their existing triggers.

The ICPN Catalog workflow retains canonical manifest/runtime integrity,
shared evidence and admission contracts, source acquisition checks and the
continuous ST policy boundaries. Historical STM32 transaction replay steps
and 55 one-time research test files were removed after reviewing 57 candidates;
two modules with current safety contracts remain. The duplicate
current-validation workflow was retired. The
Catalog family-delta planner still owns scoped Research and Product pytest
execution and the ST-only Catalog policy steps, with unknown/shared inputs
reverting to full coverage. Product
Catalog publication and Controller/PPU package validation remain separate
from a source-only ICPN addition. These PRs do not change product code,
Product Data, deployment or hardware execution. Final Gate 2 readiness is
assessed for each exact HEAD after its predecessors merge into Main.


### AM03 test retirement evidence mapping (57 reviewed files)

The original AM03 candidate deleted 57 files. Final disposition retains two shared safety test modules and retires 55 historical transaction modules. Historical Git commits retain those source and evidence bytes; current CI does not claim to re-execute old acquisitions.

| Code | Replacement coverage or retirement basis |
| --- | --- |
| F1 | STM32F1 one-time acquisition/retained-packet transaction. Current `validate_stm32f1_commercial_icpn.py`, `test_device_catalog_evidence_framework.py` (digest tamper and forbidden admission claim), and Production manifest validation remain; the historical packet replay has no current execution consumer. |
| F2 | STM32F2 bounded historical transaction. Current `test_stm32f2_phase4_3c_policy.py` retains unknown code, unapproved base, mapping and digest rejection; retained `test_stm32f2_phase4_3g_admission.py` retains writer idempotence and drift rejection. |
| F4 | STM32F4 one-time batch materialization replay. Continuous ST policy checks, Production manifest/runtime validation and Product exact full-record parity remain; phase-specific immutable prestate replay has no current execution consumer. |
| KEEP | Shared active helper safety is retained: STM32F2 writer tests and STM32F4 `admitted_after_phase42` ordering, unrelated-evidence and invalid-cutoff tests run in `device-catalog-validation.yml` on ST or unknown/shared deltas. |

| Reviewed file under `data/device-catalog/research/` | Disposition | Basis |
| --- | --- | --- |
| `test_stm32f1_acquisition_pilot.py` | RETIRE | F1 |
| `test_stm32f1_retained_evidence.py` | RETIRE | F1 |
| `test_stm32f2_phase4_3b_discovery.py` | RETIRE | F2 |
| `test_stm32f2_phase4_3b_retained_evidence.py` | RETIRE | F2 |
| `test_stm32f2_phase4_3d_admission.py` | RETIRE | F2 |
| `test_stm32f2_phase4_3e_discovery.py` | RETIRE | F2 |
| `test_stm32f2_phase4_3f_policy.py` | RETIRE | F2 |
| `test_stm32f2_phase4_3g_admission.py` | RETAIN | KEEP |
| `test_stm32f2_phase4_3h_discovery.py` | RETIRE | F2 |
| `test_stm32f4_historical_replay.py` | RETAIN | KEEP |
| `test_stm32f4_phase3_1_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase3_3_scaleout.py` | RETIRE | F4 |
| `test_stm32f4_phase3_3_scaleout_batch2.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_f446.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_f446_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch10.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch10_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch11.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch11_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch2.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch2_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch3.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch3_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch4.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch4_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch5.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch5_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch6.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch6_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch7.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch7_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch8.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch8_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch9.py` | RETIRE | F4 |
| `test_stm32f4_phase4_0_foundation_batch9_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_1_rt_admission_batch2_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_1_rt_admission_batch3_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_1_rt_admission_batch4_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_2aa_nh_tfbga216_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_2ac_f410_x8_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_2ae_f410_rx_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_2ag_ah_ufbga169_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_2ai_ay_wlcsp168_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_2b_f410cb_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_2f_f412re_rg_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_2i_f405o_f415og_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_2k_f407_f417_i_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_2l_f427_f429_i_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_2m_f437_f439_i_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_2n_f469_f479_i_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_2p_vh_admission_batch1_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_2q_vh_admission_batch2_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_2t_f410tb_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_2u_h_admission_batch1_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_2v_h_admission_batch2_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_2x_my_wlcsp81_post_admission.py` | RETIRE | F4 |
| `test_stm32f4_phase4_2z_nh_tfbga216_post_admission.py` | RETIRE | F4 |

### AM04 executable Git-delta routing sample

A disposable Git repository committed each path separately; each row below was computed from its actual base/head `git diff --no-renames --name-only` and current `pull_request.paths` in ten representative workflows. This is Level B trigger selection, not a Hosted CI PASS or proof of every dynamic test dependency. FPGA workflows add `pl-site-pin-mux.yml` and `pl-z2-swd-gpio.yml` for the listed PL constraint. CTD self-test independently covers qualification local/shared and deleted inputs.

| Scenario | Triggered representative workflows | Negative selection / limit |
| --- | --- | --- |
| ICPN-data | `python-icpn-sqlite.yml`, `repository-contracts.yml`, `device-catalog-validation.yml`, `device-catalog-stm32-family-validation.yml` | Python PS, Mock Browser and Z2 release absent |
| Qualification-local | `python-icpn-sqlite.yml`, `repository-contracts.yml`, `device-catalog-validation.yml` | Python PS and Mock Browser absent |
| Qualification-shared | `python-icpn-sqlite.yml` | Python PS and Mock Browser absent; ICPN planner full fallback |
| Web-only | `web-tests.yml`, `mock-cd.yml`, `mock-cd-browser.yml`, `repository-contracts.yml` | Python PS absent |
| Manager-only | `python-tests.yml`, `python-batch-stress.yml`, `mock-cd.yml`, `mock-cd-browser.yml`, `repository-contracts.yml` | Catalog research absent |
| PS-only | `python-tests.yml`, `repository-contracts.yml`, `z2-ps-release.yml` | Catalog research and Mock Browser absent |
| PL-only | `repository-contracts.yml` | Catalog research absent; PL-specific workflows separately routed |
| Mock-only | `mock-cd.yml`, `mock-cd-browser.yml`, `repository-contracts.yml` | Python PS and Catalog research absent |
| Mock-test-only | `mock-cd.yml`, `repository-contracts.yml` | Python PS absent |
| Browser-test-only | `mock-cd-browser.yml`, `repository-contracts.yml` | Python PS absent |
| CI-test-only | `repository-contracts.yml` | Python PS absent |
| Documentation-only | `repository-contracts.yml` | Python PS, Mock and Z2 release absent |
| Verifier-only | `python-tests.yml`, `python-icpn-sqlite.yml`, `web-tests.yml`, `mock-cd.yml`, `mock-cd-browser.yml`, `repository-contracts.yml`, `z2-ps-release.yml` | Triggers genuine verifier consumers; Python product job skips only exact verifier-only delta |
| Shared-interface | `python-tests.yml`, `python-icpn-sqlite.yml`, `mock-cd.yml`, `mock-cd-browser.yml`, `repository-contracts.yml` | Python PS, ICPN and Mock consumers retained |
| Unknown | None | No automatic workflow in reviewed set; global unknown coverage is NOT_VERIFIED. Extending the existing classifier to every path currently yields 1,176 false UNKNOWN results among 6,033 tracked paths, so this needs a bounded ownership correction before active fallback can be asserted. |

The same local collection checked executable test ownership: the Browser
workflow selects four retained `test_mock_cd_browser_contract.py` tests after
five redundant source assertions were removed; Mock CD selects three
`test_mock_cd_contract.py` tests; Repository Contracts selects five
`test_workflow_rationalization.py` tests on CI-boundary deltas. The Python
General suite selects none of those twelve tests. The Catalog workflow runs
the retained STM32F2 writer safety nodes and all four STM32F4 helper safety
nodes on ST or unknown/shared deltas. Hosted AM03 Catalog validation passed
on measured HEAD `17a91f9223879b9a71c0842759177e0d96a5bb1d` (run 48748103072).
The local Git-delta sample proves trigger selection only. Full hosted positive
and negative execution for every scenario, deletion/rename, and genuine new
unknown dependency remains NOT_VERIFIED; this is a final acceptance gap.

| Additional acceptance case | Observed evidence | Remaining limit |
| --- | --- | --- |
| Qualification local/shared | `catalog-family-delta.py self-test` reports `DQ_MANIFEST_DEPENDENCY_ROUTING_PASS` and `CTD_REVIEWED_SCOPE_EXECUTION_GUARD_PASS`; synthetic Git deltas above select ICPN validation and exclude Python General / Mock Browser. | Per-case Hosted CI selection NOT_VERIFIED. |
| Deleted dependency | The CTD self-test reports `CIDA_FAMILY_EVIDENCE_GIT_DELTA_PASS` with one deleted F7 input and six shared cases. | Rename case and all-Workflow Hosted selection NOT_VERIFIED. |
| Same-tree cross-HEAD reuse | Historical AM01 Web run 48680295955 and Mock CD run 48732420564 verified original receipts under matching tree and runner conditions; AM02 PPU packaging run 48706626144 verified reuse. | Historical functional evidence, not current exact-HEAD proof. |
| Runner/artifact mismatch | Historical runner-image mismatch caused Mock CD reuse MISS followed by actual full-stack execution; verifier self-test rejects absent distribution RECORD for Python proof. | A new hosted mismatch at current HEAD NOT_RUN; fail-closed behavior is covered by accepted historical evidence and current verifier self-test. |

### CBO observed CI measurements

The measurements below use GitHub Actions run and job timestamps for each
listed PR HEAD. Runner seconds sum completed non-skipped job intervals;
queue seconds sum job creation-to-start intervals; wall time is the longest
workflow creation-to-update interval. AM01 before/after changed both the Git
tree and workflow set, so these are observed comparisons, not a controlled
causal benchmark. The initial AM01 failure made the former result unusable as
a passing baseline.

| AM01 HEAD | Workflows | Jobs executed / total | Runner seconds | Queue seconds | Longest workflow wall seconds | Result |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `858899cedc00d1c800de89f9d3f620f7cdf9f7e9` | 9 | 26 / 32 | 3,017 | 54 | 898 | Python PS FAIL, run 48732889991 |
| `f5f141dccb27cbc25824402890ff02cf85a4aadf` | 9 | 25 / 29 | 3,252 | 47 | 886 | All 9 workflows PASS |

| AM02 HEAD | Workflows | Jobs executed / total | Runner seconds | Queue seconds | Longest workflow wall seconds | Result |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `2e03f7a2b64d2f2f61b29e722024cc163c19c112` | 9 | 28 / 33 | 3,116 | 1,639 | 887 | Mock CD FAIL, run 48709764543 |
| `e14cb71242c148b18815ab3ffc3a187110c057b3` | 11 | 31 / 38 | 3,694 | 678 | 1,143 | All 11 workflows PASS |

AM02's synchronized tree activates additional applicable workflows; its
observed runner sum increased by 578 s. The Mock CD Render readiness failure
is resolved at the new HEAD (run 48746001743). The before/after queue values
vary substantially and do not isolate a routing or reuse effect.

The older AM03 HEAD `0e07c8a751f7f7b27b9df41086e621a3c0a8fa46` ran
14 workflows and 34 of 40 jobs, consumed 3,357 runner seconds and 2,693
summed queue seconds, and had a longest workflow wall time of 1,026 seconds;
Mock CD failed (run 48709774971). These are the observed baseline for the
new AM03 exact-HEAD run, not a controlled efficiency benchmark.

The measured AM03 HEAD `17a91f9223879b9a71c0842759177e0d96a5bb1d` ran 15
workflows and 37 of 42 jobs, consumed 3,555 runner seconds and 75 summed
queue seconds, and had a longest workflow wall time of 933 seconds. All 15
workflows passed, including Web E2E run 48748103022. The observed runner sum
rose by 198 seconds despite 55 retired test files and removal of the duplicate
Catalog workflow. The test files were not all active CI invocations, so their
deletion is a maintenance reduction, not a measured runner-time saving. Queue
and wall changes are observed only; Git tree, job selection and scheduling
differ between runs. No strict causal CI saving is VERIFIED.

An AM04 push of HEAD `3b6271dde47c019117489db18cba3a5d9370bcec`
exposed duplicate Web validation: branch-push run 48750751761 and PR run
48750762165 tested the same PR HEAD. AM03 therefore changed the existing Web
workflow's automatic push branch filter from all branches to `main`, while
retaining its PR trigger and adding a repository guard. AM03 HEAD
`988aec2ee6e8aac98d6e0e5712e2d60b647e9e14` has one PR Web run and no
branch-push Web run. This removes one unnecessary Web workflow invocation for
a branch push that also updates an open PR. The observed duplicate push run
executed `scope` for 10 s and `test` for 42 s (52 runner seconds); its E2E and
integration-source jobs were skipped. This is an observed redundant cost at
that HEAD, not a controlled before/after saving for the final stack.

At AM03's final trigger-corrected HEAD
`988aec2ee6e8aac98d6e0e5712e2d60b647e9e14`, all 15 PR workflow runs
passed. They executed 37 of 42 jobs, consumed 3,717 runner seconds and 182
summed queue seconds, with a longest workflow wall time of 910 seconds. The
single Web run 48751619633 was a PR event; no branch-push Web run was emitted
for that HEAD. These totals are observed under a different Git tree and
runner schedule from the preceding AM03 run.

The original AM04 HEAD `11796211ff59e447708a7fc7583ea3c9c1c6449b`
ran 14 workflows and 35 of 40 jobs, consumed 3,074 runner seconds and 4,859
summed queue seconds, with longest workflow wall time 1,145 seconds; Mock CD
failed (run 48709786205). The intermediate AM04 HEAD
`3b6271dde47c019117489db18cba3a5d9370bcec` ran 16 workflows and 39 of
46 jobs, consumed 3,800 runner seconds and 72 summed queue seconds, and had a
longest wall time of 959 seconds. All 16 passed, but one was the duplicate
branch-push Web run. The final AM04 HEAD will inherit the AM03 trigger fix;
its own exact-HEAD counts must be reported separately after hosted completion.

Stage-specific file deltas are AM01 11 files (+209/-22), AM02 seven files
(+47/-13), and AM03 69 files (+187/-8013). AM03 modifies 13 files and deletes
56 (55 test modules plus one workflow); it adds no files. The original 57
candidate modules totalled 7,709 LOC; the two retained safety modules total
156 LOC, leaving 7,553 LOC retired. These counts exclude inherited predecessor
commits and main synchronization from each stage.

Python PS pytest changed from 5,115 PASS, 2 FAIL, 16 SKIP, 243 deselected
in 526.14 s to 5,108 PASS, 0 FAIL, 16 SKIP, 252 deselected in 434.53 s.
Nine Mock Browser contract tests moved out of General and passed in the
Browser workflow at that HEAD. A later AM03 cleanup retains four unique
Browser contracts. The observed AM01 runner sum increased by 235 s, so no
overall runner-minute savings are attributed to AM01.

For AM03, the earlier HEAD `0e07c8a751f7f7b27b9df41086e621a3c0a8fa46`
selected 5,117 Python General tests, skipped 16, deselected 243 and finished
pytest in 467.65 s (run 48709774988). Current HEAD
`17a91f9223879b9a71c0842759177e0d96a5bb1d` selected 5,100, skipped 16,
deselected 255 and finished pytest in 483.91 s (run 48748103065). The 17-test
reduction includes nine Mock Browser tests moved in AM01 and eight Mock CD and
CI governance tests moved in AM03; five Browser source assertions were then
retired, leaving four Browser safety contracts. Separate focused tests ran in
their owning workflows. Different trees, runner scheduling and tool conditions
make duration a non-causal observed comparison.

Accepted historical same-tree Web and Mock CD cross-HEAD reuse, PPU packaging
reuse, runner mismatch and actual fallback remain functional evidence for
their tested conditions. Python PS positive reuse is NOT_VERIFIED: the prior
component-only receipt produced a MISS and actual pytest fallback. These
historical runs are not current exact-HEAD CI evidence.
