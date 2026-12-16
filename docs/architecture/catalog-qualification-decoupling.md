# Catalog / Qualification Decoupling (CD)

Owner-approved Gate 1, baseline `a65654e1490e848eaea66c4da2c695a479e9f08f` (#1670). One Draft PR; no merge, deployment, hardware, CBO, programming Runtime or engine changes.

## CD-01–03: independent family evidence

Production Manifest remains the sole aggregate entrypoint (37 sources, 6,171 exact rows). It already contains manufacturer, family, relative path, row count, Git blob and SHA-256. No new parallel registry or duplicate manifest. F2/F4/G0 previously tied immutable qualification packets to the live aggregate manifest SHA. Use the existing family descriptor and packet's canonical CSV SHA instead; retain packet/lock bytes, profiles, source review and route receipts unchanged. The old baseline_manifest_sha256 is historical provenance, not live authority. Global DeviceCatalog.from_manifest still verifies every source and duplicate identity. Family loaders verify exact descriptor identity, path, count and bytes plus their existing per-row semantics. G4 already checks its own blob; do not rewrite frozen evidence.

## CD-04–08: integration and acceptance

L0.5 historical Git-blob replay fixed in #1670, reuse. Audit remaining broad CI triggers and frozen replay paths; narrow only proven independent dependencies; shared or unknown changes retain full relevant checks. Global projection, SQLite/Selector/Job Picker and execution denial unchanged. Verify all exact levels and projections against the trusted base, and test unrelated-family updates and malformed/missing/duplicate own source descriptors. CI comparison uses #1670's 34 workflows as observed baseline, not a promise of an arbitrary test count. Preserve #1657/#1662 source qualification evidence and provide migration notes; do not modify their branches. Gate 2 requires actual exact-head acceptance.

Delta planner: compare actual before/after manifest descriptors plus changed source paths. Only pure known catalog-data changes narrow F3/F7/G4/L4/L0 staging; unknown/shared changes run all. Global validation, source locks, ARMv7 route checks, SQLite and other research contracts remain. One-time migration parity compares full record payload and qualification description for each exact identity against the trusted base in a detached worktree. Existing #1657/#1662 may touch IC Support workflow; when rebasing preserve their added family steps, and extend the explicit planner family list only after reviewing their dependencies. Their branches and evidence are not modified. Git-backed synthetic delta selection passed (NXP-only 0/5, F3-only 1/5, shared/unknown 5/5); these are staging-step counts, not measured runner-minute savings.

C5/H5 research isolation: immutable family CSV digests plus full exact-row reconciliation replace foreign cohort count/route checks in the 362-candidate registry. Both synthetic guards bind to the reviewed family and unchanged aggregate revision, never to NXP or Microchip counts. The C5 offline crosswalk validates its own 172 rows; the ST population is informational. v6.21/v6.31 historical ST transaction validation retains ST source count, byte locks, reversible pre/post proofs and safety boundaries, but no longer enumerates unrelated manufacturers. Global validators remain responsible for foreign source admission. Added cross-vendor and tampered family regression cases; Hosted CI passed at the recorded acceptance head below.

The aggregate OpenOCD metadata registry now reconciles its input with DeviceCatalog.from_manifest and derives its global mapped/unbound partition from validated exact identities. It no longer knows NXP/Microchip cohort counts or calls their route evidence loaders. A temporary synthetic manifest/CSV expansion verifies existing OpenOCD descriptions remain equal, an unmapped new row gains no OpenOCD provider, and forged rows or corrupt source bytes are rejected. Hosted CI passed at the recorded acceptance head below.

## CD acceptance record (2026-12-07)

- Acceptance HEAD `1a38b7e1d5874aed9c8ab781cba40f331e3b7b5a`: 25/25 PR workflows SUCCESS. [Promotion and combined compatibility run 47773640785](https://github.com/physicslu/plasma/actions/runs/47773640785), job 146475657098, recorded 6,171 exact projection parity both before and after the detached integration; L0/L1/L2/L3 = 204/3806/2084/77; SHA256 `627ebcfd9399749eb7e817e30c4ca935e41a63933d983d132d43c871fa7f6169`; execution_authorized=false. L4.5 original-blob replay: 1,272 rows/392 actual base identities across 11 locked sources, with corruption and live isolation controls.
- Active #1657 `3f4d9ae57acd3ec413c594991c8c92314fe0dd0c`: 226 exact C0 retained L1, 11 official byte/revision receipts and 27 negative controls replayed. Active #1662 `8e8abef4c060100fd8a5698faea379a9aff1323c`: 205 H7 exact inventory, 78 single-bank source audit, six byte/revision receipts, 17 candidate geometry bindings and five inventory negative controls replayed. H7 route planner 12/12 PASS; all 11 routes accepted by planner in combined worktree. Host-only evidence; no L2/L3 promotion, no physical execution.
- Migration instruction for #1662: merge only its H7 route receipt and associated source provenance into current engine-evidence-v1.json, not the older full file. Initial run 47772785998 demonstrated stale F2/F4/G0 receipt rollback and four legitimate planner failures. Corrected run preserved the accepted main receipts, added H7 only and passed without weakening tests. Retain H7 route variants check and staging/source audit steps. H7 source run 47648501715, job 146078922921 and unexpired artifact 15987018325 were checked for successful ARMv7 NoInit step and matching digest. Combined acceptance did not redownload its artifact or execute the H7 target.
- Migration instruction for #1657: keep offline C0 evidence steps; the legacy NoInit script cannot enter the current route planner unregistered. Combined negative control explicitly rejected it. If C0 NoInit is later admitted, register it and obtain real pinned ARMv7 route evidence under existing producer policy; do not resurrect the retired workflow job or bypass the guard. C0 technical qualification stays deferred. Neither active PR branch modified. This was a deliberately scoped detached overlay, not a full merge or a physical E/P/V test.
- Temporary acceptance step removed after observed PASS. Final cleanup HEAD requires exact-head CI and Gate 2 Preflight; no automatic merge authorization.

## CIDA-A — bounded CI dependency routing (2026-12-09, PR #1709)

CIDA-A reuses the existing pytest suite ownership, IC Support staging planner
and Repository Contracts; no Qualification Registry, Engine, Runtime, CBO
or Catalog admission data change. The PS workflow excludes only dedicated
ICPN/SQLite test-file patterns from `_CI_ICPN_SQLITE_PATTERNS`; the mixed
packaging/ICPN selector test and shared fixtures/source retain existing
routing. Mock CD and Mock Browser already exclude these test-only paths;
their shared executable source triggers remain in force. The governance test
checks positive/negative paths against the actual suite declarations for
push and PR. A pure Catalog/Family evidence delta must not fan out into
generic PS/Mock jobs; a mixed delta that changes shared implementation must.

The Microchip L1 workflow always runs offline canonical boundary tests when
triggered. Its original-source replay runs on any actual evidence,
Registry/route code, workflow, manual, unknown, empty or unresolved delta.
Only an explicitly enumerated set of Microchip/route admission test-only
files may omit the replay. This is not a bypass of source integrity,
admission, or an accepted receipt for an untested source change.

The existing family planner maps exact reviewed packet/lock/test paths to
their owner, retaining global validation and all-family fallback for
shared, ambiguous or unknown inputs. No filename-prefix inference or
parallel registry. H7's four reviewed input paths are prepared but the
active family list and workflow steps are extended only by the H7 admission
PR. Engine receipt/route checks and QEMU fallback are unchanged.

Observed hosted acceptance at `45d8074d01b98a2bbb616e79a13e587f44d4c83a`:
[Repository Contracts](https://github.com/physicslu/plasma/actions/runs/48245838319)
and [IC Support](https://github.com/physicslu/plasma/actions/runs/48245838413)
passed; Git-backed evidence selection F7-only 1/5, F3+F7 2/5, deleted
F7 packet 1/5 and shared 5/5. [Pinned active-PR scoped overlay](https://github.com/physicslu/plasma/actions/runs/48245838374),
job 148104043604, ported only the two additive planner changes from H7
#1662 `45641097b121`, checked both H7 staging steps, and replayed exact
H7/C0 research bytes from that head and #1657 `3f4d9ae57acd` in a detached
current-CIDA worktree. H7 205 inventory, five negative controls, 17 proposed
L2/188 retained L1; C0 226 retained L1/11 PDF receipts. With H7 activated
the exact four H7 packet/test paths select H7 only; its actual mixed
16-file PR selects all six staging families. The actual path-filter
fixture selected 0/3 generic PS/Mock workflows for H7 test-only and
C0 five-file deltas; mixed H7 selects 3/3 and still triggers Microchip
because of shared Registry source. C0's stale NoInit job is not restored
or executed. The temporary integration step is removed after observed PASS.

This is a scoped offline replay and actual Git/path-rule fixture, not a
full merge of active PRs, full combined runtime regression, live HIL,
source-only admission of additional ICs or a measured runner-minute
comparison. Phase B must resolve remaining shared Registry code/data
coupling before generic L2 source changes can safely avoid product CI.
No Gate 2 merge or execution authorization is implied.

## CIDA-B — Research–Product physical decoupling

Research and Qualification sources moved from the Product distribution to `catalog/`; see [research-product-decoupling.md](research-product-decoupling.md).


## CIDA-C — Catalog delta verification, efficiency and cleanup (2026-12-09)

Owner assigned Catalog CI and cleanup to ChatGPT Direct; deployment remains a
separate workstream. Start from merged CIDA-A/B and HCD-01, keep one Draft PR,
no merge without Gate 2. Do not modify active qualification PRs, Deployment,
Engine, Runtime, CBO, qualification policy, canonical data or execution
authorization. Existing First, conservative shared/unknown fallback.

| ID | Bounded work / acceptance |
|---|---|
| C01 | Establish actual runner and test durations from accepted CI; identify redundant work and affected paths. |
| C02 | Extend the existing family/delta ownership only for proven independent inputs; preserve shared Registry, Publisher, global integrity, projection and admission regression. Exercise known/unknown/mixed/deleted paths using Git fixtures. |
| C03 | Eliminate redundant artifact publication and repetitive HTTP validation; preserve all exact identity/qualification assertions and exhaustive family projection, plus representative exact-search, rejection and pagination checks. |
| C04 | Compare actual cold/warm and representative delta CI timings to baseline; record executed tests, selected scope, cache/provenance, elapsed time and failures. Do not claim savings from workflow count. |
| C05 | Remove only proven unreachable/one-time implementation and obsolete CI entrypoints; retain historical receipts and source-pinned evidence; inventory data scripts by actual references before moving or deleting. |
| C06 | Verify affected active PR compatibility, exact-HEAD CI, rulesets, review threads, latest main and mergeability. Gate 2 READY only on observed acceptance. |

Baseline: merged HCD/CIDA-B exact HEAD 2535d83c0dfe, ICPN SQLite run
48285230147 / job 148238151510: 143 passed, 2,070 subtests, 855.40 s;
Research/Qualification: 332 passed, 2,625 subtests, 616.93 s.
Two Product tests account for 344.91 s (full exact projection/pagination)
and 232.88 s (SAML1X exact REST loops). Keep exhaustive exact projection;
SAML1X covers all 122 rows via paginated live HTTP and retains exact-query
boundary samples, negative controls and all-row qualification checks.
Reuse the existing verified component payload in Product tests instead of
publishing an independent duplicate fixture. Test success still precedes all
artifact uploads/promotion evidence. The one-time CIDA-B migration comparison
is complete and removed from live CI; historical parity evidence is retained
in PR #1716, while current snapshot integrity, source-key invalidation and
regression remain live. No timing improvement claimed before hosted CI.


### CIDA-C first hosted checkpoint and Selector delta

Exact first-round HEAD dff6ab498c88: all three workflows PASS, including
ICPN SQLite run 48305599756 / job 148309101401. Product: 143 tests,
2,195 subtests, 693.87 s; Research: 332 tests, 2,625 subtests, 690.17 s.
SAML1X HTTP test 232.88 -> 13.75 s; complete Product suite 855.40 -> 693.87 s.
The remaining full projection/pagination test took 378.82 s; the two suites
together took 1,384.04 s vs 1,472.33 s baseline (different hosted runners,
not controlled benchmarks). No skipped exact-row qualification assertions.

The Selector Cache experiment was reverted at aa4e73694027 after the
owner directed database optimization into a separate follow-up project.
No Product Runtime or SQLite schema delta remains in #1720. The known
full projection/pagination bottleneck is recorded, not fixed here.

### Owner-approved final acceptance (2026-12-09)

CIDA-C is the bounded completion of #1478, #1672, #1709, #1716 and
#1711, not another CI architecture redesign. Reuse the existing
family planner, pytest suite ownership and artifact authority. No new
workflow/framework by default. Database query architecture and RAM
optimization are a separate later project (CDO-01).

| ID | Final acceptance requirement | Evidence required |
|---|---|---|
| AC01 | Known single-family changes execute only necessary Family tests and applicable global checks | Actual Git-based routing fixtures and hosted selected-test logs |
| AC02 | Shared, unknown, ambiguous or unresolved dependencies fail safe to full relevant validation | Mixed, unknown, missing-base, deleted/renamed and manual/full controls |
| AC03 | Existing ICPN qualification outcomes unchanged | Exact identity/projection parity against unchanged accepted inputs; no qualification-data edits |
| AC04 | L0/L1/L2/L3 semantics, visibility, admission and execution authority unchanged | Existing positive/negative level and admission contracts |
| AC05 | No redundant Product Catalog publication | Verified artifact reused by Product tests; digest/provenance checks and upload only after applicable test acceptance |
| AC06 | Remove proven redundant executions and fixture initialization without dropping unique assertions | Before/after test ownership, negative controls, full regression |
| AC07 | Cleanup proven unreachable/obsolete implementation only | Reference/dependency audit; preserve pinned evidence and historical Git provenance |
| AC08 | Measure actual representative delta and full CI before/after | Selected test IDs/counts, cache state, runner durations, failures, cold/warm context; do not infer wall time from workflow counts |
| AC09 | Final synchronized exact HEAD CI and Gate 2 preflight | Latest main, rulesets, review threads, mergeability, affected active PR compatibility and full applicable regression; owner alone approves merge |

Proposed timing targets (not measured results or guaranteed SLAs): L0
data-only 1–2 min, single-family L1 2–3 min, L2 3–5 min, shared
Registry 10–15 min, full Catalog regression 15–20 min. Compare with
23m04s first-round combined pytest time; report test durations separately
from workflow wall time, queue and cache overhead. If shared dependencies
or retained checks prevent a target, report the measured shortfall and
why rather than weakening validation. No new approval gate.


### CIDA-C implementation checkpoint — Research fixture and test ownership

- Reuse the existing verified Product test artifact for 15 read-only NXP
  cohort test classes; each receives its own validated SQLite file copy.
  Publication transaction tests retain independent publishing.
- Research test selection reuses the existing Family planner. The first
  bounded subset covers in-place, manifest-bound CSV changes with unchanged
  family inventory and reviewed NXP cohort test owners. Shared, unknown,
  new/deleted/renamed source, unresolved base and manual cases run all tests.
  Overlapping public-query tokens retain the corresponding cohort tests.
  Synthetic Git fixtures exercise isolated and overlapping query ownership,
  mixed shared input, missing base and deleted sources. This is not yet a
  general selector for evidence/Registry/L1/L2 admission changes.
- Product parity retains exact full-record and qualification equality, all
  ordered matching identities at 100-row pages and representative small-page
  boundaries (first/next, unaligned, middle, final, empty). For the 893-row
  PIC32MX example, requests fall from 299 to at most 17; actual runtime
  measurements are pending.
- Remove duplicate standalone Research unit-test executions and the obsolete
  one-time CD migration branch replay from the promotion-report workflow.
  Preserve its cross-manufacturer report and compilation checks. Canonical
  promotion source paths and ADR/workflow edits route the ICPN test owner.
  Add a trigger-ownership regression; the original parity tool remains
  available for AC03 evidence.
- Repository Contracts failure on b503ac3f5859 was the old literal direct
  pytest invocation requirement. Replace it with checks for the real planner
  invocation, pytest execution, full fallback and Git-fixture regression.
  Corrected exact-HEAD CI is not yet observed.
- Main 29f0c97041f8 advanced 46 commits from the original base, including
  H7 staging activation and H7 single-bank evidence trigger. Both overlapping
  paths must retain these additive changes on synchronization. No upstream
  integration or final gate acceptance is claimed at this checkpoint.

AC01/02/05/06/07: partial implementation; AC03/04/08/09: final validation
pending. Repository-wide historical script reference cleanup is not yet
complete. Product Runtime, database query architecture, schema, evidence,
qualification policy and deployment remain outside this PR.

### CIDA-C cleanup disposition (second batch)

Retire the historical v6.21/v6.31 transaction validators and their dependent
historical test together. Their frozen pre/postimage, rewind and negative
controls remain replayable at parent Git revision `7bdd6b936301`; current
production integrity and Engine checks stay live. Move the complete 13-ICPN
Phase 4.2AJ/AK lifecycle exclusion assertion into the current IC Support
inventory test, whose manifest-derived counts and existing profile/runtime
checks replace the two duplicate standalone inventory checks. Preserve
all Evidence, CSV/JSON and archived workflows, plus the historical CI
deny-list. Retain the STM32F2 policy modules (Admission imports), historical
F2 golden replay, Phase 4.3A prioritization negative controls and three
STM32F4 lifecycle evidence/replay tests: their unique Research assertions
have not been proven redundant. These retained historical tests remain
outside the live transaction-validation CI boundary.

### CIDA-C Product test ownership (C02 checkpoint)

For a verified NXP-only change, 27 inspected STM32 Product modules with
exact/negative identity and metadata checks may be omitted, only if the
unchanged-family full projection is equal, raw and visible Catalog counts
cannot decrease, and both raw and projected affected search fields cannot
match STM32 probes. The two Phase 4.3 REST count checks and the mixed/global
Product API, SQLite integrity and full projection/pagination suites remain.
Resolve the plan once in the existing Catalog job; both pytest steps use
that exact-checkout-bound plan. A missing or invalid proof falls back to
full relevant suites. No Product schema, Runtime, test assertion or data
change. Hosted full/scoped evidence and broader dependency coverage pending.


### CIDA-C owner-approved simplified historical transaction disposition

The ten completed STM32 cohort publication replays (VFQFPN36, F102, F0,
F101 low/medium and high/XL, F100, Connectivity, G0, F4 and F2) are retired
from live tests. Their source-pinned evidence and exact historical test
implementations remain in Git at `1f9d1faee64ba9a621a58826a270521c6e5e846a`; no qualification data or
evidence is modified. The existing shared Publisher suite keeps approval
binding, reader atomicity, evidence tampering, exact applicability,
customer data and recovery tests. One current representative L2 batch
regression retains batch validation, duplicate rejection, source/profile/
identity/geometry negative cases, idempotency, unaffected qualification
equality, relative level deltas, customer profiles and rollback. Exact held
STM32 negative probes remain a lightweight Registry assertion. No special
historical routing or new framework. Other historical scenarios with
unreviewed unique assertions remain unchanged pending their own disposition.

For new MCU work, separate Family-specific exact Qualification and
admission assertions from shared Publisher transaction tests; do not
introduce a frozen full-Catalog count or a new permanent historical
publication replay for each admission. Global contracts always run as
applicable. Explicit reviewed ownership, unchanged-family projection and
cross-vendor query checks authorize exclusions; shared/unknown/unresolved
paths retain full fallback. The previously reviewed STM32 Product group
can be a candidate for any unrelated manufacturer (not only NXP), subject
to the same existing proof. Other Research groups remain conservative
until their dependencies are verified. New vendor registration and
actual hosted scope/timing and AC01–AC09 acceptance are not yet proven.

### Normative lifecycle — one-time transaction acceptance

Owner decision: all current and future MCU manufacturers follow one-time
transaction acceptance and continuous contract verification. A completed,
accepted publication batch does not create a permanent CI replay obligation.
Retain the original Evidence, exact input identity and Git provenance. Keep
current generic Publisher, integrity, recovery, authority and unique negative
contracts executable, with affected exact Qualification validation. A concrete
defect or invalidated evidence is handled in a separate, targeted corrective
PR that requalifies or replays only the affected transaction as necessary;
this is not permission to bypass current validation, change historical evidence
or merge without the existing Gate 2. Do not introduce historical replay
routing, a new framework, or permanent per-batch tests for this lifecycle.


### CIDA-C bounded multi-manufacturer routing and benchmark

The reviewed manufacturer-owned Research modules use one ownership table,
rather than a NXP-only exclusion branch. Microchip aggregate checks remain
selected for any Microchip delta. Foreign STM32 taxonomy collisions, projected
count decreases, unverified inputs and shared registry changes retain
applicable tests. Real Git fixtures cover ST, Microchip, NXP, hypothetical
existing-source future manufacturer and mixed-vendor scope. New family
inventory, shared guard changes and new/unreviewed inputs remain full.
Historical Microchip source acquisition replay is reserved for changed
historical inputs/verifiers or manual invocation; current canonical L1
validation remains unconditional. This does not relax the Microchip
admission guard or modify any qualification data. Reuse the verified
Engineering baseline for the independent fresh Product export test; still
exercise real export, revision binding, full projection and negative checks.

One-time H7 B2 workload benchmark #1729: 7/7 PASS, SQLite wall 960s vs
#1727 1263s; Product 234.60s vs 266.44s, Research 664.30s vs 935.49s.
Full fallback due to new/shared inputs. Runner variance applies; not proof
of scoped delta timing. Both original qualification and evidence unchanged.


### CIDA-C hosted acceptance checkpoint — 2026-12-10

Implementation `7481de30d44c947259367297cefe3429cd853b82`: 10/10
workflows PASS, SQLite run 48492419708, wall 644s; 157 Product tests
158.85s and 323 Research tests 434.30s. Hosted real Git multi-vendor
fixture PASS. Isolated #1730 initial head `177e948a7245f5b349a56fbc69fd028e2c2e72d0`:
6/6 workflows PASS, SQLite run 48492659285, wall 732s; verified scoped
NXP S12XE plan, 6671 unaffected exact projections identical, 23 Research
and 27 Product modules excluded. Product 104 tests 164.27s, Research
244 tests 509.78s; 132 fewer tests overall (-27.5%), but this observed
scoped run was slower than the separate full run. Both exercised actual
cold-to-warm snapshot byte equality and wrong-producer rejection; no
claim of warm hosted cache-hit speed or guaranteed timing improvement.
The same 34 H7 L1-to-L2 workload benchmark #1729 measured 960s versus
1263s in #1727 (-24.0%), with full fallback. Proposed single-Family
time targets remain unachieved; separate runners vary materially.
No new admission or production qualification is asserted by #1730.

Keep the two remaining representative historical source-applicability
contracts (XL package/route pin and low-density absent-profile checks)
but derive their before/after level-count assertions from the current
Registry and exact cohort delta, not frozen global L0/L2/L3 totals.
All original negative and publication assertions remain. This prevents
unrelated future qualification from requiring mechanical edits to these
tests. No new framework, production source, Runtime or schema changes.

Main synchronization verified at `88b56faad2a9be7a0af46cb7d356d0c123b9ad11`.
Active PR review: #1719/#1718/#1717/#1715/#1714/#1713 overlap historical
count edits in SQLite tests (and #1719/#1718 K10 test updates); #1695
adds STM32U0 staging, retain H7 plus U0 upon its own integration; #983
modifies retired historical validators and current coverage/web checks,
must migrate its unique assertions rather than resurrect old validators.
No other PR edited or merged. These drafts need their own reconciliation
when resumed; do not blindly apply stale count or retired-script patches.
Main ruleset requires PR and resolved threads, owner Gate 2 remains binding.
Full exact projection parity against current main is separately triggered
on benchmark-only #1730; final exact HEAD CI and preflight pending.


### CIDA-C final acceptance and post-merge benchmark — 2026-12-10

Owner Gate 2 approved; merged #1720 at
`0f0186e29acd2880ecb529773bf821520bb7d9f3`, exact accepted HEAD
`f97757e55dcfc7f599489e4b47f3909d2bb9cb3c` (10/10 workflows PASS,
identical merged tree). Full parity #1730: 6957 exact projections identical;
L0 204, L1 4488, L2 2188, L3 77. Final isolated replay #1732 of the same
34 STM32H7 B2 L1-to-L2 qualifications: head
`ae60eb1b874714eacfc8f2891de70ceedaa68ede`, run 48502732205, job
149000816431, 7/7 workflows PASS; exact tree equals merged #1720.
No live publication or production data change by the benchmark.

| Benchmark | Product (s) | Research (s) | SQLite wall (s) | Product / Research tests |
|---|---:|---:|---:|---:|
| #1727 original | 266.44 | 935.49 | 1263 | 157 / 335 |
| #1729 intermediate | 234.60 | 664.30 | 960 | 157 / 323 |
| #1732 final | 198.42 | 541.56 | 796 | 157 / 323 |

Observed wall reduction 467s (37.0%); different hosted runners preclude
attributing the full reduction to the implementation. #1732 mode all,
no exclusions, cache mode write. Cold/warm fixture byte equality,
wrong-producer rejection, multi-vendor Git scope, source-key invalidation
and Runtime-independent key PASS. Hosted warm-hit timing and actual
Microchip admission benchmark remain unverified.

## CTD-01 — Catalog test responsibility decoupling

Owner approved bounded implementation following CIDA-C. Reuse the existing
planner, Publisher, qualification registry, pytest and artifact mechanisms.
Two dimensions: reviewed manufacturer/family ownership and R (research),
Q (qualification), T (transaction/publication), P (Product consumer).
Mixed tests belong to all applicable roles; unknown inputs stay shared.
No production qualification, schema, Engine, Runtime, deployment or hardware
changes; no new workflow or approval gate. Gate 2 remains owner-only.

M01: inventory exact SQLite repository test nodes and actual responsibilities;
retain unique negative contracts. M02: prove acceptance reuse against exact
source/evidence, reviewed code/test/dependency inputs, with
missing/stale/tampered evidence forcing the applicable checks. Owner decision
(2026-12-10): Catalog family-test acceptance reuse does not require identical
Python versions, OS/Runner images or installed distribution RECORD hashes.
The current CI must install its declared dependencies and pass affected and
shared regression. Existing Git delta rules retain full fallback for changed
shared code, test/dependency declarations, unknown inputs or projection drift.
Runner metadata remains diagnostic provenance; exact component promotion
and unrelated product CI policies are unchanged. Do not add one-off
environment reconstruction or a new workflow/gate for Catalog research. Existing
component receipts prove the Catalog artifact, not independent research
acceptance for a changed component. M03: separate repeatable generic
transaction contracts from current publication integrity and qualification
checks; preserve real publication and necessary current data checks.
M04: integrate responsibility with existing multi-vendor delta planner,
including mixed changes and conservative full fallback. M05: benchmark
the same H7 workload (796s baseline, aspirational 300s) and exact parity.

AC01–AC10: R/Q/T/P ownership; accepted-evidence reuse; affected exact
qualification; transaction routing; invalidated-evidence/full fallback;
L0–L3 and execution boundary; full exact projection parity; actual H7
benchmark; multiple manufacturers; synchronized exact-HEAD CI and Gate 2.
Timing targets are measured aspirations, not permission to weaken tests.

### CTD follow-up — Exact ICPN delta validation (proposed scope)

Owner direction (2026-12-11): use Existing First and Delta Verification in
AGENTS.md. Manufacturer and Family are routing/ownership information, not
automatic obligations to retest their entire accepted populations. For an
additive admission, validate the new or changed Exact ICPNs and actual
affected dependencies; reuse still-valid accepted qualification evidence for
all unaffected ICPNs, including others in the same Family. Keep applicable
shared integrity, publication, consumer and safety contracts. A new Brand or
Family is not inherently an unknown dependency.

Observed blockers at baseline 0fad2c1c8650:
the existing family-delta planner rejects added paths, changed Family
inventory and qualification index/ownership changes for scoped reuse;
some Catalog workflow steps execute unrelated vendor checks unconditionally.
Existing pytest module exclusions alone do not establish per-ICPN selection.
Do not remove conservative guards without proving ownership and evidence.

Acceptance scope after CBO integration:
1. Reuse the existing Production/Qualification manifests, Registry, CTD
   planner, accepted-evidence verifier, tests and Publisher. First inspect
   actual test granularity and remove redundant historical replays where
   already accepted; minimally repair demonstrated routing gaps.
2. For FAMILY, NEW FAMILY and new Manufacturer admissions with proven
   independent dependencies, validate only added/changed or genuinely
   affected Exact ICPNs plus applicable shared contracts. Demonstrate that
   unaffected same-Family and foreign-vendor qualification tests are not
   replayed. A new algorithm invalidates only evidence actually affected by
   the changed implementation; unresolved ownership or evidence retains
   safe fallback.
3. Keep one bounded admission PR and one effective acceptance cycle, with
   existing candidate artifact publication and trusted-main promotion.
   Verify unchanged existing identity/qualification results and global
   integrity; no change to Catalog Levels or execution authority.
4. Exercise actual known additions, dependency change, missing/tampered
   evidence and unknown-input negative controls using existing verification.
   Report actual selected/executed tests, reused evidence, LOC delta and
   any unverified cases; do not claim scope isolation from a green CI alone.

No new framework, parallel registry, workflow, approval gate or statistics
report. Default zero new files. DQ-04 remains closed; no Provider migration
or Qualification architecture expansion. No deployment or hardware work.
Gate 1 was approved after CBO integration; Gate 2 remains owner-only.

Initial implementation: explicit responsibility map for all current SQLite
repository test functions, mixed-role markers, unknown shared fallback,
collection counts and inventory regression. The #1757 implementation computes the
Exact ICPN delta from manifest-locked CSV rows, including every source field.
New Family and Manufacturer paths require verified descriptors, source bytes
and Qualification ownership from both Git snapshots. An additive Qualification
index may add only newly admitted Family owners; old owner edges and packet
locks remain checked. Before test reuse, CTD compares the complete record and
qualification projection of every unaffected Exact ICPN, including those in
the changed Family, and requires the accepted baseline receipt. Publisher,
shared Catalog integrity and unreviewed tests continue to run. Unknown,
shared, removed or unverified inputs retain full fallback. Hosted acceptance
for this implementation remains pending.


CTD-01 M03 first bounded fixture experiment: generic concurrent-reader,
customer/official coexistence, link/rollback, local-batch management and
Product update/recovery tests use a representative canonical-row SQLite
baseline (all present manufacturers and L0–L3 plus original exact seeds).
Only the isolated fixture import substitutes the manifest loader; real
Publisher stage/publish/export, Product install/rollback/recovery, evidence
checks and assertions are unchanged. Full manifest/qualification parity,
data-only publication and exact qualification tests still use the complete
Catalog. No new test exclusions or reuse authorization. Verify hosted
results and measured durations before extending the experiment.

First fixture experiment accepted at e53469559cf46755e6854ba52f5f786972d20679:
2/2 hosted workflows PASS (SQLite 48507440191/job 149016941274).
Product 157 tests/227.83s; Research 324 tests/385.52s; workflow wall
672s. Catalog restored from cache, so not equivalent to #1732's new-input
H7 publication. Five originally targeted generic tests no longer appear
in the top 30 Research durations; exact individual timings unavailable.
This is a test-implementation checkpoint, not the H7 acceptance benchmark.
Extend the representative baseline to four reviewed generic L1
publication, actor/parent, local namespace/rejection and customer-link
contracts. All assertions retained; full manifest and exact qualification
regressions remain unchanged.

## DQ-01: data-driven source qualification

The Engineering-only index is `data/device-catalog/qualification/manifest.json`.
It binds each admitted manufacturer/family to one reviewed JSON descriptor.
The Production ICPN Manifest continues to own identity; descriptors reference the
existing exact evidence and profile/geometry inputs instead of copying identities
or becoming a second authority. The same provider implementation feeds the
existing Programming Qualification Registry. The two migrated cohorts are
LPC111X (ROM IAP with bounded NoInit source evidence) and STM32F2 (locked
single-bank STM32F2x profile). The two evidence validators retain the original
normal-operation limits and do not add an executable programming path.
The LPC111X descriptor also retains the exact three-part supplement merged in
#1741: 47 L2, 34 retained L1 at the synchronized baseline.

When an existing evidence method covers the change, update the family descriptor
and its reviewed inputs, plus the Production ICPN source only if identity
changes. New supported Family instances using an existing method need only an
index entry and data; new operating rules must be reviewed in code.
No permissive fallback, pattern-generated Exact ICPNs, or runtime provider
registration is introduced. Controller Product consumes the same SQLite
projection; L3 and the separate execution authorization remain unchanged.

CTD-01 recognizes the reviewed local inputs of these two families. Changes to
the index, shared code/inputs, missing accepted baseline evidence or unknown
ownership fall back to the existing full checks. One-time migration acceptance
uses `catalog/tools/catalog-family-delta.py parity --base <trusted-base-sha>`;
keep the current focused Exact ICPN and publication checks, not a historical
replay in routine CI.

## DQ-02: migrate the existing LPC11Ux cohort only

One descriptor binds the existing 22 reviewed LPC11Ux ICPNs to the existing
ROM-IAP projection (LPC11UXX 16, LPC11U2X 6). The descriptor references the
original locked ordering and qualification packets; the exact-row validator
preserves revision, pin, SRAM, geometry and operation limits. The index
allows an explicitly listed additional canonical family only for this
exact-cohort method. All claims must match the evidence, be unique, and
refer to existing canonical families. Legacy LPC11U24, other families,
Catalog Levels, Product projection and execution authority are unchanged.

CTD-01 may scope an existing reviewed LPC11Ux input to both its canonical
families only after independent baseline-receipt and unaffected projection
checks. Changes to the common loader/index or unknown input still use full
regression. No new workflow or historical replay is added.

## DQ-03: Qualification dependencies and a bounded LPC81X data-only migration

The existing Qualification manifest owns the migrated Family and descriptor
edges. The Registry and CTD share the checked manifest/descriptor reader.
CTD compares the roles and complete owner sets from both Git snapshots and
verifies the corresponding locked evidence. It does not trust an owner set
asserted solely by the candidate. An index/schema edit, changed dependency
set, unresolved lock, shared or unknown change takes the conservative path.
The Canonical Production manifest still owns Exact identity and must verify
its own CSV when it is also a Qualification dependency. Existing Research
reuse needs unaffected exact parity and the independent accepted baseline;
DQ-derived scope does not exclude Product modules. No workflow was added.

Exact ROM IAP has two explicit evidence encodings, not two programming
algorithms. Both use the canonical exact join and bounded uniform-sector
projection. The existing locked tables admit seven LPC81X records; the
ambiguous XSON16 remains L1. The safe Flash window starts at sector 1;
the LPC11U24 legacy record and all physical/authorization contracts are
unchanged. Review evidence and Profile identity first, edit the descriptor
and existing index, then run the existing family-delta self-test, exact
projection parity and applicable Catalog checks. A new index entry executes
the full Catalog suite on first admission; a later in-place update may be
eligible for the existing family-local workflow. Qualification data does not
grant execution permission.

## ICPN Expansion Classification

Use the following engineering change classes in ICPN requests, Gate 1 scope, WBS,
PR titles and agent handovers across all manufacturers. Classify against the
current accepted implementation and exact evidence, not the commercial family
name alone.

| Case | Standard term | Definition | Implementation scope |
| --- | --- | --- | --- |
| A | **FAMILY** (Existing Family Expansion) | The applicable Family Qualification already exists; the existing programming and qualification methods fully cover the new exact ICPNs. | Extend reviewed identity/evidence/qualification data as needed; no new implementation code. |
| B | **NEW FAMILY** (New Family Integration) | No applicable Family Qualification exists yet, but the existing programming and qualification methods can fully and safely express the new Family. | Add or update reviewed descriptors, manifest and evidence inputs using existing providers; no new implementation code. |
| C | **NEW ALGO** (New Algorithm Integration) | Existing programming or qualification methods cannot fully and safely express the required behavior, whether the commercial Family is existing or new. | Justify the minimal necessary implementation addition or extension under the existing Gate 1 process. |

Determine whether the existing methods cover the required behavior first. If not,
use NEW ALGO; otherwise use FAMILY when an applicable Family Qualification exists,
or NEW FAMILY when it does not. If evidence is insufficient, defer classification
until the applicability gap is resolved; do not infer support from a family name,
shared algorithm or configuration file alone. A missing exact record by itself
is not a new algorithm. Tests may be updated where necessary in any class.

These classes describe engineering work, not L0–L3 levels. Exact identity,
source evidence, bounded operations, qualification, independent execution admission
and physical verification requirements remain unchanged. Existing Gate 1/Gate 2,
Catalog reporting, statistics and database schema are unchanged. Use existing
CTD/CBO routing for affected dependencies and conservative fallback; the class
alone grants no test exclusion. A descriptive PR title may use `[ICPN][FAMILY]`,
`[ICPN][NEW FAMILY]` or `[ICPN][NEW ALGO]`. DQ migration of existing qualifications
is not a new ICPN admission or a level promotion.


## GC-01–06 — Git-native Catalog Architecture Simplification (2026-12-12, proposed)

**Owner direction:** accepted IC data belongs in the formal Git Catalog. Add or
update accepted Exact ICPNs as ordinary data changes. Build the Product SQLite
when packaging, not when deciding whether historical IC qualification is valid.
The purpose is to remove unnecessary engineering work, not to optimize another
layer of CI. This section is the bounded implementation plan; its Draft PR is
not Gate 2 approval or permission to deploy. Implementation follows the existing
Gate 1 contract; a material scope change requires revised Gate 1, not additional
approval gates.

### Fixed objective and architecture

```text
Research / official Evidence -> affected Exact Qualification
    -> reviewed Git data (identity + accepted result + locked evidence)
    -> protected main -> existing Publisher / Package Build
    -> Product SQLite v5 -> Controller-side consumers
```

Git is the durable authoritative source for accepted engineering facts. A
qualification outcome is accepted data, not an ephemeral CI cache entry.
Keep the existing Production Manifest and exact identity sources; retain
Research evidence, reviewed Family descriptors, existing Profile/Geometry and
Evidence Lock definitions. Add only the missing durable accepted qualification
representation, reusing existing fields/validators. Do not confuse current
data-driven method descriptors with accepted outcomes. Use Manufacturer + Exact
ICPN as the unique key; reference shared profiles/evidence instead of copying
large identical payloads. Prefer reviewable, deterministic manufacturer/family
text records (JSON/CSV) within the existing Catalog hierarchy. Choose exact file
layout after GC-01; no parallel authoritative store, duplicate identity
inventory, new Registry, planner, framework, database service or permanent
compatibility layer. Do not commit SQLite binaries as the canonical database.

Daily operation: absent key -> insert after evidence validation; identical
record -> no-op; existing key -> validate changed fields and actual dependencies,
then replace the accepted result; conflicting/unproved change -> reject the
affected publication. Authorized correction, downgrade or removal must be
possible without silently granting execution or discarding L3 protection.
Ordinary data-only batches use the existing PR/review process; no per-IC owner
gate and no new approval stage. Changes to shared algorithms/Engine/evidence
must update, requalify or explicitly revoke the materially affected results
before they can be consumed. Do not infer applicability solely from a Family
name or CFG existence. Git history records prior accepted values.

### Baseline and reuse

Planning baseline: main `abf98fb17561415ee760f6b4228c5432ab3f2fe4`
(#1768); Production Manifest contains 57 sources / 6,972 rows. Prior accepted
snapshot reports 77 L3; verify this and the full accepted projection against
the actual baseline at implementation. [#1763](https://github.com/physicslu/plasma/pull/1763)
remains an unmerged Draft (remote HEAD
`ab14940b50412878c5bef443308378ffce7cb325` at planning time); R04 remains
BLOCKED under that design. Reuse the reported 38 targeted and 6,934 dependency
proofs only after checking their exact input/evidence bindings; local work
not pushed is not hosted CI acceptance. Do not rerun them merely to create
new receipts. Reuse relevant security, projection and SQLite transaction fixes.
Do not merge #1763 as a prerequisite or automatically cherry-pick its entire
implementation. Coordinate with the owner before abandoning or changing its
branch. See [CI postmortem #1769](https://github.com/physicslu/plasma/issues/1769).

The baseline Product SQLite is a redacted projection, not complete engineering
authority. A one-time conversion must bind each accepted result to its
trusted provenance and original evidence; recover full engineering fields
from accepted sources where needed. Do not invent absent evidence, derive
L2/L3 from a projected level alone or re-stamp unchanged records. Any gap must
be identified precisely; reuse valid evidence and fill only actual gaps.
If an essential source is unavailable, retain the last valid product and
report the bounded gap; never fabricate acceptance. No general full-catalog
requalification merely to perform conversion.

### Bounded implementation sequence (one integrated Draft PR)

| ID | Work | Required result |
| --- | --- | --- |
| GC-01 | Inventory existing identity, qualification, profile and evidence formats; trace all actual Publisher and downstream CI entrances; measure baseline source/test/CI LOC. | Identify precise reuse/deletion targets, accepted data format and migration inputs. No additional architecture report loops. |
| GC-02 | One-time accepted-results conversion to Git using verified baseline and original locked evidence. | All baseline exact identities, qualifications, display and provenance reconcile, including 77 L3; no unsupported promotion. Durable evidence independent of expiring Actions artifacts. |
| GC-03 | Reuse existing qualification validators for add/update/no-op and corrections. Validate actual data delta against trusted base and affected shared dependencies before Provider initialization. | New/changed Exact qualification only; reject forged level, conflicting identity, invalid evidence or unauthorized L3 changes. No per-manufacturer hardcoded pilot. |
| GC-04 | Simplify the existing Publisher and package integration to read accepted Git data, perform integrity/reference checks, project and write SQLite. | Clean checkout with no historic CI Catalog artifact produces a complete Product v5 snapshot, zero Provider qualification during export. |
| GC-05 | Run normal applicable hosted CI and end-to-end acceptance, not special scope injection. | Real measured new/old qualification calls, cold build, update, no-op, changed shared dependency and negative cases; actual consumers pass. |
| GC-06 | Delete superseded code, scripts, paths and tests; preserve unique current safety and transaction contracts. | No parallel legacy publication path. Report production/test/CI/tool/docs additions, deletions and net LOC plus data size separately; final exact-HEAD CI and existing Gate 2 preflight. |

GC-01 is part of execution, not an extra owner gate. Follow the sequence
without repeatedly seeking permission for in-scope work after Gate 1.
Keep a concise checklist and actual evidence in this PR; do not redirect
the work to unrelated NXP expansion, general CI optimization or another
architecture project. Stop only at the existing Gate 2 boundary or a concrete
unresolvable blocker. Report the precise blocker and least-burdensome safe
resolution rather than reopening settled decisions.

### Changes and deletion disposition

- Reuse `catalog/catalog_engineering_repository.py` validation, existing
  Qualification/Provider logic, evidence sources and Product projection.
  Simplify `publish_product_catalog()` and `export_product_snapshot()` so
  the daily package build does not create a temporary engineering DB to
  requalify accepted records or call the default full Registry. Review
  `publish_staged()` / manifest import and remove only superseded publication
  paths; preserve any independent live responsibility.
- Reuse `controller/storage/src/plasma_web/catalog_sqlite_repository/` v5
  writer/readback, integrity, atomic no-overwrite publication and existing
  installation admission. Preserve direct L3 configurations, Family Ready
  anchor, Provider/Engine/Profile applicability, execution denial and
  independent runtime admission; do not change Controller/Manager/Web/PPU
  contracts, local profiles, packaging ABI or product schema without a
  demonstrated necessity and revised scope.
- Inspect `controller/packaging/tools/control-station-runtime.py`,
  `tools/ci/component-artifact-cache.py`, `catalog/tools/catalog-family-delta.py`,
  actual workflow callers and test fixtures. Remove prior-Artifact/Receipt
  chaining as a prerequisite for accepted qualification, obsolete
  CTD/exact-scope test machinery, duplicated Publisher invocations and
  routine historical positive requalification once replaced. Retain real
  software cache, release provenance, data integrity, route locks and
  relevant current/negative CI. Build Key remains a build input fingerprint,
  not qualification validity. No permanent path exemption list.
- Review the #1768 one-time dependency query and its test/CI registration;
  remove when demonstrably superseded. Keep existing data-driven method
  descriptors and original source evidence. Do not delete hardware evidence
  or L3 anchors, weaken raw source/lock checks or use file names as proof
  of unchanged applicability. Retain actual affected-dependency validation;
  a pure projection or reporting change is not a qualification change.
- DELETE -> SIMPLIFY -> REUSE -> REPLACE -> ADD. Target net production-logic
  reduction, not a fabricated LOC quota. New framework/Registry/planner/
  database service = 0; default no new workflow and no new implementation
  files unless an evidenced gap requires one. Do not add dual paths for
  backward compatibility. A standalone Catalog package is not required for
  this change; keep the existing package/installation interface.

### Definition of done — functional evidence, not CI proxies

1. On a clean checkout of the accepted Git data, without restoring any
   historical Catalog Artifact, run the real package Publisher. All exact
   data, profiles, display and L3 anchors match the accepted logical
   snapshot; preserve per-record provenance. SQLite bytes need not be
   identical if audit metadata differs. Registry/Provider qualification
   executions during publication = 0, including subprocesses.
2. Use a real one-Exact additive case (e.g. the #1763 U3 candidate, if still
   absent and evidence valid). Independently observe new distinct Exact
   qualified = 1, unaffected old distinct = 0, cumulative unaffected old
   calls = 0, reuse = 100% of unaffected accepted results. Count actual
   constructor/applicability/qualification paths, not post-init filters or
   planned sets. Repeated validation of the same new IC must be reported
   separately; minimize redundant work. No pilot name or count in logic.
3. Exercise a real existing-record update/level promotion with its evidence,
   identical reimport (no qualification), and a bounded shared dependency
   change (only genuinely affected qualifications). Unknown impacts fail
   closed; unrelated unchanged results remain accepted. Distinguish
   qualification from reading, hashing and validating stored data.
4. Reject duplicate/ambiguous identity, forged result or evidence, invalid
   reference, unauthorized L3 or execution claim, missing Family Ready
   anchor, stale concurrent approval and incomplete/corrupt SQLite. Data
   integrity and actual safety checks are not expendable optimization.
5. Normal applicable exact-HEAD CI on the full integrated path passes;
   no injected test filters masking Provider startup, no historical artifact
   dependency for Catalog data, no claims based solely on Cache HIT,
   isolated fixture or workflow count. Report real new/old/cumulative counts,
   qualified scope, reuse, export result, LOC and concrete deletions.
6. Document final source-of-truth layout and everyday add/update commands
   in this existing architecture document. Remove superseded temporary
   migration/diagnostic mechanisms. Gate 2 READY only after full applicable
   acceptance and current rulesets/review/mergeability checks. R04's
   underlying dependency is eliminated only after independent cold-build
   proof, not by renaming or declaring it closed.

**Exclusions:** no merge without specific Gate 2; no deployment, hardware,
Codex, engine upgrade, runtime change, unrelated IC expansion, new production
service, broadened write permissions or safety waiver. Use ChatGPT Direct.
No side project or extra gate. This is a design/work plan in a Draft PR;
observed implementation results are still NOT_RUN.

### Git-native implementation layout and operator path

- `data/device-catalog/production/icpn-v1-manifest.json` and its locked
  sources still own Exact manufacturer identity. Under
  `production/accepted/<manufacturer>/<family>.json`, each entry links an
  Exact identity digest to its accepted qualification and display. Shared
  results and original-source bindings are grouped; no SQLite file is
  committed. The row's source revision is retained separately from the
  aggregate Manifest revision. New Exact orders carry a null
  `source_revision_sha256`; Git admission history, Exact identity, source
  ownership and locked qualification evidence establish their provenance.
  Keep that field unchanged on subsequent updates and promotions, including
  historical non-null stamps. Null is not a replacement digest and is
  displayed as absent. The aggregate Manifest revision and Product SQLite
  fingerprint remain independently verified.
- Original engineering evidence, the Provider's versioned locks, and raw
  Physical Compatibility / Family Ready sources retain their current
  authority. The ledger binds their original files, not substitute evidence
  invented from the Product projection. Catalog visibility never grants
  execution authorization.
  The historical SAML1X MCP identity source is a frozen projection of 12
  original manufacturer responses, independently replayed for its 122
  Exact orders, Base Devices and response SHA-256 digests. Its source bytes
  were retrieved from [original MCP archive A](https://github.com/physicslu/plasma/actions/runs/38348043707/artifacts/11790626653)
  and [original MCP archive B](https://github.com/physicslu/plasma/actions/runs/38357451545/artifacts/11793569461)
  and cross-checked with [the original replay receipt](https://github.com/physicslu/plasma/actions/runs/38839700821/artifacts/12020846682).
  The frozen Git identity source is retained independently from the live
  Catalog and cannot grant a new programming route or authorize execution.
- For ordinary admission, commit the actual engineering sources and affected
  accepted outcomes on the approved branch. From that clean checkout, run
  `python controller/packaging/tools/control-station-runtime.py validate-catalog-delta --base-sha <trusted-base-sha>`.
  The existing PR CI derives its base from the exact Git merge checkout.
  The canonical CSV/manifest and original source links establish Exact identity,
  independent of suffix or other orders' levels. A new manifest entry can
  reference an existing, hash-verified original source without rewriting it. Identity alone admits L0.
  For L1, reuse a documented base route or cite the independent version-pinned
  applicable route; L2 requires the existing method/Provider's exact reviewed
  result, and L3 still requires separately authorized physical evidence.
  Reconcile both sides of a method's locked cohort: only newly bound orders,
  row-local input changes, or orders affected by changed shared engineering data
  go through qualification. Unchanged results can refresh a verified file lock
  without recreating their qualification. Ambiguous or unproved ownership fails
  closed, never by replaying the historical Catalog.
- To withdraw an Exact order, remove its row from the locked canonical source
  and its accepted shard in the same reviewed Git change; if updating an
  existing manufacturer display profile, remove only that order's binding.
  The validator reports withdrawn orders separately, reuses unchanged results
  and rejects collateral source edits or any L3 withdrawal. Keep original
  qualification evidence in Git; this does not authorize a separate L3 change.
- To build the Product snapshot, run
  `python controller/packaging/tools/control-station-runtime.py publish-catalog --output <new-output>/product.sqlite3`.
  This reads committed Git inputs and writes the existing Product v5 format
  atomically without loading a software qualification Provider or restoring
  an earlier Actions artifact. A release artifact may be retained as a
  derived deliverable; it is not the authority for the next build.
