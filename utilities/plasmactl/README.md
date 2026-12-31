# PLASMA Unified CLI (`plasmactl`)

Canonical source of the one PLASMA operator CLI. It is independent of the
development execution path: Path 2, Path 3 and a production Controller run the
same code, and none of them is required by it. GitHub Runner identity is never
programming authority.

* **Programming / diagnosis** use only existing Manager APIs. The Manager owns
  the Batch engine (Target admission, per-Site lanes, retry, stop policy,
  SAFE_OFF evidence, durable journal). There is no second scheduler here.
* **Deployment / maintenance** delegate to the existing platform backends
  (installer, Bundle v3/Bootstrap, Deployment Coordinator, Root Guard,
  rollback). The CLI core never calls systemd, sudo, SSH or a Z2 directly.

`scripts/plasmactl` is the only repository Operator CLI launcher. The
platform implementations live under `utilities/plasmactl/backends/` (not the
portable Python core). Former repository `scripts/plasmactl-*` backend paths have been removed;
all active internal callers use the canonical backend directory. The launcher
sets the backend directory and ships with the Z2 PS release kit. The package is
Python 3.10-compatible (stock PYNQ System Python) and has no dependencies.

```bash
python3 -m pip install ./utilities/plasmactl     # standalone: programming + diagnosis
scripts/plasmactl help                           # checkout: also deployment profiles
```

## Commands

| Command | What it does | Writes |
|---|---|---|
| `diagnose --target PPU:S[,S] … \| --all` | Manager Fleet / PPU / Site observation | none |
| `program submit --target … --icpn … (--image \| --bundle \| --operations erase --address --length) --journal NEW [--repeat N] [--replace-ic yes\|no]` | one Manager start ID + exactly one Batch; observes to the end (or until a Repeat Site waits, exit 6) unless `--no-wait` | one `POST /api/programming/starts`, one `POST /api/programming/batches` |
| `program status --batch-id ID [--wait]` | Manager Batch record, per-Site progress | none |
| `program receipt --batch-id ID [--target …]` | PASS only for a finished, journal-persisted Batch with every Site PASS | none |
| `program reconcile --journal F \| --start-id ID` | Start Outcome Reconciliation (`GET /api/programming/starts/{id}`) | none |
| `program continue --batch-id ID [--site PPU:SITE …] [--seq N]` | Manual Repeat: the operator's Continue for each named waiting Site (IC replaced); `--site` optional only for a one-Site Batch | one `POST …/continue` per named waiting Site |
| `program history --date YYYY-MM-DD [--offset N] [--limit N]` | permanent production history of one day | none |
| `work-order submit --work-order ID --revision N --lot L --icpn … --target … (--image \| --bundle) --target-quantity N --max-makeup N [--profile ID:REV] [--route-id ID]` | create an order, or state it again with the next revision and new quantities | one `POST /api/programming/work-orders` |
| `work-order show --work-order ID` / `work-order list` | counts, missing units and state, also of an ended order / open orders | none |
| `work-order close --work-order ID` | end an order before its target | one close POST |
| `work-order event --work-order ID --event PresentationReady\|UnloadAcknowledged --site PPU:SITE --cycle-id ID [--load-seq N]` | one event of the order's Handler | one `POST …/handler-events` |
| `modbus serve --listen ADDRESS:PORT --client ADDRESS --ppu ALIAS … --credential-file FILE` | [Modbus TCP](../../docs/development/modbus-register-map.md) for the PLC of an order's Handler, Mock PPUs only; runs in the foreground, nothing else starts it | one `POST …/handler-events` per command of the PLC |
| `program stop --batch-id ID` | existing `STOP_QUEUING`; running Jobs finish, nothing is cancelled | one stop POST |
| `deploy status --ppu A [--ppu B]` | Manager Bootstrap pairing/deployment/runtime state | none |
| `install\|deploy\|verify\|status\|logs\|restart PROFILE` | existing backend of `integration`, `local-control-station`, `z2-ps` | backend-owned |
| `update\|test\|web-restart\|start\|stop\|ports\|update-and-restart` | integration-host maintenance | backend-owned |
| `hil programming …` | retained SWPC Blue Pill A/B + USB CDC harness `tools/engineering/diagnostics/plasma_engineering_hil.py` (checkout tool next to the launcher, not a backend) | Manager Batch only with `--execute` |

Every Manager command takes `--credential-file FILE` (mode 0600), the token file
of a [machine credential](../../docs/development/plasma-manager.md). Without it
the CLI is the local Owner. The credential goes only to a loopback Manager or
over HTTPS, and never into the journal, the output or an error. With an `https://`
`--manager-url` the CLI uses that host's [machine API](../../docs/deployment/local-control-station.md#machines-on-other-hosts-af-01).

