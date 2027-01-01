# Site Safety Evidence v1

Status: implemented (Host-only). Root cause: 2-Site HIL 2026-11-23, Batch
`1d97a22a`, Site 2 Cycle 15, Job `job-20261123-004025-5406d009`.

## Problem

A C-3 Site Worker `run` that the ABI5 Adapter refused **before any hardware
access** (Root Site admission denied: `PROC_SCAN_INCOMPLETE:PROC_VISIBILITY_DENIED:…:MAPS:ProcessLookupError`)
was judged two ways:

* PPU Runtime (`site_manager._job_safe_off_proven`): safe, by the code prefix
  `TRANSPORT_DENIED:` → Reservation `RELEASE_SAFE_OFF_PROVEN`.
* Manager (`programming._verify`): no `site_worker_result` → `safe_off=None`
  → `SAFE_OFF_NOT_VERIFIED` → Cycle FAIL → `CYCLE_NOT_RELEASED_…`.

Neither side had structured evidence; the PPU trusted a string. The Root
census itself refused because ESRCH on `/proc/<pid>/maps` was not recognised
as a (confirmable) exit — fixed separately in `pl/hil/fpga_image_guard.py`.

## Statement (`plasma.ppu.site-safety.v1`)

Issued by `ppu_site_worker.SiteWorkerCore.run` (`_safety`) and returned
with the refusal (`{"ok": false, "error": <code>, "safety": {...}}`):

| field | value |
|---|---|
| `schema` | `plasma.ppu.site-safety.v1` |
| `class` | `PRE_HARDWARE_DENIED` (Adapter `TransportDenied`) or `FAILED_SAFE_OFF_VERIFIED` (`TransportFailed`, or an unproven verify-only/read receipt with SAFE_OFF observed) |
| `job_id`, `session_id`, `site`, `operation` | the Worker session's own Job |
| `stage` | `run` |
| `code` | the Adapter code (the refusal is `TRANSPORT_DENIED:`/`OPERATION_FAILED_SAFE:` + `code`) |
| `hardware_touched` | `false` / `true` |
| `safe_off` | `null` (not applicable) / `true` |

No other refusal (lease, `SITE_BUSY`, session, `OUTCOME_UNKNOWN_SITE_SEALED:*`,
unclassified Adapter exceptions) carries a statement. `site_worker_c3`
forwards it as `error.context.site_worker_safety` (never when
`outcome_unknown`).

