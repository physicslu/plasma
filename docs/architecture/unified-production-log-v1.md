# Unified Production Log v1 (PERF-04-01)

Status: implemented (PERF-04-01, Issue #1665). Host-only evidence:
`docs/evidence/perf04-01-production-log/README.md`.

## 1. One authoritative record

Before PERF-04-01 the Manager kept five overlapping stores:

- the Run journal `bundle-programming-runs.json`;
- the Batch journal `programming-batches.json`, later `.v2`;
- the per-Batch Cycle segments `<journal>.v2.cycles/<batch_id>.jsonl`;
- daily Production History `programming-history/records|logs/*.jsonl|.log`;
- transaction debug records appended to the same history.

The two JSON journals were rewritten whole on every change. In B05 that came to
34,347 rewrites and about 10.2 GB serialized for 2,560 Jobs.

Now one Controller-local, append-only JSONL log holds all of it:

```
<manager state>/production-log/
  20261207_010203.jsonl      UTC creation second; _NN suffix on collision
  20261207_093011.jsonl
  20261208_000000.jsonl      a new UTC day starts a new file
  HEAD.json                  names the file holding the newest checkpoint
  settings.json              max_file_bytes (default 64 MiB), min_free_bytes
  .lock                      one writer per directory (flock)
```

Production History, Diagnostic History, Cycle History and Recovery are all
read from these files. No second full copy exists anywhere, and no new
database, service or logging framework was added.

## 2. Record

Each line is one JSON object:

| field | meaning |
|---|---|
| `seq` | strictly increasing across files |
| `at` | UTC ISO time of the commit |
| `kind` | `checkpoint`, `run`, `start`, `batch`, `unit`, `index`, `migration`, `ledger` (Cycle History), `history` (terminal Site record outside a Cycle), `transaction` (complete Controller evidence for an ACK), `notice` |
| `key` | entity key: `run_id`, `start_id`, `batch_id`, `"{batch_id}#{index}"` |
| `op` | `put` (`data`), `patch` (`set` / `unset` whole top-level fields; `set_in` / `unset_in` only the changed sub-fields of an object field such as a Run's `receipt`; `list_in` only the changed or appended items of a list such as `steps` / `attempts`), `drop` |
| `category` | `USR` / `NET` / `DAT` / `PPU` / `SYS`, unchanged |
| `severity` | `INFO` / `WARN` / `ERROR`, independent of category. UNKNOWN is ERROR; FAIL / BLOCKED / PARTIAL are WARN |
| `message` | the Console line |
| `group` | `[first_seq, count]` on every line of a multi-record commit |

The Run and Batch working sets are entities. A change appends only the
fields that changed (`patch`). For an object field, such as a Run's
`receipt`, only its changed sub-fields are written. For a list, such as
`steps` or `attempts`, only its changed or appended items are written. An
unchanged state writes nothing.

**Deduplication (JR06).** A complete receipt is stored once, in its Run's
records. A Cycle History, Production History or transaction record that
carries the same receipt (`receipt`, `transaction_receipts`) stores only
this:

```
{"$receipt": {"run_id", "sha256", "set"?, "unset"?}}
```

It is a reference to that Run's receipt as of the same commit, plus the
fields that differ, plus the SHA-256 of the full receipt. A Run is always
present in the file that holds the reference, through that file's
checkpoint or its later records, so the reference resolves from that file
alone.

History readers return the full receipt, so API shapes are unchanged. Each
resolved receipt is verified against its SHA-256, and `record_id` still
covers the whole record. A reference that cannot be verified is returned
marked `unresolved`; it is never guessed. When a receipt has no durable Run,
or differs too much from it, it is written inline. Inside a
transaction record, `original_job_binding` is stored once, in the Job, and
the top-level field refers to it (`{"$same": "job.original_job_binding"}`).
A Batch is a head record plus one `unit` record per Target Site, so a Site's
Cycle never rewrites its peers. Diagnostic data (receipts, attempts, SAFE_OFF,
Job Binding, retry decision, failure domain) stays inside the same records:
there is no separate diagnostic copy.

## 3. Durability and ordering (unchanged contracts)

- **One commit = one `write()` + one `fsync()`.** A multi-record commit is a
  group, and a reader applies a group only when all of its lines are present.
  A torn final line or incomplete final group was never committed and is
  skipped.
- **Submission Intent before Job Submit.** The Run, with its `plan`,
  `job_binding` and `execution_owner_id`, is committed before the PPU POST,
  in the same place the old journal write sat. A commit failure latches
  `_journal_failure` / `_control_failure`, and nothing is submitted (PR #1658
  and #1667 semantics).
- **Evidence ACK after complete evidence.** The `transaction` record (Job,
  original Job Binding, receipt) and the receipt's `controller_debug_sha256`
  are written in one commit before the Evidence ACK is sent. Before
  PERF-04-01 these were two writes.
- **Cycle settle.** The Cycle History record, the archive record, the Run
  lane release and the Batch counters go out in one commit, and a Cycle
  carries its `cycle_id`. Crash windows are unchanged or narrower: there is
  no longer a gap between the Cycle segment and the archive.
- **Never resend.** Replay, UNKNOWN latches, ACK-pending, lane holds and Start
  reconciliation are all derived from the same recovered entities as before.

## 4. Rotation

A new file is started on:

- every Manager start;
- the first commit of a new UTC day;
- a commit that would exceed `max_file_bytes` (default 64 MiB, configurable
  from 1 MiB to 4 GiB);
- an explicit user request (`POST .../rotate`);
- lowering the configured limit when the active file already exceeds it.

An externally changed, missing or replaced active file or HEAD is **not**
a rotation trigger. Verify the named file's identity and metadata before
writing, after fsync and before evidence ACK; latch the failure instead of
creating a checkpoint that conceals lost evidence. The Manager-owned
directory must not be edited externally; these boundary checks cannot
prevent arbitrary deletion after a check.

Rotation never happens per Batch, Cycle or Job. A record is never split
across files. A single record larger than 256 MiB is refused, and the log
then latches a failure.

Every new file begins with a **checkpoint group**: one `put` for each live
entity, which is the minimal Recovery Index. Only after that group is durable
is `HEAD.json` atomically repointed to the new file. The configured size
limit is hard for newly written files: if a complete checkpoint or atomic
commit cannot fit, fail closed with `PRODUCTION_LOG_FILE_LIMIT` instead
of splitting a commit or silently increasing the cap. Refuse a lower
setting that cannot hold the current checkpoint and settings notice;
previously written files are not truncated when the limit is lowered.
If an unusually large recovery set or legacy migration cannot fit, keep
the previous durable state and source evidence and reconcile or choose
a sufficient explicit limit before restarting. File names are UTC; same-second names get
`_01`, `_02`, … and order numerically, so `_100` follows `_99`. A clock that
moved backwards never produces a name that sorts before the newest existing
file.

## 5. Recovery

Recovery reads `HEAD.json` and the newest file holding a complete
checkpoint, and nothing else. It applies that file's committed records in
order. The behaviour is fail-closed:

- a missing HEAD with existing log files, or a HEAD that names a missing
  file, refuses to start;
- a corrupt committed line in the recovery file refuses to start;
- history readers skip corrupt lines and keep working.

Recovery needs only the newest file. Older files are history only.

## 6. File protection, query, download and delete

`GET .../files` lists every file with its size and state:

| state | meaning | deletable |
|---|---|---|
| `ACTIVE` | holds the current checkpoint and is being written | no |
| `PROTECTED` | holds Cycle History of a retained Batch, or any record of a Run that is UNKNOWN, unresolved, ACK-pending or lane-held, or of a Batch that is unfinished or UNKNOWN | no |
| `CLOSED` | none of the above | yes |

`DELETE .../files/{name}` re-evaluates the state under the writer lock and
refuses anything that is not `CLOSED`. It then appends a USR/WARN
`LOG FILE DELETED` notice. Downloads (`GET .../files/{name}?offset&limit`)
are bounded chunks of at most 8 MiB, and the Console assembles the whole
file. There is no total size cap and no automatic deletion, so history is
kept until the user deletes it. A file deleted outside the Manager disappears
from the list. If a retained Batch's Cycle History was in that file, reading
it fails closed (`PRODUCTION_LOG_FILE_MISSING`); it is never answered with
an empty history.

## 7. Capacity protection

If free space in the log directory is below `min_free_bytes` (default
256 MiB), or the log has latched a write failure (ENOSPC, EIO, rotation
failure, configured file limit, or external file damage), **new** work is refused:

- `POST /api/programming/starts` and Batch admission return `507
  production_log_storage_unavailable`;
- an admitted Batch's next dispatch ends
  `PRODUCTION_LOG_STORAGE_LOW_NOTHING_SUBMITTED`.

In-flight transactions may write evidence into the free-space reserve when
only the admission threshold is reached. A hard file-limit or observed
external-damage failure refuses further commits and evidence ACK; an
unpersisted result must not authorize PPU cleanup. A failed append attempts
to truncate back to its previous size. The latch stays until restart and
reconciliation, as with the old journal failure latch.

## 8. Console (EMode and PMode)

Both Console modes use the same `OperatorLogPanel` with the same Manager
event feed (`GET .../events?after=&limit=`). The Manager keeps the last 2,000
events in memory and rebuilds them from the recovery file after a restart.
The Console merges the persisted feed with transient local observations and
existing rendered transaction projections. Explicit browser-only selection,
source/image, operation/Site choice, production-set commit, PMode status
loss/restoration and read-save observations use the existing log via
`POST .../operator-events`. The Manager assigns time, category and severity
from an allowlisted event type, marks the origin `browser_reported`, and
never accepts browser observations as Run state, Receipt, ACK or SAFE_OFF.
The PPU in the body must match the BFF capability scope. No raw gateway
response, credential or automatic per-poll message is sent. A failure to
append is visible locally as `[NOT SAVED]` (no blind retry); a disconnected
browser cannot guarantee persistence. A successfully appended selection
is shown from the Manager feed rather than a second local copy.
Other local lines remain explicitly distinct from durable events. Both modes'
existing UTC date selector now loads bounded pages of persisted Console
events (including browser-reported observations) directly from the files,
rather than reconstructing only Cycle History. History mode is separate
from the live feed, with Older events and Return to live; downloads retain
the full file. The date query uses record timestamps and also considers
later-named files after a clock rollback. It scans files on demand, not
on each live poll.

**Clear** only empties the view; there is no route that deletes events.
**Delete** is a separate, confirmed, per-file action on the *Log files*
list, beside Download and New log file.

Every mutation goes through the BFF with the maintenance capability of the
PPU the Console acts for, the same boundary as Profiles. Reads need no
capability, as with History. The public mock demo cannot reach the log.

## 9. REST (Manager; BFF prefix `/api/manager/programming`)

| method | path | |
|---|---|---|
| GET | `/api/programming/production-log/events?after=&limit=` | Console events after `seq` (limit 1..2000) |
| GET | `/api/programming/production-log/files` | files with state and reason |
| GET | `/api/programming/production-log/files/{name}?offset=&limit=` | chunk `{data, next_offset, eof, size}` |
| DELETE | `/api/programming/production-log/files/{name}` | only `CLOSED`; 409 `production_log_file_protected` otherwise |
| POST | `/api/programming/production-log/rotate` | body `{}`; returns the new file |
| GET / PUT | `/api/programming/production-log/settings` | `max_file_bytes`, `min_free_bytes` |

Existing routes keep their shapes, including History (`/history`), Cycles
(`/batches/{id}/cycles`), Batch, Start and Run status.

## 10. Migration and rollback

On the first start, any pre-PERF-04-01 journal (Run journal, Batch v1/v2,
Cycle segments) goes through its unchanged validation. Then:

1. It is imported into the first file in **one** commit, with a `migration`
   record holding each source's SHA-256. Imported Cycle records are flagged
   `migrated`, so history readers keep serving them from the untouched legacy
   archive and never twice.
2. Each source is renamed to `*.pre-production-log`, byte-for-byte unchanged.
3. A marker `PLASMA-PRODUCTION-LOG-MIGRATED v1` is written in the original's
   place.

The marker is not JSON. A pre-PERF-04-01 Manager therefore refuses to start
instead of running on a stale journal, which could re-admit a consumed Start
or lose an UNKNOWN. **Rollback is fenced**, and there is no export back to
the old format.

A crash between the commit and the renames is detected by digest on the next
start, which then retires the sources again. A legacy file changed after
migration refuses to start (`PRODUCTION_LOG_LEGACY_CHANGED`). The old
`programming-history/` archive stays as read-only history and is never
rewritten.

## 11. Known limitations

- Rolling back to a pre-PERF-04-01 Manager is fenced, not supported. Restoring
  the `*.pre-production-log` files by hand is an explicit operator override,
  and it loses everything recorded after the migration.
- Deleting the entire `production-log/` directory when no marker exists
  starts fresh. That is the same as deleting the old journals before.
- Migration renumbers the sequence of torn Cycle segment lines; content and
  `cycle_id` are preserved.
- Day queries (`/history?date=`) scan the legacy archive for that UTC day,
  plus the log files named for that day and the next. A commit is always in
  the file of its own UTC day, and a record's `settled_at` is never later
  than its commit. A clock moved back by more than a day can hide a record
  from its day query; the record itself is kept, and the file download shows
  it.
- Physical PPU, Z2, DUT, real Ethernet and electrical SAFE_OFF are NOT_RUN.
