# PLASMA Catalog Database v1 + Data-only Publication Contract

> **Historical design and investigation only.** The Engineering SQLite writer,
> stage/publish/export and whole-Registry projection described below are retired
> by #1824. Do not run the historical commands. Formal Product v5 is published
> from Git Accepted Results via `control-station-runtime.py publish-catalog`.
> Retain existing Engineering DB/sidecar evidence in place until its custodian
> verifies preservation independently of the Product database.


- **Status:** Gate 1 design contract approved by owner (2026-11-18); Gate 2 is the single PR merge approval. This document is an architectural contract, **not** an implemented or deployed database.
- **Scope:** Canonical Exact ICPN Catalog, IC Selector, engineering qualification, geometry, Provider compatibility and Controller-local overlays. This is a Catalog data-plane change, **not** a change to PPU programming execution, Bundle v3 or FPGA.
- **Normative dependencies:** [ADR-0002](../adr/0002-openocd-software-qualified-catalog-visibility.md), [IC Selector](ic-selector.md), [Unified Bundle-driven Programming](unified-bundle-driven-programming-decision-2026-11-04.md), [OPF Operations](opf-programming-operations-v1.md).
- **Separation requirement:** A Catalog row, an L2 claim, a Job Picker selection and a permitted programming Job are **four different decisions**. None implies the next.

**2026-11-29 owner-approved CQES design amendment (Phase 1):** Section 8 defines the target separation of engineering Evidence from the Product Catalog. It supersedes conflicting evidence-retention/read-time-validation requirements below for the future migrated product; Sections 1–7 otherwise retain their established contract and historical implementation context. Existing deployed behavior and #1576 safety checks remain unchanged until the implementation and migration acceptance in Section 8 are satisfied.

## 1. Architecture boundaries

```text
Manufacturer Research / DFP / Documentary Import / Controller-local editor
                          |
            [Catalog staging + per-record validation]
                          |
             [Immutable published Catalog Revision]
                          |
           Manager CatalogRepository (SQLite v1)
                 |                    |
          IC Selector / Detail    Programming Qualification projection
          (L1/L2/L3)             (evidence + provider/release/profile lock)
                 |                    |
                 +------ Controller / Manager UI -------+
                             selected Bundle v3
                                   |
                       PPU Runtime / Provider / Site
                  (independent installed-asset and safety checks)
```

1. **Manager/Controller owns the Catalog database.** PPU Gateway, Site Worker, FPGA and programming provider must not use an online Catalog query to decide whether an already admitted Job can proceed. Catalog network/database downtime must not invalidate a previously accepted, self-contained and authorized Bundle; PPU still enforces its own immutable asset, Provider, route, lock, voltage, operation and SAFE_OFF gates.
2. **IC Selector remains a shared read-only capability, not an Engineering/Production Mode.** Preserve the existing Manager `GET /api/devices/search` and same-origin `GET /api/manager/devices/search` semantics, stable ranking/pagination and `503 DEVICE_SELECTOR_UNAVAILABLE` when no valid Catalog is available. Research L0 never leaks to customer Selector; customer Selector shows L1–L3; standard Job Picker shows L2/L3. Neither endpoint grants execution rights.
3. **Existing Bundle v3 / OPF execution contract stays canonical.** Controller selects a Provider and Programming Profile and resolves a versioned Bundle; PPU accepts explicit package bytes and its own admission policy. No new PPU Catalog DB, fixed exact-ICPN allowlist, ST-specific public API or live SQL dependency.
4. **Catalog contents do not ship inside product software builds.** An IC identity/qualification update is a data publication, not a Python wheel, FPGA bitstream, PPU image, release bundle or deployment.

## 2. Persistence and logical schema

**Initial storage:** one SQLite database under Manager-owned persistent data root, with foreign keys, transactional revisions, WAL and a tested backup/restore mechanism. SQLite is a deployment decision, **not** the domain model or public API. A future central PostgreSQL Catalog can publish verified revisions to each Controller's SQLite replica without changing Selector or PPU contracts.

Separate logical entities (physical tables may be adjusted after benchmark, but constraints below are binding):

