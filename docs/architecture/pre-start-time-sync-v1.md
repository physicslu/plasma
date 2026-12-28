# Pre-Start Time Synchronization v1

The Controller is the only time base of a PPU's wall clock (#1904). Before the
first Job of a Batch the Manager compares each PPU with its own UTC and, if the
PPU is wrong, moves the PPU's clock. It is best effort: `SYNCED` and `CORRECTED`
are time-sync outcomes, never Flash PASS, and a failure is a warning that never
changes Programming Admission, a Job or a Batch outcome.

A PPU needs no NTP source, no chrony and no clock battery. The Controller's own
clock is trusted as it is: keep its NTP working, because every PPU follows it.

## How it works

1. **Observe.** The Manager sends `POST /api/pre-start-time-sync` with
   `adjust_ms: 0`. The PPU answers with its UTC. The offset (PPU minus Controller)
   is taken at the middle of the request; its uncertainty is half the duration.
2. **Correct, only if needed.** If the offset is larger than threshold plus
   uncertainty, the Manager sends the same request once more with `adjust_ms`, a
   signed difference. The PPU moves `CLOCK_REALTIME` by it and answers with its new
   UTC. `CORRECTED` requires that this second reading is in range.

The Manager never sends a time. The request takes 131 ms (median) and up to
590 ms on the real Z2, so a written time would be wrong by more than the
threshold; and a request that arrives late must not set an old time. Neither
request is ever repeated.

| Status | Meaning |
|---|---|
| `SYNCED` | In range, clock not touched |
| `CORRECTED` | Moved, and the new offset was measured in range |
| `SKIPPED_BUSY` | The PPU is in use or its Site Worker state is not proven |
| `TIMEOUT`, `UNAVAILABLE` | No usable answer. `ADJUSTMENT_UNCONFIRMED`: a correction was sent, its result is unknown |
| `FAILED` | The clock could not be set, or did not follow |
| `UNSUPPORTED` | This PPU does not set a clock, for example a Mock PPU |

The Batch journal keeps, for each PPU, the status, offset before and after,
uncertainty, elapsed time, whether the clock was moved, the warning code and the
observation time. `UNTRUSTED_SOURCE` exists only in records before #1904.

## How often

- **Batch without a Work Order:** once per PPU, whatever the number of Sites, ICs or
  Cycles. Repeat, Retry, Continue, Job submission and STATUS never sync.
- **Work Order:** the first good sync of a PPU serves all later Batches and Handler
  sessions of that order (`reused: true`, with the original measurement). A new
  Runtime epoch of the PPU (restart), a sync that was not good, or a Manager restart
  leads to one more sync, at the start of the next Batch. The Manager keeps this
  in memory only.
- **PPU restart during a Batch:** its Reservation is gone and it gets no more Jobs of
  that Batch. The next Batch syncs it.

Example: 8 PPUs with 8 Sites and 10,000 ICs need 8 syncs. Between syncs nothing
corrects a PPU; the Z2 drifts about 0.7 s per day (7.8 ppm, one unit measured).
Direct or unmanaged Job APIs do not sync.

## Exclusion

The PPU SiteManager decides under its `_execution_lock` and, in the same step,
takes the Runtime quiesce, which is held until the clock is set. A deployment is
refused during this time; Reservation and Job requests wait for the end. The PPU
then reads BUSY but not as Runtime maintenance, so a Controller whose request timed
out goes on with its Batch. The request is refused when there is another owner's
Reservation, any Job lease or unfinished Job, Runtime quiesce, or an unverified
Root Site Worker state. A Batch must present its own active Reservation owner and
token, with no reserved Job yet. This also keeps OpenOCD from seeing a clock step.
A PPU without a Site Worker (all Mock) never sets the clock of its host.

Threshold: `PLASMA_PRESTART_TIME_SYNC_THRESHOLD_MS`, 100 ms (1-1000). Budget per
request: `PLASMA_PRESTART_TIME_SYNC_BUDGET_MS`, 1000 ms (100-5000); the PPU does not
move its clock after the budget is spent.

## Privilege and authentication

`plasma-server` stays the unprivileged `plasma` account with `NoNewPrivileges`. Its
unit grants one capability, `CAP_SYS_TIME`, and bounds the process to it. It calls
`clock_settime` directly and starts no command. The package and Site units keep
their own capability sets.

The request uses the existing signed Controller write admission (`site.job.submit`).
Its single-use nonces expire on the monotonic clock, so a PPU whose clock is years
wrong still authenticates. The Manager-to-PPU link is HTTP with mutual HMAC
signatures. Where an endpoint is HTTPS, the Manager checks the certificate against
the Controller's clock, not the PPU's.

Reservation TTL, Job timeouts and the RECOVERY retry use the monotonic clock. A
correction does not rewrite earlier records, so timestamps of one PPU can jump
at a correction. No admission of a Job uses the PPU's wall clock (`33493188d`
removed the Job ID time window).

## Other time services on the PPU

An installation or update turns `chrony.service` and `systemd-timesyncd.service` off
and proves it, so that no second source moves the clock. It uninstalls nothing and
touches no other service. The Kit ships no OS package. An older PLASMA release
turns an installed chrony on again when it is installed.

## Mixed versions

Old Manager with a new PPU, or a new Manager with an old PPU: the request is
refused, the Batch goes on with a warning. Update the PPU first.