A Job that a cancel or its time limit ended never reads the `run` answer
(#1956). `close_session` therefore returns `safety`: the last statement of
every Site of that Session, made after the operation and its SAFE_OFF check
ended. A Site on which nothing was started is `PRE_HARDWARE_DENIED` with code
`SESSION_CLOSED`; an operation that ended by itself with SAFE_OFF verified is
`FAILED_SAFE_OFF_VERIFIED` with the same code. A sealed Site, an unproven one
and an older Worker give no statement. The Runtime judges it with the function
below and puts it into the same context fields of the `cancelled` / `timeout`
error. The state of the Job does not change. SAFE_OFF says nothing about the
power or the content of the DUT.

### Statement of the Runtime: `before_session` (#2107)

The Runtime can refuse a Job before it asks the Worker for a Session, for
example `OPF_FLASH_DENIED:OPF_FPGA_IDENTITY_UNVERIFIED`. It knows that nothing
was touched (`hardware_untouched`) and releases the Reservation on that proof.
`plasma_server.site_worker` puts the same proof into the error of the Job:
`stage` is `before_session`, `class` is `PRE_HARDWARE_DENIED`, `code` is the
error message, `site_worker_code` is `RUNTIME_DENIED:` + `code`. There is no
`session_id`, because there was no Session.

It is issued only if the first and only attempt ended by itself and no Worker
call except `status` was made. A cancel, a time limit, a second attempt, a
refused or unanswered Session request and a failed safe shutdown carry no such
statement. It speaks about this Job only, not about the voltage at the pins.

## Judgment (one shared function)

`plasma_opf.site_safety.site_safety_class` is the one judgment (U9, 2026-11-23);
the PPU Runtime (`plasma_server.site_manager`, Reservation release) and the
Manager (`plasma_manager.programming`, Receipt) both import it. It trusts a
statement only when **all** hold; `tests/test_site_safety_evidence.py` runs one
contract table through both callers:

* `outcome_unknown` is exactly `false`;
* schema, class and a non-empty `code` with `site_worker_code == prefix(class) + code`;
* `site_worker_stage == stage == "run"`, or both `"before_session"` with class
  `PRE_HARDWARE_DENIED` and the prefix `RUNTIME_DENIED:`;
* statement and context name this Job, Site (int) and operation;
* `PRE_HARDWARE_DENIED`: `hardware_touched is false`, `safe_off is null`;
  `FAILED_SAFE_OFF_VERIFIED`: `hardware_touched is true`, `safe_off is true`.

The Manager additionally requires (`_job_site_safety`): the PPU echoed the
planned Job Binding (sha, Resource Set, Image asset, operations, range, Site,
PPU), Job state `failed|error|cancelled|timeout` equal in Job and result, exactly one attempt,
and Job/Site/operation agreement across Job, result and error. The PPU checks
the Job's own terminal result identity.

## Contract table

| Evidence | Run outcome | Receipt `safe_off` / `safe_off_state` | Cycle | Reservation release | Next step |
|---|---|---|---|---|---|
| Trusted `PRE_HARDWARE_DENIED` | **BLOCKED** `SITE_DENIED_BEFORE_HARDWARE` | `null` / `NOT_TOUCHED` | not settled, not FAIL; attempt archived (`blocked_dispatch` with receipt) | proven | Site pauses (`wait_reason=SITE_DENIED_BEFORE_HARDWARE`, any Cycle, both modes); operator Continue re-runs admission with a new plan/Run/Job; never automatic |
| Trusted `FAILED_SAFE_OFF_VERIFIED` | **FAIL** (`JOB_NOT_SUCCESS`) | `true` / `VERIFIED` | FAIL Cycle | proven | existing FAIL policy (retry if eligible, FAIL_REVIEW) |
| Trusted statement, Job `cancelled` or `timeout` | **FAIL** (`JOB_NOT_SUCCESS`) | as its class | FAIL Cycle | proven | **never an automatic retry** (`JOB_CANCELLED_NOT_RETRYABLE`, `JOB_TIMEOUT_NOT_RETRYABLE`) |
| `site_worker_result` with `safe_off: true` | FAIL | `true` / `VERIFIED` | FAIL Cycle | proven | unchanged |
| Code text only, any identity/stage/Binding mismatch, class/code mismatch | FAIL `SAFE_OFF_NOT_VERIFIED` | `null` / `NOT_VERIFIED` | `CYCLE_NOT_RELEASED_SAFE_OFF_NOT_VERIFIED` | **not proven** → `RECOVERY_REQUIRED` | unchanged (conservative) |
| `outcome_unknown` / Site sealed | unchanged | `NOT_VERIFIED` | unchanged | not proven | unchanged; no resend |

Mixed versions fail closed: a new Manager with an old PPU sees no statement
(row 4); an old Manager ignores the extra context field.

## What an unacknowledged OUTCOME_UNKNOWN blocks (#1956, D2)

`programming.unknown_blocks` is the one rule. The Run stays `OUTCOME_UNKNOWN`,
is never sent again and stays visible until the operator acknowledges it.

| New work | Blocked |
|---|---|
| On the Site of that Run | yes, until acknowledged: the operator has to deal with that DUT |
| Another Site, same Batch | yes |
| Another Site, another Batch | no. The Batch needs a new Reservation, which the PPU grants only after it proved that its hardware is safe |
| Another Site, without a Batch, or the unknown Job had none | yes, there is no such proof |
| An FPGA Image switch | yes, it reaches the pins of every Site |

**The list of open UNKNOWN Runs (#1857).** `GET /api/programming/unknown-runs`
lists them for every PPU and whoever started the Batch, from the Manager's
memory. `GET /api/programming/unknown-runs/{run_id}` also reads the exact
Receipt of that Job (`GET /api/jobs/{job_id}/receipt`) and answers
`ppu_record`:

| `state` | Meaning |
|---|---|
| `RECORDED` | The Receipt is this Run's one ended attempt: Job ID, Site, operation, PPU, state, one attempt and the SHA-256 of the original Job Binding all match. `job_state`, `safe_off_state` (the judgment above) and `receipt_sha256` say what it holds. It is not read again |
| `NO_PROOF` | No Receipt, or anything in it does not match |
| `NOT_READ` | The PPU did not answer, or nobody looked |

It is information for the operator. The Run stays `OUTCOME_UNKNOWN`: never
PASS, never a good unit, no automatic acknowledgement and no second Job. The
operator can acknowledge in every state; the acknowledgement event keeps
`ppu_record`. The Receipt stays on the PPU: an UNKNOWN gets no evidence ACK.
The Production page shows the list, with one button for each Site.

## A sealed Site (#1956, PR C)

The Site Worker verifies a sealed Site by itself. The Runtime asks for it
(`verify_site`, control socket only) in its maintenance round, at start and
every 60 s, while no Job lease, no Batch Reservation and no Runtime quiesce
exists. The Worker alone decides, under the Site's own lock, with the procedure
of `ppu_site_recovery.py`:

1. The marker is readable and names the adapter that drove the Site. Only that
   adapter can say that its pins are released.
2. No Session owns the Site, no OpenOCD runs, no Root admission record exists.
   A record that a crash left is revoked first, only if no OpenOCD runs and the
   native Site lock is free.
3. The attempt is on disk, then the adapter verifies SAFE_OFF.
4. Proof and marker copy are durable before the marker goes. Then the Site opens.

| Outcome | Site | Reason in `sealed_sites` of the PPU status |
|---|---|---|
| SAFE_OFF verified | open | none |
| Refused before the hardware, for example no FPGA Image loaded | sealed, asked again next round, no attempt used | that code |
| Verification failed | sealed, at most 3 attempts per seal, also across restarts | that code |
| 3 attempts used | **sealed, no further hardware access** | `SAFE_OFF_ATTEMPTS_USED:<last code>` |
| Seal of an IIC or SPI operation | sealed: these adapters have no verification of their own | `SAFE_OFF_VERIFY_NOT_SUPPORTED` |
| Seal of an older Worker, or unreadable | sealed | `SEAL_ADAPTER_UNKNOWN` |

A sealed Site stops only itself (PR E): its row in the PPU status reads
`error`, its Jobs are refused with `SITE_SEALED`, and the other Sites finish
their Batch and can start the next one. Because the Worker verifies only at
rest, a sealed Site may wait while Batches follow each other. A cause shared by
all Sites still stops the PPU: the Worker does not answer or is not ready, an
open Session, a Root record of an unsealed Site, an unreadable seal directory.
While any Site is sealed, Root loads no FPGA Image, and a Runtime release is
refused (`SITE_SEALED`): it would replace the Worker that knows the seal.

Opening the Site changes no Job result, sends nothing again and says nothing
about the target's content or power. The operator CLI remains.

## Console

All Logs and views print SAFE_OFF through `batch-statistics.safeOffLabel`
(`VERIFIED` · `N/A · hardware not touched` · `NOT VERIFIED`), separately from
the result. A denied Cycle logs `[BLOCKED] Cycle n/N … denied before hardware
· <code> … not counted as a Cycle · press Start to re-run admission`. Site
`READY` remains the PPU's own Site capability (idle Site + Profile); it is
never derived from a Batch result or a SAFE_OFF label.

## Out of scope

Batch Reservation, Root admission lifecycle, lock protocol and the per-Job
`/proc` census are unchanged. Deduplicating per-Job Root admission against
the Batch Reservation is separate follow-up work.