| Logical entity | Core identity | Data and invariant |
|---|---|---|
| `catalog_devices` | `(manufacturer_id, exact_icpn)` UNIQUE | Canonical exact commercial identity, base part, package, grade, normalized fields. Never derive commercial identity from family prefix alone. |
| `evidence_sources` (engineering only in target; see §8) | `source_id + revision` | Authority, document number/revision/URL, acquisition date, per-fact references; raw PDF bytes/hash may honestly be `NOT_ATTESTED`. |
| `evidence_facts` (engineering only in target; see §8) | `fact_id` | Field, value, exact/base/family applicability, source reference, validation status; contradictory sources must fail closed. |
| `memory_geometries` | `geometry_id + revision` | Base/size/start/end/bank/page/erase/write units and applicability; independently versioned and arithmetically validated. |
| `provider_releases` | `provider_id + release_identity` | Version/commit, Driver/Target/algorithm source, operation capabilities; no unverified installed Runtime claim. |
| `programming_profiles` | `profile_id + revision` | Typed configuration and constrained parameters, Provider reference; profile configuration requires schema validation, not a special per-change approval gate. |
| `provider_qualifications` | Exact ICPN + immutable Provider/Profile/Evidence revision | `UNKNOWN/CANDIDATE/BLOCKED/SUPPORTED/UNSUPPORTED`, operation scopes, reason codes, source lineage. Only validated `SUPPORTED` supports L2. |
| `physical_qualifications` | Exact ICPN + configuration/evidence revision | Existing L3 direct-HIL/family-ready authority. Must not be overwritten or downgraded by new L2 rows. |
| `catalog_revisions` | Monotonic revision ID + SHA-256 digest | Immutable published snapshot, source revision parent, schema version, validator version, actor, timestamp, publication outcome. |
| `controller_overlays` | Controller/tenant namespace + Exact ICPN + revision | User-defined/overridden entries and Profiles. Isolated from Open4th canonical authority and other Controllers. |
| `catalog_audit_events` | Event ID | Append-only actor/action/predecessor/result/error/revision audit trail; never silently rewrite published records. |

- Explicit foreign keys and UNIQUE constraints are required for identity, source/geometry/provider references and revision ownership. Stable surrogate IDs are internal; public identity remains `(manufacturer, exact_icpn)`.
- Vendor-specific raw evidence may be retained as JSON for provenance but **cannot create vendor-specific Product tables or endpoints** to bypass canonical admission.
- Geometry/Profile/Qualification changes are **append-only versioned facts** at publication level. No in-place mutation of a published revision; rollback changes the active revision pointer in a new audited transaction, retaining all historical snapshots.
- A resolved Job/Bundle must capture `catalog_revision_id`, `qualification_revision_id`, `profile_revision_id` and Provider/Bundle digests at selection time for audit. Existing Job/Bundle wire contracts are unchanged by Gate 1; any future new receipt fields need independent schema/compatibility review.

## 3. Source authority, levels and customer-owned entries

- Preserve ADR-0002 exactly: L0 = manufacturer Exact ICPN identity; L1 = source-backed programming route; L2 = L1 plus exact-ICPN `SUPPORTED` on a **pinned** Provider; L3 = prior valid physical configuration/family-ready qualification. A Level is the **highest** attained maturity, while an L3 device still satisfies L2-or-higher capability.
- Existing ST baseline is **77 highest-level L3**, which **must remain L3**. When the separate F103 Low-density 12-record qualification is admitted, expected outcome is **12 highest-level L2 + 77 highest-level L3 = 89 L2+**, not 89 L2 and zero L3.
- Official/standard Catalog `SUPPORTED` is derived only from validated documentary Provider evidence for the exact part. Raw manufacturer PDF byte custody is not a universal L2 precondition, but neither a fake digest nor undocumented applicability is allowed.
- Controller-local entries may create Exact ICPN aliases or a customer standard part and select custom Profiles **within that Controller only**. They must be clearly labelled local/unverified relative to official authority; cannot mutate global Catalog, impersonate an Open4th official L2, change another tenant's records or implicitly grant runtime permission.
- A customer-selected Custom Profile/Bundle path may be admitted under the Controller's explicit Engineering/Production policy **separately from the standard official L2/L3 Job Picker**. The underlying PPU operation, safety validation and Provider checks remain identical. No special Engineering-only programming engine.

## 4. Data-only publication: atomic admission pipeline

```text
import / edit / download
  -> staging revision (not public)
  -> schema + source/reference + exact-ICPN uniqueness validation
  -> geometry arithmetic + Provider version and operation applicability
  -> qualification/L0–L3 projection + negative safety invariants
  -> canonical deterministic snapshot hash
  -> BEGIN IMMEDIATE / transactionally seal revision + switch active pointer
  -> COMMIT -> invalidate Manager search cache by revision
  -> audit / observe / optional signed replication to other Controllers
```

**Publication invariants (fail closed):**

