# PLASMA — Web / Frontend Engineering Contract

> Domain-specific contract. Read with [AGENTS.md](../../AGENTS.md) and [Common](plasma-development-common.md) for UI and frontend API work.

## Scope
- Web UI, frontend state, Web REST v3 client behavior, frontend build, lint and unit tests.
- Inspect actual controller/web manifests and implementation; do not assume a framework, WebSocket or undocumented Gateway endpoint.
- Preserve one-based Site identity, independent Site execution and explicit Erase/Program/Verify/Read semantics.
- Changes to backend REST schema or API also load [Manager](plasma-manager.md) and validate affected client/server compatibility.
- Use affected frontend tests and build checks. UI simulation does not prove real PPU or DUT operation.

## Web environment

Web project:

```text
controller/web/
```

Use `package.json` as source of truth for stack/versions. The project uses React + TypeScript and currently includes Next.js/Vinext and Vite tooling.

Normal checks:

```bash
cd controller/web
npm run lint
npm test
```

The Web Console must discover PPU/Site topology from canonical status rather than hard-code an eight-Site product assumption. Job requests send one-based `site_id` only.

Engineering Programming uses Web REST v3 Programming Asset routes. Browser source-input terminology must not be confused with the Normalized Image carried by Protocol v3.3.

Do not assume production Z2 needs Node.js, npm, or the development server merely because the integration host uses them for development/build/demo work.

## Current Web contract boundaries

- Web stack includes React/TypeScript plus Next.js/Vinext and Vite tooling; inspect `package.json` before stack assumptions.
- Web REST v3 and Protocol v3.3 are canonical-only development contracts; there is no legacy compatibility requirement.

## Managed Programming (EMode / PMode) — normative

Managed programming uses **one Manager-owned canonical Batch engine**. EMode limits the
Target Set to one PPU and one or more Sites; PMode accepts multiple PPUs and Sites.
The Browser is a selection/observation UI, never the Job scheduler.

Console → same-origin BFF → Manager Registry/Fleet/Programming Route →
Manager-issued Start ID → **one** canonical `POST /api/programming/batches`
(`targets:[{ppu_alias,site_ids}]`) → per-Site Manager plan/Job/Receipt →
PPU Runtime → Provider/FPGA/DUT.

- Registry Alias routes requests, device PPU ID is display identity. Manager Fleet
  determines actual Sites and interfaces. A Site is accepted only when enabled,
  idle, compatible with the IC Profile and authorized; Site count alone means
  nothing. The Manager/PPU repeat admission independently of the Browser.
- Image or canonical Bundle v3 is locked as one Batch-wide source. Each Site
  receives its own plan, Resource Set/Job Binding verification, PPU lease,
  terminal Receipt and SAFE_OFF result. Different resource identities are
  activated only through the existing controlled B1/B2/B3 path.
- Both modes use one ordered `operations[]` E/P/V programming Job, never the
  legacy `flash_cycle` as a Managed PMode default. EMode READ is a separate
  per-Site Job. Valid Erase-only takes the qualified Profile Flash range
  without an Image. Erase + Verify without Program is invalid.
- The Manager issues an immutable Start ID before the exactly-one Batch POST.
  Lost replies are held for read-only reconciliation and NEVER re-submitted.
  The Manager Journal is authoritative, not a Browser queue. A Manager Batch
  ID allows reload-safe GET/status observation; the Browser must not claim a
  new Job, release unknown writes or invent SAFE_OFF from an HTTP success.
- The Manager owns Retry (0..5 eligible confirmed FAIL attempts only), Stop
  Policy (never or N failed Sites) and ABORT/Stop Queuing. A Stop does **not**
  cancel an already admitted PPU Job. `OUTCOME_UNKNOWN` latches the affected
  PPU, blocks blind resend and requires controlled reconciliation.
- PMode retains Facility → PPU → Site Production Set/Batch Selection, Site LEDs,
  PASS/FAIL/Yield and Factory Log. EMode retains its engineering diagnostics,
  per-Site READ and Engineering Job Log. They share backend truth, not screens.