While waiting, the CLI reads Batch `?view=observation` for current Site/Job
identity, progress and Cycle counters. Before returning a terminal result,
operator wait or wait deadline, it reads the full Batch detail. Receipt and
reconciliation commands retain authoritative detail reads. A view mismatch is
an observation error, never permission to resend the Batch.
Changed progress keeps the one-second polling interval. An unchanged progress
line waits two intervals; sleeps are bounded by the existing overall deadline.
Per-request timeouts and failure/retry behavior are unchanged.

`logs` exists for `integration`, `local-control-station` and `z2-ps`;
`restart` for `integration` and `local-control-station`. `restart z2-ps` is
deliberately absent: the Deployment Coordinator owns quiescence and Root Guard.

Output is one JSON object on stdout (progress lines on stderr); errors are JSON
on stderr. Exit codes are the same for every command:

| Code | Meaning |
|---|---|
| 0 | PASS (Manager-reported), accepted, or observed |
| 1 | FAIL, PARTIAL, BLOCKED, NOT_VERIFIED, or backend failure |
| 2 | invalid input / contract error — nothing was submitted |
| 3 | `OUTCOME_UNKNOWN` — reconcile read-only, **never resend** |
| 4 | refused by the Manager, or the start provably never admitted |
| 5 | still in progress (wait ended; the Batch keeps running) |
| 6 | a Manual Repeat Site waits for `program continue` (IC replaced / FAIL reviewed) |

## Programming safety

* The submission journal is created exclusively **before** any POST; an
  existing journal refuses a second submission. A lost Batch answer is
  reconciled by its start ID; a still-admissible start is voided (the Manager
  serializes void vs. admission) and reported `NOT_ACCEPTED`; anything
  unprovable stays `OUTCOME_UNKNOWN`. Nothing is ever resent automatically.
* One Site's FAIL or `OUTCOME_UNKNOWN` never makes the CLI stop, retry or
  resend anything; per-Site isolation and retry eligibility are the Manager's.
* The journal guards one workspace. A dispatcher that can re-run a job in a
  fresh workspace must keep its own replay guard (Work Order admission); the
  Manager start ID only makes each admitted start single-use.
* A PASS is the Manager-persisted Batch outcome, not an independent electrical
  or HIL qualification. Host-only tests use a fake Manager.

### Work Orders

An order is a number of good units; the Manager counts and decides
([contract](../../docs/development/plasma-manager.md)). The CLI states the order,
sends one Batch for each load of ICs and shows the result:

```bash
plasmactl work-order submit --work-order WO-1 --revision 1 --lot L-7 --target z2:1,2 \
  --icpn STM32F103C8T6 --image fw.bin --target-quantity 100 --max-makeup 5
plasmactl program submit --target z2:1,2 --icpn STM32F103C8T6 --image fw.bin \
  --work-order WO-1 --work-order-revision 1 --load-seq 1 --journal load-1.json
plasmactl work-order show --work-order WO-1
```

* `--load-seq` rises with each load of a PPU. Use the next number only for new
  ICs, never to repeat a Batch whose answer was lost: `program reconcile`.
* Sites without quota end `BLOCKED`, so the last Batch of an order often exits 1.
  Only `work-order show` says whether the order is complete.
* `show` exits 0 `COMPLETED`, 1 `SHORTAGE` or `CLOSED`, 3 `UNKNOWN_UNRESOLVED`,
  5 `OPEN`. An UNKNOWN unit is acknowledged by the Owner, not by a machine.
* `work-order submit` and `close` change nothing when they are given again, so
  after exit 3 the same command may be repeated.
* `--profile ID:REVISION` and `--target-finalization` belong to the binding:
  give the same ones in the order and in every Batch.

An order with `--handler CREDENTIAL_ID` is loaded one Site at a time by that
machine (Mock PPUs only, see [Handler integration](../../docs/development/handler-integration.md)).
Its `program submit` has no `--load-seq`, names Sites of one PPU and opens a
session; add `--no-wait`. `work-order show` lists each Site with its `cycle_id`.

```bash
plasmactl work-order event --work-order WO-2 --event PresentationReady \
  --site ppu-01:1 --cycle-id 0123456789abcdef0123456789abcdef --load-seq 1 --credential-file cell-1.token
```

`event` exits 0 accepted (also when it was sent before), 4 refused, 3 answer
lost. After 3, give the same command again: it cannot start a second Job.

### Manual Repeat

`--repeat N` (1..10000) runs N Cycles on **each** selected Site inside the one
Batch; the Manager runs every Cycle, Retry stays inside a Cycle, and a FAIL
settles one Cycle. With `--replace-ic yes` (default) each settled Cycle pauses
that Site; with `no` (same-IC Debug) a PASS continues by itself and a FAIL
still pauses. The CLI never waits for the operator: `submit` / `status --wait`
return exit **6** with `awaiting_continue` and the exact `next` commands.

```bash
plasmactl program submit --target z2:1,2 --icpn STM32F103C8T6 --image fw.bin \
  --repeat 10 --journal run.json           # exit 6: Sites wait for new ICs
# replace the IC on Site 1 only, then:
plasmactl program continue --batch-id B --site z2:1
plasmactl program status --batch-id B --wait
```

