# Unified Controller Event Log v2 (UEL-01)

Status: implemented (UEL-01, Issue #1815, Gate 1 approved 2026-12-15).
Supersedes Unified Production Log v1 (PERF-04-01, Issue #1665): its entity
journal, diff/patch records, ledger index, retention drop and file deletion
are removed. v1 log files are refused, never migrated.

Source: `controller/manager/src/plasma_manager/production_log.py` (writer,
parser, fold, recovery), `programming.py` / `programming_batch.py` (events),
`poller.py` (idle flush). Tests: `software/python/tests/test_manager_event_log*.py`,
`test_production_history*.py`,
`test_programming_cycle_settlement_recovery.py`.

## 1. One log, one line per event

```
<manager state>/production-log/
  20261215_010203.log        UTC creation second; _NN suffix on collision
  20261216_000000.log        a new UTC day starts a new file
  HEAD.json                  names the file recovery starts from
  settings.json              max_file_bytes (default 64 MiB), min_free_bytes
  .lock                      one writer per directory (flock)
```

Every line is one event about at most one entity, and it is the same line the
Console shows and a download returns:

```
<at> <seq> <SEV> <CAT> <EVENT> <summary>\t<json>\n
```

- Exactly one TAB per line. Before it, five space-separated tokens and the
  summary; after it, one compact JSON object. The whole line is ASCII: the
  summary escapes non-ASCII as `\uXXXX` and never holds a control character;
  JSON is written with `ensure_ascii`. One parser (`parse_line`) reads it.
- `SEV` is `INFO|WARN|ERROR`; `CAT` is `USR|NET|DAT|PPU|SYS`; `EVENT` is
  dotted upper case (`RUN.RESULT`, `CYCLE.SETTLED`, `OPERATOR.SITES_SELECTED`).
- **The Manager is the only formatter (D1).** A summary is generated from the
  line's own JSON by one formatter per event type; the Browser composes no
  production line. It still writes browser-local notices (errors, file
  picker results) to its own Console view, and reports a bounded allowlist of
  operator observations (`OPERATOR.*`, `origin: browser_reported`).
- JSON fields are allowlisted per event: no credential, token, signing key
  or raw gateway response.
- An entity line names the entity (`entity` + `key`: `run`, `start`, `batch`,
  `unit`, `work_order`) and carries exactly one of `new` (the entity), `set` (top-level
  fields), `append` (`{list_field: item}`) or `close`. There is no diff,
  patch, cross-line reference or index record.
- A `set` names whole top-level fields and leaves out a field whose value the
  log already holds unchanged (a Site's state fields are always written).
  A Site unit's last settled Cycle is its own field, `cycle_last`, so a Cycle
  counter change (`SITE.ENDED`) does not repeat the settled Cycle's receipt
  summary; loading puts it back as `cycle.last`.

Transaction events carry the full identity (CR07): `ppu_alias`, `site_id`,
`batch_id`, `cycle_index` + `cycle_id`, `attempt`, `run_id`, `job_id`
(null when not applicable).

## 2. Commit types and barriers

| Type | Definition |
|---|---|
| Append | one `write()` of one line or one group, no fsync |
| Barrier | append + `fsync` + active-file identity check; only then is RAM changed, the API answered or an external action taken |
| Atomic group | `"group": [first_seq, count]`, consecutive lines in one `write()`; applied only when every line is complete |
| Flush | fsync of what is already appended |

Barriers (B0–B9): external Start consumed (`BATCH.ACCEPTED` / `RUN.ACCEPTED`),
`RUN.INTENT` (before the Job POST), `RUN.RESULT` + `RUN.EVIDENCE` (one group,
before any evidence ACK), `START.ISSUED`, `BATCH.CONTINUE`,
`RUN.UNKNOWN_ACKNOWLEDGED`, `RUN.CLOSED_WITHOUT_ACK`, `BATCH.STOP`,
`BATCH.FINISHED`, `LOG.OPEN`, `LOG.SETTINGS`. Everything else becomes durable at the earliest of: the next
barrier; an append that finds the oldest unsynced byte older than
`FLUSH_MAX_AGE_S` (1 s); the `FleetPoller` round hook (CR09, every
`poll_interval_s`, default 2 s, plus that round's refresh time); rotation;
shutdown. Those are design parameters, not a verified bound: the events API
reports `oldest_pending_age_s`, and the Console marks a line not yet durable
as `PENDING`.

A single writer appends to a single file descriptor, so a durable line N
implies lines 1..N are durable (prefix property).

## 3. Open set, recovery and RAM

- Each file begins with `LOG.OPEN` (barrier): the open entities only —
  unfinished Runs (not terminal, UNKNOWN not acknowledged, ACK unresolved, or
  not yet consumed by their lane), unfinished Batches with their Site units,
  and external Starts. An ACK-pending Run carries
  `evidence_ref {file, offset, length, seq, sha256}`.
- Recovery reads `HEAD.json`, then that file: `LOG.OPEN`, then the events after
  it are folded in order. Older files are history only.
- RAM holds the open set, bounded recent terminal summaries (not reloaded at
  restart) and the Console ring (2,000 lines, identified by `(epoch, seq)`).
  History, Cycle History and statistics are read from the files on demand;
  normal programming never reads the log. Without a state directory nothing
  is recorded (no in-memory substitute, D6).

Tail rules (CR10):

| Case | Handling |
|---|---|
| T1 internal damage: a newline-terminated line that does not parse (including the last one), wrong TAB count, broken or interleaved group, `seq` gap | `PRODUCTION_LOG_CORRUPT`: the Manager refuses to start |
| T2 clean end | normal recovery; a Run with no `RUN.INTENT` was never submitted (R3: `BLOCKED MANAGER_RESTARTED_BEFORE_SUBMISSION`) |
| T3 torn last line or incomplete last group | those bytes are not applied and R3 is disabled: every open attempt without a complete `RUN.RESULT` is `OUTCOME_UNKNOWN RECOVERY_TAIL_UNCERTAIN` and latches its PPU; `LOG.OPEN` records `recovery_mode=CONSERVATIVE` |

Nothing is ever resubmitted after a restart (R-CY5). Real power-loss
qualification (FI-4) is not claimed.

### A log that cannot be used (#1950)

"Refuses to start" here means programming, not the Manager process. The
Manager still serves the page, STATUS, diagnosis and PPU recovery. Every
programming request answers 503 with the code of the log (for example
`production_log_corrupt`) and no Job is sent. The records are not changed.

`PRODUCTION_LOG_MISSING`: HEAD is missing although this Controller was used
before, that is, the registry file or the PPU pairing file existed when the
Manager started, or `production-history/` holds a file. A first start has none
of them. The Manager never replaces a lost log with an empty one, because
unfinished and UNKNOWN results could then no longer be seen.

- If the original files can be restored, put them back. The next programming
  request opens them.
- Otherwise stop the Manager, move `production-log/` into an archive directory
  and start a new log:
  `python -m plasma_manager.production_log start-new STATE_DIR ARCHIVE_DIR`.
  It refuses while a log is still there, and while a readable archived log
  holds unfinished work, an unacknowledged UNKNOWN or a pending evidence ACK.
  It only reads the archive. `plasmactl deploy --dev-fresh-state` uses the same
  step, and checks for open work before it stops a service.
  `production-history/` stays complete, UNKNOWN results included; events that
  only the archived log holds are added to it. The new log uses later file
  names and goes on after the highest sequence number of both, so nothing is
  numbered or counted twice. Its first line says `STARTED_NEW` permanently. It proves nothing about earlier
  results: check those parts by hand.

A Manager stopped during its very first start, before the log existed, looks
the same and needs the same step.

### Job POST without an answer (#1918)

A Job POST is sent once. When it gets no answer, `RUN.SUBMIT_UNANSWERED` (WARN)
records the cause and the time waited, and the Manager looks up the same Job ID
with read-only requests until the Job deadline, counted from the start of that
POST. A Job that is found is judged by the same checks as an answered one; its
Run keeps the `UNANSWERED` step even when it ends PASS. A Job that is not found
is `OUTCOME_UNKNOWN`: "not found" never means "did not run". An answer that
arrived but is unusable (HTTP 5xx, malformed admissions) stays
`OUTCOME_UNKNOWN` without a lookup.

### B3 or FPGA switch without an answer (#1918)

A Bundle activation (B3) and an FPGA switch are sent once too. Without a usable
answer, the step `B3_SUBMIT` or `FPGA_SWITCH_SUBMIT` gets the result
`UNANSWERED`, and the Manager reads the deployment record of the PPU, only by
authenticated reads. The record is this request (`FOUND`) only if it names the
same admission or plan transaction and the same authorized content; the PPU
starts at most one transaction for each of them. It is then judged like an
answered one. While the record is still the admission or plan itself, it is read
again for the poll interval plus four request timeouts. Any other record, a
refused credential or the end of that time is
`..._SUBMISSION_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT`, and nothing is sent again.

## 4. Cycle settlement (CR07)

Only `CYCLE.SETTLED` changes a Site's Cycle counters; `RUN.RESULT` is one
attempt's result. A Cycle is settled once per `(batch, ppu, site, cycle_id)`.
On recovery, an open Cycle without `CYCLE.SETTLED` is settled from its last
attempt with a Run (R-CY4): PASS / FAIL as that Run ended; a retry that was
never submitted, or was refused before hardware, after an earlier definite
FAIL keeps that FAIL (`MANAGER_RESTARTED_NO_FURTHER_ATTEMPT`); a Run whose
`RUN.INTENT` is durable without a result is `OUTCOME_UNKNOWN`. Earlier
attempts take their outcome from their own Runs.

## 5. Evidence integrity (CR08)

`RUN.EVIDENCE` holds the PPU's exact Job plus identity and
`evidence_sha256 = record_digest(evidence)`, written once in the same group as
`RUN.RESULT` and never re-serialized (rotation does not copy it).

D5: in that group `RUN.RESULT` logs the Controller verdict only
(`receipt.from_evidence: true`): safe-off judgement, finalization, Flash step
verdict, evidence ACK state and every value the PPU's Job record does not hold.
The Receipt's Job identity, observed values and the expected values the PPU
proved it ran are rebuilt from the evidence Job (`_receipt_from_job`). The
verdict form is logged only when that rebuild gives back the exact Receipt;
otherwise (or when the evidence is not in the group) the whole Receipt is
logged. With a verdict, `job` holds only `job_id` and `state` when the evidence
Job has exactly the same progress and stage events; otherwise it is logged
whole. A restart reads and verifies the evidence line of each loaded Run that
has a verdict; evidence that is missing or does not verify rebuilds nothing,
so that Receipt has no Job identity and is never trusted (no Retry release,
no ACK), and `job` keeps only its ID and state.

- The first ACK right after that group commit sends the evidence it just
  wrote; it is not re-read.
- Every other ACK (retry, restart, after rotation) first reads that one line
  (`read_record`: one seek + read) and checks `seq`, run / PPU / Site / Job
  identity and the digest. No verification result is cached.
- A missing, unreadable or altered evidence line is never ACKed:
  `RUN.EVIDENCE_INVALID` (ERROR, barrier) is logged, once per Run for the
  same failure in one Manager process, the Run stays
  ACK-pending and the PPU keeps its Receipt.
- An ACKed Run's evidence is never read again.

If the evidence could not be fetched for the group, the Run is still
ACK-pending without `evidence_ref`; the retry path fetches it, logs it as a
barrier and only then ACKs.

## 6. Files are the user's (D10, D10a)

The permanent record is the user's: PLASMA never deletes a file of
`production-history/`. `production-log/` is recovery data, and rotation deletes
its finished files (see "Reclaim"). Files rotate at start-up, at the UTC date
boundary, at `max_file_bytes` and on request; rotation flushes the old file
first. The files list and the download show the permanent record (a file that
has none is shown from `production-log/`) as `ACTIVE` or `HISTORY`. A history
file the user removed is reported as missing by history reads, and removed
evidence blocks its ACK (CR08).
Low free space refuses new work while evidence and terminal lines are still
written.

### Permanent production history (#1957)

```
<manager state>/production-history/
  20261215_010203.log        same name, same events, same text as in production-log/
```

- **Same line, less JSON.** The part before the TAB is the Console text byte
  for byte, for every event. After it is only what `kept_data` keeps; most
  events keep `{}`. No JSON is kept elsewhere, and `parse_line` reads both.

| Event | Kept JSON |
|---|---|
| `CYCLE.SETTLED`, `BATCH.CONTINUE`, `BATCH.BLOCKED_DISPATCH`, `SITE.TERMINAL` | `record`: the history record. Attempts hold `KEPT_ATTEMPT`; the receipt summary has `image_sha256` (the programmed image's content) |
| `BATCH.ACCEPTED` | `batch`: identity, ICPN, operations, policy, Profile, targets |
| `RUN.ACCEPTED` | `image_sha256`: also for a Run that ends without a Receipt |
| `RUN.INTENT` of a Work Order | `reservation`: order, revision, load and unit |
| `WORK_ORDER.ACCEPTED`, `REVISED`, `COMPLETED`, `CLOSED` | `record`: the order with its counts |
| `RUN.RESULT`, not PASS | `set`, whole: outcome, reason, steps, Job and the full Receipt; `ppu_job`: the PPU's exact Job when no `RUN.EVIDENCE` holds it (the PPU did not confirm the Job Binding or plan). It is never a base for an ACK |
| `RUN.EVIDENCE`, not PASS or with a failed attempt in the PPU's `attempt_history` | `evidence` and `evidence_sha256`, whole |
| `RUN.SUBMIT_UNANSWERED`, `RUN.EVIDENCE_INVALID`, `BATCH.RESOURCE_ACTIVATION` that did not pass | the detail, whole |
| `RUN.UNKNOWN_ACKNOWLEDGED` | the Run, its acknowledgement and `ppu_record`: what the PPU had recorded for the Job, as last read (#1857) |
| `RUN.CLOSED_WITHOUT_ACK` | `actor`, `reason` and `full_receipt_kept`: a person ended the pending ACK of a removed PPU (#1871). It is never an ACK |
| `LOG.OPEN` | `schema`, `previous_file`, `previous_complete` (see Reclaim) |

- **A failure keeps everything the Manager had** (FAIL, OUTCOME_UNKNOWN,
  BLOCKED, cancelled, timed out), also when a later attempt passed. Only a
  PASS is reduced to its summary. Older Managers kept a summary (`result`,
  `error`) of failures too; those files are not rewritten, except the newest
  one at start-up.

- **It never leads.** Lines are written to it once, right after the fsync that
  made them durable, without an fsync of its own. Rotation fsyncs it before
  the next file exists, so only its newest file can be short. Recovery never
  reads it: an outcome is never decided from it.
- **Start-up completes it** from `production-log/`: it compares the newest
  file with what the log gives, cuts a torn end and adds what is missing. A
  permanent file that holds events the log lost is
  `PRODUCTION_HISTORY_AHEAD`: the Manager refuses to start, because one of
  those events may be a submission.
- A failed write, or a changed, removed or replaced file, latches the log
  (`PRODUCTION_HISTORY_*`) like any other log failure: no new work and no ACK,
  and the PPU keeps its Receipt. A restart completes the record.
- **Readers.** Cycle History and Production History use the permanent file,
  or the log's own file where there is no permanent one. Console history,
  Batch detail and the UNKNOWN acknowledgement check use the log's file, then
  the permanent one. A finished Batch whose log files are gone answers 404
  `programming_batch_detail_unavailable`; its Cycle History is still served.
- **Upgrade and downgrade.** The format of `production-log/` is unchanged. At
  the first start only the file named by HEAD gets a permanent copy; older
  files stay where they are and are still read. An older Manager ignores
  `production-history/` and reads its history from `production-log/`; the next
  newer Manager then adds permanent copies of what it wrote. An older Manager
  cannot show history whose `production-log/` files were reclaimed or removed;
  a Manager with #1958 can, and it never reclaims.
- A Manager before AF-02 refuses an active log with `work_order` lines; rotate
  first ([Work Orders](../development/plasma-manager.md#work-orders-af-02)).
- Moving `production-log/` away by hand means moving `production-history/`
  with it.

### Reclaim (#1957)

A rotation, except the first one of a Manager process, deletes at most two
whole files of `production-log/`. A file is deleted only if all of this holds;
any doubt keeps it:

- It is older than the file before the active one. `HEAD.json`, the file it
  names and the one before always stay.
- No open Run needs it: neither the file of its first line nor the file of its
  evidence. A Run is open until its evidence ACK, and an UNKNOWN until it is
  acknowledged. Open Batches and Starts need no old file: every `LOG.OPEN`
  holds them whole.
- Its `LOG.OPEN` has `reclaimable`. Older Managers never wrote this, so their
  files are never deleted automatically.
- The next file says that its permanent copy is complete and on disk. Rotation
  checks and syncs both, then writes their identity (inode, size, times) as
  `previous_complete` in the new `LOG.OPEN`, which the permanent copy keeps.
  Reclaim reads that one line and compares the identity; it never reads the
  content of an old file, and neither does start-up. A file without this proof
  is never deleted automatically: a file of an older Manager, one with a
  damaged end, or one whose successor lost its permanent copy. A change that
  keeps the identity is not seen. Files that were copied or restored have a
  new identity and stay.
- Start-up reads only the last file: it is needed for recovery anyway, and a
  crash can have cut its permanent copy short.

Normally two files stay, and at most two more for each open Run; the number of
programmed ICs does not matter. The new file and HEAD are durable before
anything is deleted, so a crash at any step loses nothing. A file that cannot
be deleted (Windows: open in another program) is tried again at the next
rotation. `LOG.RECLAIMED` names what was deleted and what was kept because of
a problem.

A reader that meets a file reclaimed after it listed the files goes on in the
permanent copy; a reader that needs the full JSON gets
`PRODUCTION_LOG_DETAIL_UNAVAILABLE`, never a partial answer.

## 7. API

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/programming/production-log/events?after=&limit=&epoch=` | Console lines after `seq`: `events[{seq, at, category, severity, event, line, durable}]`, `epoch`, `last_seq`, `durable_seq`, `recovered_last_seq`, `oldest_pending_age_s` |
| GET | `/api/programming/production-log/events?date=&before=&limit=` | one UTC day's lines, newest first |
| GET | `/api/programming/production-log/files` | files with state |
| GET | `/api/programming/production-log/files/{name}?offset=&limit=` | chunk of a `.log` file up to its durable size; `file_id` names the file it was read from, and a client must not join chunks with different ones |
| POST | `/api/programming/production-log/rotate` | body `{}`; returns the new file |
| GET / PUT | `/api/programming/production-log/settings` | `max_file_bytes`, `min_free_bytes` |
| POST | `/api/programming/production-log/operator-events` | allowlisted browser-reported observation |

There is no delete route (Manager, ASGI and BFF). The BFF relays only the
`.log` file name pattern and requires the acting PPU for mutations.

## 8. Console

EMode and PMode share one panel. A Manager restart is a new `epoch`; a line
past `durable_seq` is shown `PENDING`, and after a restart a pending line
beyond `recovered_last_seq` is shown `LOST` (CR06). Each line can expand to
its JSON; a history line read from the permanent record says that the rest of
its detail was temporary (`permanent_only`). Download writes the exact file lines; Clear Console only hides
what the view shows (non-ASCII is shown decoded, kept escaped in the file).