- **Real Manager Batch Repeat** is Manual Repeat v1 (1–10000 Cycles per Site);
  the retired standalone PPU Batch runtime (U10) was never physical qualification.
- Browser/Playwright and Mock PPU results are Host-only. Historical
  Site 1 2MHz/LA2016 and Site 2 real HIL evidence remain historical;
  multi-PPU/multi-Site v2 physical qualification is NOT_RUN.
- E Mode progress displays each selected Erase / Program / Verify stage per
  Site: waiting gray, running with a one-second breathing animation, completed
  green, failed red. Reduced-motion preference disables animation. No Flash
  percentage or progress bar is shown; terminal verdict still requires the
  Manager Receipt and SAFE_OFF evidence. P Mode retains its existing single LED,
  status mapping and UI polling.

Gate 1 implementation: Draft PR #1428. Gate 2 merge/deployment requires its
current HEAD CI/Ruleset readiness and explicit owner approval; no hardware
operation is implied by this document.

## Web validation commands

```bash
cd controller/web
npm run lint
npm test
```

## EMode Single PPU Programming — Operations, Read Memory, Programming Source (2026-11-11)

- **Section numbering is the same in EMode and PMode**: `1. SYSTEM SETUP & TARGETING`, `2. PROGRAMMING JOB` (fields `2-1. Target IC`, `2-2. Programming Source`, `2-3. Operations`, `2-4. Batch Policy`), `3. LIVE SITE STATUS` and `4.` the mode's Log (`ENGINEERING JOB LOG` / `FACTORY LOG`). Every chapter title is rendered by the shared `OperatorPanelHeader` (number + title + meta), never by CSS generated content, and carries exactly one number. The sub-item rule has one owner, `PROGRAMMING_JOB_SECTION` in `ProgrammingJobPanel`, so the two modes cannot diverge again. PMode keeps its own Site presentation: the Production Site Selection tree stays inside chapter 1 and its name is in the chapter meta line. The Programming Job label column is **shared by both modes**: 180px (160px below a 700px EMode container, stacked below 480px and below a 760px viewport). The old 128px column was kept for PMode while its labels were `N.`; with `2-N.` labels `2-2. Programming Source` is 159px wide and overlapped its control by 23px in PMode, so the column has one value and one owner. Every other field metric (padding, row gap, label and control typography) is the shared Operator UI value. The IC picker keeps its EMode size (40px, 12px text). In both modes the Source selector, file picker, details and hint stack in the control column and the Source selector uses the Operator control tokens (32px, 10px).
- **Operations** are exactly three checkboxes, `E Erase`, `P Program`, `V Verify`, all checked by default and freely combined. The whole selection is sent as one ordered `operations` list and runs as ONE programming Job (never `flash_cycle`). An Operation no Programming Route declares is unchecked and disabled. No selection, or Erase + Verify without Program, disables Start with an explicit reason.
- **Erase only** needs no Programming Image; it erases the Flash range of the Programming Profile.
- **Read Memory** is its own block and button (Start Address, Length, status, Bytes Read, SHA256, binary download). It is an independent Job: not a checkbox, not part of the programming Batch, not counted in its PASS / FAIL / Yield and not subject to its Repeat / Retry / Stop Policy. Since U2 it is submitted as its own one-Site, one-Cycle Manager Batch (`operation: "read"`, Retry 0, Repeat 1); the single plan + run is retired. Only the Profile Flash range can be read. The binary comes from the Manager through the same-origin BFF and is re-hashed against the receipt before it is offered; the Browser never contacts a PPU.
- **Programming Source** is `[ Project ] [ Quick Programming ] [ Programming Image ] [ Bundle ]`; `image` is the default. Project and Quick Programming are described below. The picker shows the real file name (clipped, full name as tooltip), size and format, and `Change...` to re-select; no local path is shown. Switching the Source clears the file, the run and the plan state and submits nothing.
- There is **no standing PROGRAMMING PLAN panel** and, since the 2026-11-12 cleanup, no BATCH ATTEMPTS table and no standing run view in EMode. Start still locks the inputs and runs the Backend plan; Plan ID, Route, Source, Operations, Range, Resource SHA256 and Job Binding SHA256 are written to the Log.
- **The Log is the only on-screen operation record** in both modes. Removing the duplicated UI removed no evidence: the Manager keeps the complete Run / Job / Receipt, and `programmingRunLogLines` writes the traceable summary to the Log — `[RUN]` (verdict, reason, Run ID, Job ID, PPU / Site, SAFE_OFF, attempts, auto retry), `[STEPS]`, `[RECEIPT]` (Job ID, planned and observed Operations, Range, Resources Reused / Activated, verified bytes, Readback / Resource / Job Binding SHA256) and `[EVIDENCE]` (Site interface, with the Mock label). The whole JSON Receipt is never rendered back onto the page; `Download .log` exports the record. PMode writes the same lines per Site, plus `[SITE] … <note>` for a Site that was blocked, stopped or cancelled before any Job.
- **Repeat** is 1–10000 Cycles per Site (Manual Repeat v1), with Replace IC each Cycle (default) or Same-IC Debug.
- **Retry** (0–5) and **Stop Policy** (`Never` / `1 failed Site`) are sent with one Batch request; the Manager alone decides whether another attempt is submitted ([contract](../architecture/emode-batch-retry-stop-policy-v1.md)). The Browser has no retry loop. The stop button is **STOP QUEUING**: it never cancels a running Job. Batch Summary KPIs follow [Batch Statistics v1](../architecture/unified-8site-scheduler-repeat-work-order-v1.md) §4.2 in both modes (Replace IC: IC KPIs with YIELD; Same-IC Debug: Cycle KPIs with CYCLE PASS RATE and no YIELD; `N/A` without a settled Cycle). Site final outcomes, Cycle counts and cumulative Job / Retry attempts are separate numbers (`[RESULT]`, `[STATISTICS]`); every settled Cycle of a Repeat Batch is logged from the Manager's Cycle History by cursor (`[CYCLE n/N]`, `[RECEIPT]`). Verdicts and Cycle counts are the Manager's (U9): the Manager accepts a PASS only with its full receipt proof, so the Console keeps no second receipt check; it only refuses a record that names another PPU, Site or Batch (`ATTEMPT_IDENTITY_MISMATCH`).