1. All changed records resolve valid identities, source/evidence lineage, geometry and Provider/Profile versions. An incomplete new ICPN remains L0/L1 as evidence permits; a `SUPPORTED` claim without exact applicability is rejected, not silently downgraded after publication.
2. Data-only update does not execute a programming command, install a Provider, mutate FPGA, change a security rule or alter PPU active assets. An unknown schema or new unsupported Provider operation is a **code/schema release**, not a data-only change.
3. Never infer L3 from L2. Existing L3/verified evidence must remain intact unless a separately authorized, evidence-backed revocation is issued; a new L2 row cannot downgrade the 77 baseline.
4. Publication is idempotent by revision/content digest. Concurrent writes serialize; readers see either the prior published snapshot or the complete new snapshot. Failed validation/commit leaves the prior revision fully usable.
5. Security: authorized publisher identity, tenant-scoped writes, audit and no untrusted SQL or dynamic evaluation. Snapshots intended for remote import require verified digest and source authority; add signing before supporting cross-organization trust.
6. Search/pagination results are internally consistent for one revision. Cache keys include the active Catalog revision. If a valid last-known-good snapshot exists, a transient upstream sync outage need not disable local search; local integrity corruption fails closed rather than serving partial data.
7. Backup/restore must use a consistent SQLite snapshot (not an unsafe raw copy with active WAL). Recovery validates version, foreign keys, integrity and digest before activating a revision.

**Success of data publication** means validated committed revision and unchanged running software. No GitHub PR or product CI is required for a **data-only** change after the publication engine and schema have been separately qualified.

## 5. CI/CD separation contract

| Change type | Admission/test boundary | Full product CI/CD? |
|---|---|---|
| Add Exact ICPN, documentary evidence or existing-schema Geometry | Transactional row/schema/source/geometry validation | **No** |
| Promote L1→L2 using an existing pinned Provider and supported Profile schema | Exact applicability, version lock, conflict and operation-scope check | **No** |
| Add local Controller ICPN/Profile | Local validation + scoped authorization + audit | **No** |
| Change DB schema, migration, Catalog service or API semantics | Migration forward/rollback, contracts, concurrency, read-path test | Targeted software CI **yes** |
| Change Provider implementation, driver, FPGA, PPU Runtime or unsafe operations | Relevant software/hardware/security integration gates | Product-specific CI **yes** |
| Publish new central revision to Controllers | Digest/authenticity/monotonicity + atomic replica install | Data release only; no PPU rebuild |

- Avoid `reviewed_exact_icpns == 78/90`, `L2 == 77/89` and other global **fixed-count** assertions as general test oracles. Replace with invariant/property tests, an independent recorded reference snapshot for legacy-protection, and explicit before/after data-delta assertions. Fixed numbers may remain in frozen historical fixtures, not in runtime-coupled regression tests.
- GitHub `paths`-filtered workflows can reduce *code PR* CI but cannot solve the architecture problem alone. Once DB data-only publication is implemented, **ordinary Catalog updates must bypass repository software release triggers entirely**.
- CI must still exercise corrupted data, duplicate ICPNs, inconsistent Geometry, mismatched Provider version, unsupported operations, L3 preservation, partial SQLite write/power-loss, rollback, concurrent readers, offline Controller, cross-tenant isolation and authority spoofing.

## 6. Implementation milestones (not approval gates)

