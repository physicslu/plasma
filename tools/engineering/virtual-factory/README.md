# PLASMA Virtual Factory

Plays the factory around a real Controller: the MES that sends Work Orders and the
machine that loads and unloads ICs. A tool of its own: it is in no Controller
package, starts no service, and the Controller does not know it. **Mock PPUs only**,
and no result of it is a hardware result.

It never makes a PASS. Each result is read from the Manager and compared with the
machine's own account of its ICs and with the log of the Mock PPUs.

The machine speaks REST or Modbus TCP; the MES always uses REST. Both can do
[planned faults](#planned-faults).

## Install

One archive for Linux, Windows and macOS. It needs Python 3.12 or newer and nothing
else: no `plasmactl`, no source tree, no network. Check it, unpack it, start it:

```bash
sha256sum -c plasma-virtual-factory-<version>-<build>.tar.gz.sha256
tar xzf plasma-virtual-factory-<version>-<build>.tar.gz
plasma-virtual-factory-<version>-<build>/virtual-factory --version
```

On Windows the start command is `virtual-factory.cmd`; it starts the `python` of the
`PATH`. macOS has `shasum -a 256 -c`. Nothing is written outside this folder, and no
service is installed.

- **Upgrade:** unpack the new version beside the old one. It goes on with a run that the
  old one stopped.
- **Remove:** delete the folder. Keep scenarios, runs and the credential elsewhere; they
  are yours and stay.
- **Build it** from a commit: `python tools/engineering/virtual-factory/package.py dist`.
  The same commit gives the same archive.

## Use

`virtual-factory` is the installed command; in a source tree it is
`python -m virtual_factory` in this folder. On the Controller:

1. The Mock Fleet runs (the Owner starts it in the Console).
2. A machine credential with the actions `observe` and `submit`, whose Sites are on
   Mock PPUs only. See [the Manager contract](../../../docs/development/plasma-manager.md).

```bash
virtual-factory check  examples/64-sites.json --credential-file cell.token
virtual-factory run    examples/64-sites.json --credential-file cell.token \
  --out run-1 --ppu-logs /path/to/mock-ppu-logs
virtual-factory report run-1 --credential-file cell.token --ppu-logs …
```

`check` starts nothing. A killed `run` goes on with the same command and `--out`.
A folder has one writer: a second `run` or `report` in it is refused before it writes.
The system frees the lock of a process that is gone; never delete the file `lock`.
A file named `stop` in the folder ends a run (Ctrl-C does the same). The Jobs that run
come to their end first; the order stays open and keeps its Sites until `run` goes on.

**From another host:** `"controller": "https://…"`, the address for
[machines](../../../docs/development/plasma-manager.md). The logs of the Mock PPUs are not
there, so the verdict is at best `NOT VERIFIED`. After the run, on the Controller host:
`virtual-factory witness /path/to/mock-ppu-logs witness-1`. Bring the folder over, then
`virtual-factory report run-1 --credential-file cell.token --ppu-logs witness-1`.

**The page.** `virtual-factory ui my-factory --credential-file cell.token
--ppu-logs …` prints an address with a key; open it on the same computer. It edits
scenarios as JSON, starts the commands above, stops a run and goes on with it. It
listens on 127.0.0.1 only and does not read the credential. A run lives on when the page
or `ui` ends. Everything is in `my-factory/scenarios` and `my-factory/runs`; each run
has a `report.html` that needs no network.

**Over Modbus TCP.** Start the [adapter](../../../docs/deployment/modbus-adapter.md)
with the same credential file and all PPUs of the scenario, and state its address:
`"transport": "modbus://10.0.0.5:1502"`. Everything else stays as it is, also the plan
hash, so both runs of a scenario can be compared. The simulator finds the slots by the
PPU names and uses one connection for each PPU, at most 4.

**`INCOMPLETE` with `HELD` Sites.** A Job without a known end, for example because the
Manager was stopped in the middle, is UNKNOWN. The simulator never decides about it.
The Owner acknowledges it and clears the Site; then start the same `run` again. The
IC is booked as `BY_HAND`.

A Job on a PPU that is gone is RUNNING for some minutes before the Manager says UNKNOWN.
A run that ends before that, because `stall_minutes` is much shorter than its default, can
be `FAIL` by K3; `report` judges it again.

| Verdict | Exit code | Meaning |
|---|---|---|
| `PASS` | 0 | All rules hold and all orders are complete |
| `FAIL` | 1 | A rule is broken; `broken` says which |
| `INCOMPLETE` | 2 | Time is over, nothing changes any more, or a person must act; `stops` says where and why |
| `NOT VERIFIED` | 3 | No rule is broken, but there was no log of the PPUs (`--ppu-logs`), a planned fault never came, as far as is known, or only the deleted first part of the log of the Manager can prove K8 (`not_proved`). Not a PASS and no acceptance |
| | 4 | Refused before anything was started. Or `is not judged`: the run is over, but the Manager did not answer the judge; use `report` |

## Scenario

| Field | Default | |
|---|---|---|
| `schema`, `name`, `seed` | | `plasma.virtual-factory.scenario/1` |
| `controller` | `http://127.0.0.1:18180` | |
| `transport` | `rest` | Or `modbus://ADDRESS:PORT`: only the messages of the machine |
| `orders[]` | | Run one after the other |
| `.target`, `.make_up` | , 0 | Good units; more ICs allowed for FAIL and UNKNOWN |
| `.ppus`, `.sites` | 8, 8 | A number, or the names of the PPUs; Sites 1 to n of each |
| `.ic`, `.operations` | `STM32F103C8T6`, all three | |
| `handler.load_s`, `.unload_s` | 0.5 | Seconds, or `[least, most]`, by the seed |
| `handler.arms` | 0 | 0: a hand for each Site. 1 to 8: arms that serve all Sites in turn |
| `handler.poll_s`, `.settle_s` | 0.2, 5 | `settle_s`: [why](../../../docs/development/handler-integration.md) |
| `limits.max_minutes`, `.stall_minutes` | 60, 5 | |
| `faults[]` | none | [Planned faults](#planned-faults) |

The same seed gives the same orders, firmware and times of the hand. The order of
parallel Jobs can differ, so compare outcomes, not time stamps.

## Planned faults

`{"kind": "jam", "every": 500, "seconds": 2}`: once in each 500 ICs of an order, at a
place that the seed gives; or `"at": 40`: at the 40th IC only. `seconds` is only for the
kinds that show a time here. The same scenario has the same faults at the same ICs, and a
run that goes on does no fault twice. Examples: `examples/faults.json`, `faults-modbus.json`.

| Kind | What the machine or the MES does wrong |
|---|---|
| `jam` (3 s) | All hands stand still; no message goes out |
| `slow_hand` (5 s), `ic_stays` (3 s) | The hand is late; the IC stays in the socket after its Job |
| `restart` | The control program of the machine starts again and knows only its book |
| `early_report` | Says "unloaded" while the IC is inside |
| `wrong_site` | The message names the next Site |
| `message_twice`, `message_late` (3 s), `message_old` | The same message at once again; much later again; the message before it again |
| `request_lost`, `answer_lost` | The message does not arrive; its answer does not arrive |
| `mes_gone` (5 s) | The MES does not look at its order |
| `order_twice`, `order_revision` | The MES sends the order again; sends a new revision with one more IC allowed |
| `credential_wrong` | A request with a credential that PLASMA does not know |
| `late_copy` | A message that was refused arrives again when its IC is out and the session is open. PLASMA must refuse it (`handler_event_stale`): a new session gives the Site a new `cycle_id`. **When PLASMA takes it, a Job runs on an empty socket and the run is `FAIL` (K3).** It needs a load before the session of its PPU, so it comes only at the start |

Only over Modbus TCP: `frame_partial` (half of a write, then closed), `frame_length` (a wrong
length), `line_silent` (3 s; half of a header, then nothing), `connection_cut` (closed before the
answer), `connection_fifth` (one connection more than the adapter serves).

`faults` in the report says how often each kind was done and what PLASMA answered. An answer
that such a fault must not get breaks K8. A fault makes no good unit: only K1 to K8 and the
target decide.

In the source tree, `mock_run.py` starts a real Manager with Mock PPUs, runs a scenario
against it, and can stop or kill the Manager, the adapter, a PPU or the simulator meanwhile.

## Equipment view

`report.json` (`equipment`), `report.html` and the page say where the time of each Site
went. It is added up from the journal and the books of the run, and decides nothing.

| | |
|---|---|
| Observed | The state that PLASMA showed last, and when |
| Derived | The activity: handling, waiting (for an arm, PLASMA, permission), working, stopped |
| Missing | `not known`: no answer, no line for 15 s, the simulator was killed or stopped, or a state this version does not know |

`programming` is the state RUNNING of the Manager. Alarms: Site held; no session for 10 s
while ICs are needed; session refused; no answer for 3 s; a refusal nobody expects; run
stopped. A run of a version before 0.3.0 is `not recorded`. This is not OEE, and times of
Mock PPUs say nothing about a real line.

## Rules

| | |
|---|---|
| K1 | Every IC went into one free socket once and came out of the same socket once; never two ICs in one |
| K2 | No load has two Jobs |
| K3 | The bins agree with the Manager, every Job ran at the PPU and Site where the machine put the IC, and the PPUs did these Jobs and no other |
| K4 | Not more good units than the target |
| K5 | No IC was taken out without permission |
| K6 | No UNKNOWN reached a bin |
| K7 | The order ended and no IC is left inside |
| K8 | No refusal that a correct machine does not get, and no wrong answer to a planned fault. `handler_event_stale` is expected only with the whole proof: it answers a `PresentationReady`; its IC only came back; the accounts of the Manager and the PPUs agree and its load never got a Job; and the log of the Manager shows that a session start gave this Site another number. For this the folder of `--ppu-logs` must also hold the `production-log` folder of one Manager, whole: no line missing, twice, cut or unreadable, every durable group complete, from the acceptance of the order to its end, with the RUN.INTENT of each of its Jobs. A log with a gap cannot show that something did not happen, so without this the run is `FAIL`. One exception, `NOT VERIFIED`: the Manager deletes its oldest log files in a long run. It applies only when the first line that is left shows that the Manager opened this file after a complete one, the order was open then, the load is not in the rest of the log, the rest is whole and has the RUN.INTENT of each Job that began in it, and no other rule is broken. For a full proof give the permanent copy: put the files of `production-history` into a folder named `production-log` |

The Mock PPUs log which Jobs they took, not their results: a PASS that the PPU and
the Manager both report wrongly is not found.
