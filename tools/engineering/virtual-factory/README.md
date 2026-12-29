# PLASMA Virtual Factory

Plays the factory around a real Controller: the MES that sends Work Orders and the
machine that loads and unloads ICs. A tool of its own: it is in no Controller
package, starts no service, and the Controller does not know it. **Mock PPUs only**,
and no result of it is a hardware result.

It never makes a PASS. Each result is read from the Manager and compared with the
machine's own account of its ICs and with the log of the Mock PPUs.

The machine speaks REST or Modbus TCP; the MES always uses REST. This version has no
planned faults and no Web UI.

## Use

Python 3.12, a source tree, and on the Controller:

1. The Mock Fleet runs (the Owner starts it in the Console).
2. A machine credential with the actions `observe` and `submit`, whose Sites are on
   Mock PPUs only. See [the Manager contract](../../../docs/development/plasma-manager.md).

```bash
cd tools/engineering/virtual-factory
python -m virtual_factory check  examples/64-sites.json --credential-file cell.token
python -m virtual_factory run    examples/64-sites.json --credential-file cell.token \
  --out run-1 --ppu-logs /path/to/mock-ppu-logs
python -m virtual_factory report run-1 --credential-file cell.token --ppu-logs …
```

`check` starts nothing. A killed `run` goes on with the same command and `--out`.
On another host: `"controller": "https://…"`.

**Over Modbus TCP.** Start the [adapter](../../../docs/deployment/modbus-adapter.md)
with the same credential file and all PPUs of the scenario, and state its address:
`"transport": "modbus://10.0.0.5:1502"`. Everything else stays as it is, also the plan
hash, so both runs of a scenario can be compared. The simulator finds the slots by the
PPU names and uses one connection for each PPU, at most 4.

**`INCOMPLETE` with `HELD` Sites.** A Job without a known end, for example because the
Manager was stopped in the middle, is UNKNOWN. The simulator never decides about it.
The Owner acknowledges it and clears the Site; then start the same `run` again. The
IC is booked as `BY_HAND`.

| Verdict | Exit code | Meaning |
|---|---|---|
| `PASS` | 0 | All rules hold and all orders are complete |
| `FAIL` | 1 | A rule is broken; `broken` says which |
| `INCOMPLETE` | 2 | Time is over, nothing changes any more, or a person must act; `stops` says where and why |
| `NOT VERIFIED` | 3 | The rules hold, but there was no log of the PPUs (`--ppu-logs`) |
| | 4 | Refused before anything was started |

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

The same seed gives the same orders, firmware and times of the hand. The order of
parallel Jobs can differ, so compare outcomes, not time stamps.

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
| K8 | No refusal that a correct machine does not get |

The Mock PPUs log which Jobs they took, not their results: a PASS that the PPU and
the Manager both report wrongly is not found.