**Milestone A — Contract and dependency inventory (PR #1478).**
Freeze boundary and list current seams: `plasma_web/device_catalog.py` (manifest/CSV and process cache), `plasma_web/programming_qualification.py` (provider projections/cache), `catalog_promotion_framework.py`, Manager search and BFF, `data/device-catalog/**`, `data/ic-support/**`, `release/openocd-qualification/**`, `.github/workflows/ic-support-validation.yml`, `.github/workflows/openocd-software-qualification.yml`, Catalog Promotion and cross-repository exact-count tests. Document-only; no runtime behavior change.

**Milestone B — SQLite shadow importer + repository interface.**
Implement `CatalogRepository` abstraction; import current canonical Catalog/Qualification/evidence into a separately versioned SQLite database. Run both legacy and SQLite projections on the same frozen revision, comparing *full exact-ICPN sets, levels, sort/pagination, provider bindings, exclusions and source-lineage hashes*, not just totals. Store remains passive; no UI/Job behavior change.

**Milestone C — Manager read-path switch with rollback.**
Route current Selector API and Qualification projection to the SQLite repository behind a feature flag. Preserve L0 invisibility, L1 not selectable, L2/L3 standard picker, 503 semantics and PPU Catalog-free contract. Verify cold start, offline mode, cache invalidation, concurrency, rollback and equivalence before retiring CSV/JSON runtime readers.

**Milestone D — Data-only revision publisher and Controller overlay.**
Add staging/import, deterministic validators, local edit/create, atomic publish/rollback, audit and namespace isolation. Demonstrate revision publication **without GitHub PR, Python redeploy, PPU image rebuild, or Z2/DUT activity**. Backend code/schema upgrades still use normal targeted CI.

### Milestone D host publisher interface

IC Management uses the existing Manager-owned repository and the same Stage/Publish/Rollback methods. The Console BFF accepts same-origin management writes in managed mode and injects `PLASMA_CATALOG_PUBLISH_TOKEN` from its server environment; Manager requires the matching token and `PLASMA_CATALOG_SQLITE_DB` before any write. The browser cannot supply publisher authority. Provision the token independently to both host services before enabling management. `GET /api/catalog/management` lists local records, evidence and revision/audit history; `GET /search` searches official records with Level and source; `POST /validate` previews a local batch, `POST /local` writes it atomically, `POST /validate-official` previews an official batch, and `POST /stage`, `/publish`, `/rollback` invoke the existing official Publisher. The local overlay is never promoted to official qualification and has no Job admission authority.

The Manager-owned SQLite file is selected with `--db`. For current Product v5
provisioning, seed a new database from the verified Product artifact; do not
run an Engineering Manifest import on a Product database. See
[Git-native Catalog publication](catalog-qualification-decoupling.md#git-native-implementation-layout-and-operator-path).
For the independent Engineering staging operations below, JSON change sets contain
`[{"record": <DeviceCatalogRecord fields>, "qualification": <projection fields>}]`.
The publisher stages against the active digest, checks every exact identity and
source-backed route, then publishes the complete snapshot in one SQLite transaction.
The same database file must be writable only by the trusted Manager/Publisher OS
identity; `--actor` is an audit label, not an authentication secret. Before Stage,
`--acquire-evidence` imports an official Exact source by `manufacturer`, `exact_icpn`,
`kind` (`manufacturer_https` or `locked_production_identity`) and `source_revision`.
The first HTTPS acquisition checks the manufacturer host, TLS URL/redirect scope,
product title, part-number marker and Exact token. A repeated acquisition of the
same authority/reference/revision checks the saved bytes and returns the same
Evidence ID without HTTP. A changed manufacturer source needs a new
`source_revision`; the old Evidence Revision is retained. An L2 evidence file is a
reviewed JSON packet (`schema_version=catalog-l2-reviewed-evidence-v2`) containing
the exact ICPN, exact applicability, source authority/reference, pinned Provider
release/target/driver, Profile/geometry, operation scopes, an `ADMITTED` reviewer
decision, and per-fact document references for identity, route, geometry and
operations. These fields must match the staged row and qualification exactly.
For an Exact ICPN outside the existing Qualification Authority, the packet also
contains `official_exact_source` (either a source-locked Production Exact identity
CSV path/blob or a manufacturer HTTPS product URL and fetched-body SHA-256), its
saved `evidence_id`, and `applicability`
(base device, density, locked ordering authority/blob, Provider source lock,
programming group and versioned geometry ID). The Publisher independently
checks the saved, source-locked CSV blob and exact row at both Stage and Publish,
or checks the saved HTTPS body digest, product title, part-number marker and exact
part token. Neither step performs HTTP. HTTPS redirects outside that product page
are rejected during acquisition. It derives the part's pin/package/flash/temperature
facts from the previously source-locked manufacturer ordering authority; the
packet cannot set those facts by declaration. This is an identity and document
review, **not** a real-device Flash PASS.
The four fact references for a new exact L2 must resolve to the selected locked
Exact identity source or official product URL and exact token, the validated
Provider source lock and target, the locked
datasheet/programming-manual geometry sources, and the qualified programming
group. Arbitrary reviewer prose cannot stand in for those references.

The data-only applicability validator accepts the source-validated OpenOCD
0.12.0 STM32F103 medium-density route and source-locked qualification documents
using the existing Profile schema. The locked route selects a unique
qualification document by its applicability blob and qualification SHA-256,
then verifies Provider, manufacturer Exact identity, Profile, per-base Flash
Geometry, exact qualification row and operation scope against its source locks
and durable Evidence IDs. It does not consult the Python exact-ICPN
qualification list or require that the Profile already occur in the previous
Active Revision. Missing, ambiguous or altered qualification authority fails
closed. A reviewed packet cannot authorize an installed Runtime or a Job.
The first data-only package route is bounded to STM32F103 medium-density
VFQFPN36. Its packet must match the SHA-256 locked package-route authority,
including the geometry source-lock key, and source-locked DS5319 Rev 20 Table 5
SWD pins (PA13/25 and PA14/28). An HTTPS Exact identity must remain on the
official ordering-source host. This is a
fresh applicability review for a package that the earlier non-LQFP
qualification explicitly left outside its scope;
the earlier exclusion is not silently treated as support. Other package routes
remain unqualified by this data-only validator.

**Historical/current v3 implementation (superseded as a target by §8, not removed by this design PR):** The immutable published revision retains the reviewer and per-fact references
alongside the reviewed packet digest, while removing the host-local file path.
Stage copies the reviewed packet into the same durable Evidence store and replaces
its path with `reviewed_evidence_id`; Publish and later reads validate its saved
bytes. The Evidence store is `<catalog.sqlite3>.evidence/sha256/<prefix>/<digest>`;
SQLite schema v3 stores source authority/reference/revision, content digest,
acquisition time, `VERIFIED` status and a relative content location. The content
file is fsynced and atomically renamed before SQLite metadata commits. A crash
between those steps may leave an unreferenced content-addressed file; later
acquisition can reuse it, and operators may remove only files with no metadata
reference after a consistent backup. Missing or altered referenced files fail
closed on Stage, Publish, active reads and rollback to that revision. A rollback
away from a damaged current revision is permitted if its target is intact.
Schema v2 databases upgrade additively on the next Publisher write: revisions,
staging, overlays and audit rows remain intact. Existing v2 snapshots remain
readable for migration; a new publication or rollback target containing legacy
data-only L2 rows must first replace those rows with durable Evidence IDs.
The packet hash attests the reviewed packet bytes, **not** the original PDF bytes;
unavailable original-document custody must not be represented as a PDF digest.
The trusted Publisher OS identity is the admission authority; the reviewer's
name in the packet is an audit claim, not authentication by itself. The Publisher
checks the Provider release/Profile source locks directly, including a valid
Profile absent from the previous Active Revision. A new Provider implementation,
Profile schema or release requires a code/schema change. Ordinary data-only
Stage/Publish writes the Manager SQLite revision outside a GitHub software
release; the Publisher code/schema PR uses focused Catalog CI.

```bash
python3 -m plasma_web.catalog_sqlite_repository --db /manager-data/catalog.sqlite3 --acquire-evidence source-request.json --actor catalog-owner
python3 -m plasma_web.catalog_sqlite_repository --db /manager-data/catalog.sqlite3 --stage-file changes.json --actor catalog-owner
python3 -m plasma_web.catalog_sqlite_repository --db /manager-data/catalog.sqlite3 --publish-stage STAGE_DIGEST --actor catalog-owner
python3 -m plasma_web.catalog_sqlite_repository --db /manager-data/catalog.sqlite3 --rollback PREVIOUS_REVISION --actor catalog-owner
```

Programming Profile v2 Phase 3 adds schema v4 (`programming_profiles`,
`programming_profile_revisions`) for Controller-local execution Profiles: created
additively on the first Profile write, never touched by Stage / Publish / Rollback,
included in `--backup PATH` / `--restore PATH --actor …` (SQLite online backup with
integrity, foreign-key and schema checks). See
[Programming Profile v2](opf-programming-profile-v2-provider-neutral.md).

Controller-local Profiles use `--local-file` with `namespace`, `manufacturer`,
`exact_icpn` and `profile`; they remain in `controller_overlays`, outside the
official Selector. Their payload must have `official=false`,
`execution_authorized=false` and cannot claim L2/L3. The Controller's own
authorization and Job policy remain separate. The publisher does not call PPU,
Provider, FPGA or Job execution code. No PR #1147 candidate is published by this
Milestone D implementation.

**2026-11-23 Gate 1 implementation acceptance — Catalog publication decoupling:** Implement and prove an existing-Manager SQLite data-only L0–L2 promotion path where reviewed exact-ICPN evidence, Provider/Profile source locks and supported operation scope are validated from durable versioned Catalog publication authority, **not** a Python static exact-ICPN registry, a pre-existing exact Profile in the previous active revision, or a per-IC Python release. Reuse existing Stage/Publish/Rollback and Manager Selector routes; add only the smallest necessary source-backed Provider/Profile admission handling. Demonstrate the already merged PR #1147 12 Low-density Exact ICPNs as an isolated SQLite revision fixture (12 L1→L2, 77 L3 unchanged, three T4/T6 excluded, 5,885 total if source identity matches), with immutable Evidence IDs, negative/rollback/concurrency checks and no PPU/FPGA/DUT execution. Separate code/schema CI from future ordinary Catalog data-only releases. This is a Gate 1 target, not evidence that the decoupling or SWPC publication has occurred. No merge or deployment is authorized by this paragraph.

**2026-11-23 Gate 1 follow-on — provider-neutral L0–L2 publication:** Replace the STM32F103 low-density Profile-ID dispatch and medium-density-specific fallback in the SQLite Publisher with a common, source-driven qualification verifier. The verifier must admit reviewed existing Provider/Profile implementations and versioned exact applicability from authenticated, immutable evidence without relying on static Python exact-part qualification registries, hard-coded per-vendor/family/part dispatch, or pre-existing Profile membership in the active snapshot. Reject unsupported Provider releases, altered source locks/geometry/operations, fabricated exact applicability, ambiguous package identity, forged L2/L3 or runtime authority. Preserve canonical Existing-First Stage/Validate/Publish/Rollback, Manager Selector and durable evidence, and separately enforce L3 physical authority. Demonstrate 12 STM32F103 low-density L1→L2 with 77 original L3 and three excluded T4/T6 preserved; demonstrate data-only future IC updates without Python edits, build, or PPU/FPGA deployment, using at least one synthetic or appropriately locked independent-provider negative case. Test relevant publication contracts/CI only; do not use unrelated Job Retry/Timeout failures as L2 qualification criteria. Development is an isolated Draft PR under Gate 1, with no merge or production SWPC/Z2/FPGA/DUT mutation until separately authorized.

**Milestone E — Remove duplicated static coupling.**
After parity and rollback evidence, retire dynamic per-IC Python registration, global count assertions and Catalog data-triggered product pipelines. Temporary legacy/SQLite parallel reading must exist only in the shadow-comparison phase and be removed when the canonical read path switches, consistent with Replace-by-Default. Keep versioned manufacturer/Provider evidence available for audits and repeatable snapshots.

**Migration fixture:** use the existing **STM32F103 Low-density 12 exact ICPNs** from separate [PR #1147](https://github.com/physicslu/plasma/pull/1147) as a *replay fixture* (not a second authority or duplicate PR). Verify a 12-row delta, three excluded conflicted T4/T6 parts unchanged, legacy 77 L3 preserved and an 89-entry L2-or-higher projection **only when that source revision is actually admitted**. If #1147 is still Draft/unmerged, do not secretly publish its candidate records as official main.

## 7. Gate 2 readiness for this contract

Gate 2 review should verify: (a) agreement with ADR-0002/OPF/Bundle v3, (b) SQLite-first and PostgreSQL-ready interfaces without premature distributed infrastructure, (c) clear global vs Controller-local authority, (d) no runtime authorization from Catalog, (e) data-only non-code publication with transactional rollback, and (f) measurable Milestones B–E migration acceptance. Gate 2 is **only the owner-authorized merge of this documentation PR**, not an additional implementation gate. The owner approved proceeding to Gate 2 on 2026-11-18. Merging this contract does not itself install a DB, switch Manager reads, deploy to SWPC/Z2 or authorize production data migration. Those engineering milestones require implementation and actual acceptance under their approved scope, without inventing extra owner gates.


## 8. Catalog–Qualification Evidence Separation (CQES) — bounded design amendment

**Owner decision, 2026-11-29:** Qualification Evidence is an engineering asset, not a product runtime dependency. This is a delta to #1478, #1542, #1563 and #1576, not another Catalog architecture. Reviewed baseline: `ebb6d914b75cc1ff7cef2f09953960c5ffaa5dad`. **Owner scope revision:** replace-by-default clean cutover; obsolete product Catalog data and legacy formats are disposable, with no backward compatibility or historical product revision migration requirement. Phase 1 is document-only. The existing #1576 packaging fix and current validation remain mandatory until the replacement is proven. No live migration, publication, deployment or hardware operation is authorized by this amendment.

### 8.1 Target responsibility and authority

- **Engineering:** retain manufacturer documents, exact applicability, review packets, source locks, evidence hashes, CAS and HIL receipts; validate every L0/L1/L2/L3 decision under ADR-0002. Record the approved decision and its engineering evidence together outside the product data plane. Do not promote on missing evidence, fabricate hashes or infer L3 from L2.
- **Trusted publication:** reuse the existing Publisher's validation, staging, transaction, revision and audit mechanisms. Fully validate proposed qualification changes against engineering authority before emitting a product projection. Revalidate or bind the immutable approved input at publication, preventing post-review substitution. Publish only approved product fields. A reviewer name, actor string or recomputed digest is not authorization.
- **Product Controller:** SQLite is the authoritative active Catalog and customer Profile store. Store product identity, level/state, route/Provider compatibility, supported operation constraints, geometry, usable Profile references and PPU/Socket readiness (including direct versus family-derived classification), plus product revision/integrity and publication audit. No raw qualification records, documentary source locks, review-file paths, per-fact evidence references, evidence IDs/hashes, raw HIL receipts or evidence CAS dependencies in the target product projection. Public manufacturer identity/URL metadata can remain when needed as product information, not a qualification proof or a runtime file dependency.
- **PPU:** unchanged independent Bundle/Provider/installed-asset/route/resource/electrical/operation admission. Keep executable artifact, Profile, Bundle, FPGA image and Job binding digests. Removing documentary source locks does not remove executable integrity checks or grant execution rights.

The existing trusted Publisher OS identity and authenticated write boundary are the starting trust model. Separate authority to install official approved revisions from local overlay/Profile editing. Product clients must not be able to submit arbitrary `SUPPORTED` assertions or invoke engineering validators against attacker-chosen paths. Preserve server-side authorization, tenant isolation and audit; `PLASMA_CATALOG_PUBLISH_TOKEN` is a current mechanism, not by itself proof of engineering review. A content digest detects corruption relative to a trusted expected digest; it does not authenticate a publisher or protect against an attacker who can rewrite both content and digest. For same-host publication, enforce the existing trusted OS/service boundary and bind the approved input, revision and activation to that authority. For remote imports, establish an authenticated transport and trusted expected revision/digest or other existing approved authenticity mechanism before enabling the route; remote/cross-organization signing is not in this implementation scope. Do not create per-IC certificates, duplicate registries, a new DB service or a new publication pipeline.

### 8.2 Remaining dependency inventory (source inspection, not runtime execution)

Paths and method names below are from the reviewed baseline; preserve proven behavior and change only remaining coupling.

| Seam | Observed current coupling | Target disposition |
| --- | --- | --- |
| `plasma_web/catalog_sqlite_repository.py`: schema, `_store_evidence`, `_read_evidence`, `acquire_exact_evidence`, `evidence_history` | `catalog_evidence` metadata plus adjacent `<db>.evidence/sha256` files; source acquisition and reads share product repository | MOVE evidence acquisition/storage/history to engineering responsibility, reuse existing evidence storage implementation where possible; retain engineering evidence, including unique evidence currently in the adjacent CAS, not obsolete product records |
| Same repository: `_validate_l2_source`, `_validate_l2_applicability`, `_validate_locked_l2`, `_validate_data_only_l2` | review bytes, exact identity, Provider/geometry/package applicability and source locks | RETAIN full validation on engineering/authorized publication side, not in product reads; retain negative tests |
| Same repository: `validate_changes`, `stage_revision`, `publish_staged` | stage retains Evidence ID; publish revalidates and persists `publication_evidence` details; parent validation reads evidence | MODIFY input-to-product projection at the existing trusted publication boundary; persist only product fields; staged approval must be parent-bound, immutable and actor-authorized |
| Same repository: `read_active`, `_verify_snapshot_evidence`, `rollback`, `_read_revision` | active reads and rollback target validate referenced evidence; `_read_revision` independently checks snapshot digest/identity | MODIFY target reads and rollback to verify trusted product revision/invariants without documentary lookups; RETAIN digest, complete rows, identity, no execution authorization, atomic pointer and audit |
| Same repository: `import_verified_manifest`, CLI `--with-qualification`, `verify_parity` | initial snapshot derived from source manifest/registry | MOVE generation/qualification to engineering publication build; product fresh install activates an approved product snapshot, never silently imports a source-only fallback |
| `plasma_web/catalog_sqlite_selector.py`: `read_selector_view` | delegates to `read_active`; checks level/qualification invariants, data-only rows use `_validate_publication` | RETAIN read projection and product invariants; split any evidence-required checks out of runtime validator rather than weakening them |
| `plasma_web/legacy_device_selector.py`: `_device_search_payload` | SQLite is already authoritative, but rows without `data_only_publication` trigger backend/Provider/IC support/manufacturer evidence enrichers; NXP/Microchip branches also use evidence | MODIFY projection for all newly projected rows; materialize needed product metadata from approved data; retire source-only display fallback after parity; do not merely flip the marker or silently lose product functionality |
| `plasma_web/programming_qualification.py`, `openocd_software_qualification.py`, `runtime_evidence_root.py` | source-driven registry checks, including XL documentary lock and optional/required root policy | RETAIN engineering qualification and fail-closed source checks; remove product runtime dependency only after all callers are classified; preserve runtime Provider/route integrity paths |
| `plasma_manager/server.py`: `_handle_catalog_management` | GET management summary calls `evidence_history`; POST evidence acquires source; official stage/validate/publish and export share current API | MODIFY engineering-only evidence management/write boundary, keep product search/history/local Profile functionality; retire obsolete evidence interfaces and update their current consumers together; inspect Console BFF consumers |
| `plasma_manager/programming_profiles.py`, schema v4 Profile tables | same Manager-owned SQLite stores user Profiles | RETAIN user Profile functionality, revision/deletion semantics and profile selection in the new format; no legacy Profile row migration required for the disposable development Catalog |
| `controller/packaging/tools/control-station-runtime.py`: `CATALOG_TREES`, `_export_canonical_catalog`, `_SELECTOR_TRACE`, `_copy_device_selector_catalog`, `_manager_entrypoint` | build imports full qualified manifest into temporary SQLite, traces files and modules; shipped entrypoint sets source roots including `PLASMA_RUNTIME_EVIDENCE_ROOT`; #1576 adds one locked MD | MODIFY packaging to consume approved product snapshot, keep needed execution routes/modules; retire research file copying and source-root wiring only after clean install/replacement/offline and cross-platform acceptance |
| `docs/deployment/control-station-runtime-packaging.md`, runtime acceptance/smoke, installers, evidence-root and selector tests | existing deployment contract and tests cover source-root packaging and fail-closed behavior | MODIFY affected documentation/tests during implementation; retain engineering evidence failure tests, add independent product packaging tests |

The inventory is a bounded source review, not a claim of exhaustive dynamic tracing of all Manager, BFF, Installer or Bundle paths. Phase 2 starts with targeted caller/field tracing for the seams above, including installed cold-start and existing admitted Job behavior. Any unexpected product dependency is classified before removal; no unrelated architecture audit.

### 8.3 Minimal implementation and clean-cutover sequence

1. **Projection and trust:** define an explicit allowlist of product fields derived from existing `DeviceCatalogRecord` and qualification projections. Separate structural/operation consistency checks from engineering evidence validation. Maintain complete product metadata and readiness distinctions. Freeze a reviewed current source revision with per-exact-row comparison rather than global fixed-count tests. Preserve approved operation/Provider/Profile/geometry restrictions. Reuse existing Publisher methods and trust boundary, with an approved immutable product payload and trusted revision binding; do not treat a user-supplied flag or actor as proof.
2. **Engineering custody:** retain existing source-locked qualification documents and evidence in the engineering repository/store. Identify and retain any unique engineering evidence currently located in the product-side CAS before disposing of that CAS; existing duplicate copies need not be retained. This is evidence preservation, not migration of legacy SQLite rows, audit tables or revision history.
3. **Clean replacement (Replace-by-Default):** generate a fresh product Catalog from the latest approved canonical qualification results, using the new product projection and one current SQLite format. No v2/v3/v4 legacy database migration, old-to-new revision mapping, old published snapshot conversion, dual reader, legacy evidence compatibility, or old-software/new-database compatibility is required. Obsolete product Catalog rows, staging, revision history, audit rows and legacy product evidence metadata may be discarded. Preserve the current approved official exact-ICPN levels and product capabilities (including existing L3 results), not old database bytes. Retain user Profile/overlay functionality and revision semantics for newly created data; no legacy user Profile/overlay history import is required for the disposable development database. This design does not authorize deletion of unrelated customer data, engineering evidence, or a live database. A later authorized cutover must identify the specific disposable database and ensure no active or unresolved Batch or conflicting writer before replacing it.
4. **Runtime cutover:** use only the trusted active product snapshot for search/details, selection, plan and rollback; no source repository, evidence CAS or Markdown required. Unsupported old formats may be rejected with an explicit clean-replacement instruction rather than migrated. No source fallback. Build and validate the new database before activating it; do not destroy an active database to test initialization. No change to admitted Batch/Job binding or PPU contracts.
5. **Packaging:** produce the initial approved Catalog as an independently versioned data artifact via the existing publication path. Product install may bundle/seed that artifact for offline first install; no research inputs or runtime qualification generation. Use the clean-install/replacement path for this development transition, not a legacy-format upgrade adapter. Future normal product updates within the supported format must preserve new user Profiles/overlays and use ordinary data-only publication. Remove #1576's research-file export after replacement acceptance; retain required execution route/config/Provider integrity assets.
6. **Recovery:** retain atomic publication and rollback between trusted revisions created under the new format, along with normal current-format backup/restore. No rollback to pre-CQES database formats is required. Verify a newly generated snapshot before switching active state; failed preparation leaves the existing active system untouched. Retire legacy product dependencies and disposable data only within the later authorized cutover scope.

### 8.4 Phase 2 implementation / regression WBS (future scope)

| WBS | Minimum acceptance |
| --- | --- |
| 2.1 Approved product projection and trusted publication | Full exact-record/level/geometry/operation/readiness parity; valid new promotion using existing Provider; reject forged review, unauthorized publisher, altered approved payload, stale stage, untrusted import, wrong Provider/Profile, L3 fabrication and cross-tenant/local-to-official escalation |
| 2.2 Clean Catalog generation and recovery | Generate a fresh current-format database from approved canonical results; no legacy conversion or historical row migration. Preserve unique engineering evidence before cleanup. New Profile/overlay revision functionality, current-format backup/restore, digest/identity/tampering checks and atomic/idempotent publication/rollback under concurrent readers; failed preparation leaves active state unchanged |
| 2.3 Evidence-independent Controller | Fresh and clean-replacement offline cold start, full Selector/detail/Job Picker and Profile parity without engineering files, explicit root env or CAS; L0 hidden, L1 not selectable, L2/L3 only, no execution authority; product read/rollback works when engineering archive is absent; corrupted product data fails closed |
| 2.4 Packaging and execution regression | Linux/Windows/macOS real package/installer acceptance, no research inputs or runtime source-root dependency, existing qualified data-only update without rebuild, required execution routes/assets retained, frozen Job/Batch unaffected by Catalog update, existing PPU admission unchanged |
| 2.5 Retirement and CI | Remove obsolete product source fallback/packaging dependencies after parity; keep full development-side evidence/qualification negative tests, focused Catalog/Manager/Packaging CI, exact-HEAD evidence and existing Gate 2 review |

**Phase 1 evidence:** source review of the seams in §8.2 and existing contract/PRs; design amendment only. No schema, production code, Catalog content, runtime, packaging or evidence files changed. No migration, runtime acceptance, physical programming or live publication executed. Actual new-format projection field completeness, trust binding implementation and installed bootstrap traces are Phase 2 acceptance items, not claimed PASS here.
