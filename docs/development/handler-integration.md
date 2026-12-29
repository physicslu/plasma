# Handler integration

For the builder of a machine that loads and unloads ICs for PLASMA over REST.
**Mock PPUs only.** PLASMA refuses a Handler order on a physical PPU
(`409 handler_requires_mock`) until there is evidence that a socket is without
power (AF-06). Nothing here permits a movement on real hardware.

The exact rules are in
[Handler events](plasma-manager.md#handler-events-af-03-mock-ppus-only). A PLC uses the
same handshake over [Modbus TCP](modbus-register-map.md).

## What the machine must guarantee

PLASMA cannot check these four. If one is broken, an IC can be damaged, or
programmed and counted twice.

1. Send `PresentationReady` only when a sensor sees a **new** IC, clamped, after
   the last one was really taken out.
2. Send `UnloadAcknowledged` only when a sensor sees the empty socket.
3. Open the clamp only while the Site shows `unload_permitted: true` for the
   `cycle_id` that is in this socket. Read it immediately before the movement.
4. After its own restart, read the Work Order before any movement.

`electrical_safe_to_unload` is always `false` today. A real machine must not
unload while it is `false`, whatever `site_released` says.

## What you get from the Owner

- The base address, for example `https://machine.example.com/api/machine`. On the
  Manager's own host it is `http://127.0.0.1:18180/api`.
- A machine credential for your Sites and operations, with the actions `observe`
  and `submit`. Send it as `Authorization: Bearer …` with each request, never in
  an address or a log.
- A Work Order whose `handler` is the ID of that credential.
  `GET /programming/work-orders` lists the open ones. The MES or the Owner makes
  the order and opens a session for each PPU. The machine may do both itself if
  the order is its own.

## The loop

Read the order two to five times a second: one request shows all Sites.

```text
GET /programming/work-orders/WO-1

"sites": [{"ppu_alias": "ppu-01", "site_id": 1, "state": "EMPTY",
           "cycle_id": "0123456789abcdef0123456789abcdef", "load_seq": 6,
           "session": "…", "unload_permitted": false, …}, …]
```

Treat each Site on its own; never wait for all of them.

| The Site shows | The machine |
|---|---|
| `EMPTY`, `session` set | Puts a new IC in, clamps it, sends `PresentationReady` |
| `EMPTY`, `session` is `null` | Waits. No session is open for this Site |
| `LOADED`, `GRANTED`, `RUNNING`, `TERMINAL` | Waits, keeps the clamp closed |
| `UNLOAD` | Takes the IC out into the bin for `result`, then sends `UnloadAcknowledged` |
| `HELD`, or any state not in this table | Does not touch the Site, calls a person |

```text
POST /programming/work-orders/WO-1/handler-events
{"event": "PresentationReady", "ppu_alias": "ppu-01", "site_id": 1,
 "cycle_id": "0123456789abcdef0123456789abcdef", "load_seq": 7}

{"event": "UnloadAcknowledged", "ppu_alias": "ppu-01", "site_id": 1,
 "cycle_id": "0123456789abcdef0123456789abcdef"}
```

`cycle_id` is copied from the Site. `load_seq` is any number above the one shown.

| `result` | Bin |
|---|---|
| `PASS` | Good |
| `FAIL` | Reject |
| `NOT_PROCESSED` | Not programmed. The IC may be loaded again as a new load |

At the end of an order some ICs come back `NOT_PROCESSED`: they were loaded when
no place was left. The order ends when all its sockets are empty. An IC that was
put in just then, and refused, is still in the machine: take it out, it was not
programmed.

## Sessions: the part of the MES

Without a session on its PPU, a Site takes no IC and **gives none back**. A session
can end or be refused at any time, for example while a PPU recovers from a fault.
Whoever submitted the order (the MES, the Owner, or the machine itself) must then
open a new one; PLASMA never does it alone. Read the order every few seconds, and
for each PPU on which no Site shows a `session`:

| The order | Do |
|---|---|
| `missing` is more than `running` | Open a session: more ICs are needed |
| **A Site of this PPU is not `EMPTY`, also when the target is reached** | **Open a session: only then may its ICs come out** |
| Neither | Nothing |

- Name the Sites of this PPU, without those that are `HELD`: they need a person.
- Refused, or ended at once: try again after 1, 2, 4 ... at most 30 seconds. After
  5 minutes call a person, with the `reason` of the Batch.
- No answer: do not send it again. `GET /programming/starts/{start_id}` says whether
  a Batch was accepted. `ACCEPTANCE_PENDING`: `POST …/void` with
  `{"void": "VOID_UNSTARTED_START"}`, then ask again; only after `NOT_ACCEPTED` open another.
- An IC that never had a Job comes out as `NOT_PROCESSED`. One that was finished
  before the session ended comes out with its own result. No IC gets a second Job.

**If the order stays `OPEN` although its target is reached**, look for a Site that
is not `EMPTY`: a new session on its PPU ends the order, or a person must clear a
`HELD` Site. Do not take these ICs out by hand and do not close the order: closing
is refused while a socket is in use.

## Answers

| Answer | Meaning | Do |
|---|---|---|
| 200, `duplicate` `false` or `true` | Accepted, now or before | Go on |
| No answer, 5xx | Unknown | Send the **same** message again, or read the order |
| 409 `handler_event_stale` | Not the current load of this Site | Read the order. Never send with a new `cycle_id` for the same IC |
| 409 `handler_load_seq_not_rising` | Number already used | Read `load_seq`, use a higher one |
| 409 `handler_session_not_open` | PLASMA did not take this IC | It was not programmed. Keep it for the next session, or take it out [after the wait](#before-you-take-out-an-ic-that-plasma-never-took) |
| 409 `handler_unload_not_permitted` | Reported empty without permission; an alarm stays on this load | Stop this Site. An IC may have been pulled during a Job |
| 401, 403, 404 | Credential, scope, or not your order | Stop, call the Owner |

## Restart and faults

- **The machine restarts.** Read the order. If a Site shows `EMPTY` but the sensor
  sees an IC, and the machine does not know that it loaded it for this
  `cycle_id`, that IC goes to the reject bin, after the wait below.
- **The Manager restarts.** Permissions disappear until
  [a new session](#sessions-the-part-of-the-mes) is open and
  the PPU has shown the release again. This can take about 90 seconds.
- **`OUTCOME_UNKNOWN`.** The Site is `HELD`. Only a person takes this IC out, and
  only the Owner frees the Site. It is never a good part. There is no message
  with which a machine can do this.
- **Time.** PLASMA has no time limit for loading or unloading. `since` shows how
  long a Site has been in its state; the machine raises its own alarm.

## Before you take out an IC that PLASMA never took

A message can arrive late. If the Site still shows `EMPTY` with the same
`cycle_id`, a late copy of `PresentationReady` is accepted as soon as a session is
open, and a Job starts on a socket that you have just emptied.

So before the machine takes out an IC while the Site shows `EMPTY`:

1. Send nothing more for this Site, and wait 5 seconds after the last message.
2. Read the order again.
3. Still `EMPTY` with the same `cycle_id`: take the IC out. Any other state: PLASMA
   has this IC now; follow the table above.

This does not help if a message is held up for more than 5 seconds, for example in
a host that was asleep. PLASMA cannot see that. It must be solved before a real
machine is used (AF-06).

## Try it by hand

```bash
plasmactl work-order show --work-order WO-1 --credential-file cell-1.token
plasmactl work-order event --work-order WO-1 --event PresentationReady --site ppu-01:1 \
  --cycle-id 0123456789abcdef0123456789abcdef --load-seq 7 --credential-file cell-1.token
```

## Before the machine is accepted

On a Mock Fleet: each message twice; the machine stopped in each state and
started again; the Manager restarted; a Site left loaded while others go on; a
`HELD` Site; a PPU whose session is refused after its Sites were loaded, while the
other PPUs reach the target. Compare the machine's own count of ICs in each bin with the counts
of the order. Not covered by any of this: real PPUs, clamps, sensors and power.