### Configs, Projects, Quick Programming and History (#2052)

- **Config** is the page name of a Programming Profile revision with its Job settings. EMode has the Config Editor in field 2-1 (tab `Job Settings`: FPGA Image, Operations, Completion, Job Retry); PMode only selects. A Config with Job settings decides Operations, Completion and Retry: the page then shows them and does not let them be changed a second time.
- **A Config brings its Route.** There is no Route menu. A customer Route is offered in the Config list and stays marked `CUSTOMER / NOT QUALIFIED`. A Config or Route that is gone stays selected and blocks START; it is never replaced by the official one.
- **A Config that names an FPGA Image runs only as a Project** (`PROJECT REQUIRED` elsewhere), because only there the Manager checks that Image.
- **Project** is one file (`.plasma`) that the user keeps. EMode: New, Open, Save, Save As. PMode: Open only. The Manager makes and checks the file; the page never reads its content. Browsers with the Save File Picker write to the chosen file; others download it. New firmware in an open Project blocks START until it is saved (`PROJECT NOT SAVED`).
- **Quick Programming** needs the exact ICPN and the firmware; the Official Config decides everything else and no Project is saved. Without an Official Config it is blocked (`NO OFFICIAL CONFIG`).
- **History** (EMode) reads the Manager's Programming records of one UTC day.
- Code: `runSetup` in `operator-ui/programming-project.tsx` is the one place where both modes decide what runs. Manager contract: [Configs, Projects and Quick Programming](plasma-manager.md).