* `--image` takes raw binary, or Intel HEX by its `.hex` name (physical PPUs only). A
  HEX file with bytes outside the Flash window ends `BLOCKED` / `TRUNCATION_REQUIRED`
  before any erase; the answer lists the dropped ranges and the option to add,
  `--accept-truncation PLAN_SHA256`, to a new submit. A cut run shows `PASS — TRUNCATED`,
  a run without `verify` shows `PASS — VERIFY NOT_PERFORMED`.
* `continue` acts only on Sites you name (one POST each, echoing that Site's
  pause `continue_seq`); a Site that is not waiting is refused without a POST,
  and an unnamed waiting Site is never continued. Re-running the same pause is
  answered idempotently by the Manager; a stale pause is refused. A lost answer
  is `OUTCOME_UNKNOWN` (exit 3) and never resent — check `program status`.
* The Continue is audited as `plasmactl-local:<OS user>`: the CLI reaches the
  Manager on its own host with no operator credential, so this is an
  **unverified local identity** (`actor_verified: false`), unlike the Control
  Station Console, whose BFF derives the actor from a verified capability.
* `repeat` 1 sends and prints exactly what it did before Manual Repeat.

## Legacy entry points (Gate 1, 2026-11-18; backend consolidation 2026-11-19)

| Former entry | Status | Now |
|---|---|---|
| `scripts/plasmactl` Bash profile router (310 LOC) | MIGRATE | `plasma_cli/operations.py`; launcher kept (Z2 kit and installed symlink); Path 2 invokes the owner-authorized exact-argv CLI without a second command allowlist |
| `plasmactl test receipt` | MIGRATE | `plasmactl program receipt` (single name) |
| `scripts/plasma_programming_load.py`, `specs/programming-loading-benchmark-v1.schema.json`, Path 2 `p2hw-*` claim | DELETE | `plasmactl program` + `tools/diagnostics/plasma_hil_timing.py` |
| `scripts/plasma_program.py`, `scripts/ppu-deploy` | DELETE | `plasmactl ppu update` and `plasmactl ppu bundle` sign directly to the PPU Bootstrap (DPS-01) with an exclusive journal |
| `scripts/plasmactl-*` backends | REMOVED | one canonical implementation in `utilities/plasmactl/backends/`; no repository aliases |
| `tools/engineering/diagnostics/plasma_engineering_hil.py` (`hil programming`) | RETAIN | Blue Pill A/B + USB CDC verification harness (unique CDC check) |
| `software/python/plasma_client/cli.py` (`plasma`) | RETAIN | PPU-local debug client (status / cancel only; U7 retired its direct program/erase/verify/read) |
| `scripts/plasma_ppu.py` | RETAIN | read-only SWPC→PPU deployment doctor (direct PPU observation, no Manager) |

## Backend source ownership

All nine platform and verification shell backends live in
`utilities/plasmactl/backends/`. This is source organization, **not** a new
privilege layer: integration/local Control Station keep user-systemd ownership;
Z2 PS keeps the existing Root/Coordinator authority. `operations.py`
routes by profile and delegates unchanged args and exit codes. The old
former repository `scripts/plasmactl-*` paths are removed. Internal callers
use the canonical backend directory or the Operator launcher.
The Z2 PS kit materializes only its required backend into its own `scripts/`
for standalone execution. A standalone Python wheel without a checkout still
has no deployment backend. The PPU Gateway debug client remains separate.

## Remote PPU Update and Bundle

`plasmactl ppu update [--manager-config FILE] --ppu ALIAS --kit KIT --sha256 SHA256 --journal NEW_FILE`
uploads one exact full Runtime Kit and submits one deployment straight to the
PPU Bootstrap, the one PPU Operation State authority (DPS-01). The controller
configuration (default `$PLASMA_MANAGER_CONFIG`) supplies the PPU registry and
the enrolled controller credential; the Manager service need not run. The
deployment completes only when the Bootstrap is authenticated, its record is
terminal and `operation_state` is back to IDLE (RECOVERY is NOT_PASS).
`--force` is the explicit repair: it is admitted only while the PPU is in
RECOVERY, uses the same Coordinator, and is refused for Bundles. The trusted CI
artifact handoff may supply the Kit path with `--source-sha SHA40` instead of
`--kit`. For the explicit Owner-reviewed local development Kit (including an
unmerged PR), use the [ATC-01 development policy](../../docs/development/plasma-path2-cli.md#atc-01-owner-development-deployment);
the local Kit route is not Production Release provenance.
`plasmactl ppu bundle` uses the same upload contract with `--bundle`,
and performs the existing B2 admission followed by explicit B3 activation;
`--admit-only` stops after B2. `--fpga-load` is an explicit B3 request and
requires separate hardware authorization. Every submission needs a new journal.
An unknown response is observed only through `plasmactl ppu reconcile
--journal FILE`; it is never submitted again. `plasmactl ppu status --ppu ALIAS
[--manager-config FILE]` is read only. These commands do not grant deployment or
hardware authority.