Programming Profile v2 Phase 3: EMode shows the Profile Selector and Editor inside Programming Job field 2-1 (below the Target IC; numbering unchanged); PMode shows the Selector only (select / view / execute). Both send only a saved revision reference and an explicit Completion Policy with the Batch. The BFF relays `/api/manager/programming/profiles[/{id}]` (GET without capability; POST / PUT / DELETE with the same-origin check and the maintenance capability of the declared `ppu_alias`). Contract: [Programming Profile v2](../architecture/opf-programming-profile-v2-provider-neutral.md).

### Phase 1B candidate BFF SSE read admission

`POST /api/manager/events` establishes an SSE-only read session using a
separately provisioned high-entropy `PLASMA_CONTROLLER_SSE_READ_TOKEN`
(32–128 base64url characters, distinct from the Manager service token).
Send it as a Bearer header with the exact same-origin Origin. No account,
cloud dependency, URL secret or maintenance authority is introduced.
The response issues a 15-minute signed HttpOnly, SameSite=Strict cookie
scoped to the events route (Secure on configured HTTPS); the browser uses
native EventSource on `GET /api/manager/events` after admission.
Local HTTP is supported only on loopback; a remote browser requires
`PLASMA_CONTROL_STATION_PUBLIC_ORIGIN` configured to the canonical HTTPS
origin. Both SSE credentials are required, otherwise the route is disabled
(503). Cross-origin requests, missing/expired/altered sessions are denied.
The BFF substitutes only its server-side Manager SSE credential and streams
without buffering, aborting on disconnect, cancellation or session expiry.
Existing REST reads/writes and maintenance cookies remain unchanged.
Phase 1C owns browser admission UI, reconnect/credential renewal and snapshot
consumption; no production UI or deployment configuration changes here.

### Phase 1C — shared Controller live observation (candidate)

The Console has no control for this: no installer provisions the two SSE
credentials, so an installed product observes by REST polling. A client admits the
SSE read credential via the Phase 1B POST endpoint. One native EventSource per
browser tab is shared across EMode/PMode and observes only `fleet`, `batch`,
`cycle`, and `resync` invalidations. The credential is held only in tab memory
for renewal after 12 minutes; the optional sessionStorage marker records consent
only, never authority. A reload may reuse the unexpired HttpOnly cookie; a
reloaded tab without the credential must re-admit when the session expires.
Manual disable closes the stream and clears local consent, not the server cookie
before its normal expiry. No token is put in a URL, bundle, or persistent storage.

A valid initial resync wakes observers for fresh REST snapshots. A revision
captured before each read preserves invalidations during in-flight reads;
concurrent events coalesce, and each observer has at most one read in flight.
Connected observers reconcile at 30 seconds; unconfigured/disconnected/failed
observations use their existing REST intervals. EventSource errors close the
connection and retry with bounded exponential backoff (at most five consecutive
failures), then use REST until explicitly re-enabled. Batch, Cycle, and Fleet
REST APIs remain authoritative; durable Cycle History uses its existing cursor.
The observer never reissues Start, Continue, Stop, or Read commands. Selected
PPU platform/maintenance polling and local UI clocks remain unchanged.

No PPU-side change, new dependency, deployment, or hardware qualification.

The Worker-based local development runtime loads the two SSE secrets from an
ignored `.dev.vars` file (or its existing local secret facility). The Node
standalone product reads its process environment at runtime. Do not put secrets
in Vite public defines, committed configuration, or build artifacts. Mock CD
uses randomly generated disposable credentials; it removes its dotenv file on
cleanup. Native Installer qualification remains separate from Mock CD.

### PUI-03: Programming domains and Log views

PMode and EMode Programming select only enrollment-classified physical PPUs; Mock Demo (`/fleet/mock`) selects Mock PPUs only. Unknown classifications are excluded. EMode's Overview, PPU management and diagnostics retain the full inventory; Mock Runtime Settings is exposed only in Mock Demo. The EMode START, Continue and READ paths refresh enrollment before submission, without replacing Manager authority or discarding unresolved transaction identities. Live Log starts at the Manager sequence boundary and History is explicitly requested within the common Log Panel. Clear affects the displayed view, never durable storage.
