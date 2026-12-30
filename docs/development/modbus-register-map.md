# Modbus TCP register map, version 1.0

For the builder of a machine whose PLC speaks Modbus TCP. It carries the same
handshake as REST: read [Handler integration](handler-integration.md) first; its
four guarantees and its bins apply here without change. **Mock PPUs only**, until
AF-06. Nothing here permits a movement on real hardware.

`plasmactl modbus serve` is a translator between these registers and the Manager.
It is off unless somebody starts it, and it decides nothing: every permission
comes from the Manager.

## 1. Basics

| Subject | Rule |
|---|---|
| Roles | PLC = Modbus client (master). PLASMA adapter = server (slave). PLASMA never calls the PLC |
| Functions | **FC03** Read Holding Registers, **FC16** Write Multiple Registers. Any other: exception 01 |
| Addresses | 0-based, as sent in the frame. Address 1000 is `41001` (or `401001`) in the 1-based notation |
| Unit Identifier | Not used; any value is accepted and returned. Send 0xFF (Implementation Guide V1.0b) |
| Limits | 125 registers in one read, 123 in one write (Modbus Application Protocol V1.1b3) |
| Register | 16 bits, big-endian |
| `u32` | Two registers, **high word first**. Many PLCs need a word swap |
| `cycle_id` | 16 bytes in 8 registers, in the order of the hexadecimal text. Copy it; never calculate with it |
| Text | ASCII, two characters in each register, first one in the high byte, filled with 0 |
| Bit 0 | The least significant bit |
| 0 | Always means "nothing" or "not permitted". A cleared PLC memory never permits a movement |

**Site number** `n` = (PPU slot - 1) x 8 + `site_id`, from 1 to 64. The slot of each PPU is fixed in the adapter's start options. A PPU with
fewer than 8 Sites leaves its other numbers `NOT_SERVED`.

## 2. Areas

| Area | First address | One block | Blocks | Last address | Access |
|---|---|---|---|---|---|
| Overview | 0 | 56 | 1 | 55 | FC03 |
| Site status | 1000 | 15 | 64 | 1959 | FC03 |
| Site command | 2000 | 15 | 64 | 2959 | FC16 |
| PPU name | 3000 | 32 | 8 | 3255 | FC03 |
| Order of a Site | 10000 | 120 | 64 | 17679 | FC03 |

A read must stay inside one area. Anything else: exception 02. One PPU (8 Sites x 15 = 120 registers) fits into one read, and into one write.

## 3. Overview (address 0)

For lamps, screens and finding Sites with work. **Never move a clamp because of a mask: a mask has no `cycle_id`.**

| Offset | Size | Field | Meaning |
|---|---|---|---|
| 0 | 1 | `magic` | 0x504C ("PL") |
| 1 | 1 | `map_major` | 1. Another value: stop |
| 2 | 1 | `map_minor` | 0. Higher: only additions |
| 3 | 1 | `link` | 0 none, 1 OK, 2 Manager does not answer, 3 credential refused |
| 4 | 1 | `heartbeat` | Goes up with each successful read from the Manager, wraps at 65535 |
| 5 | 1 | `age_ms` | Age of the data shown. 65535: there is no data |
| 6 | 1 | `sites_per_ppu` | 8 |
| 7 | 1 | `ppu_slots` | Slots in use |
| 8 | 8 | reserved | 0 |
| 16 | 4 | `SERVED` | Site belongs to an open Work Order of this Handler |
| 20 | 4 | `MAY_LOAD` | `EMPTY` with a session |
| 24 | 4 | `BUSY` | `LOADED`, `GRANTED`, `RUNNING` or `TERMINAL` |
| 28 | 4 | `UNLOAD_PERMITTED` | As in the Site block |
| 32 | 4 | `PASS` | As in the Site block |
| 36 | 4 | `FAIL` | As in the Site block |
| 40 | 4 | `NOT_PROCESSED` | As in the Site block |
| 44 | 4 | `HELD` | A person must act |
| 48 | 4 | `ALARM` | As in the Site block |
| 52 | 4 | `REFUSED` | The last command of this Site has an answer of 10 or higher |

**64-Site mask:** Site `n` is bit (n-1) mod 16 of register (n-1) div 16. PPU slot 1 is the low byte of the first register, slot 2 its high byte.

## 4. Site status (address 1000 + (n-1) x 15)

| Offset | Size | Field | Meaning |
|---|---|---|---|
| 0 | 1 | `state` | See below |
| 1 | 1 | `flags` | See below |
| 2 | 1 | `answer_seq` | `command_seq` of the last command answered |
| 3 | 1 | `answer_code` | Section 6 |
| 4 | 2 | `load_seq` | u32, last accepted number |
| 6 | 8 | `cycle_id` | The one-time number of this load. A new session gives an `EMPTY` Site a new one |
| 14 | 1 | `order_low` | Low register of `order_key`. Changed: read the order block again before the next IC |

| `state` | Name | The machine |
|---|---|---|
| 0 | `NOT_SERVED` | Does nothing. No open order has this Site |
| 1 | `EMPTY` | With `SESSION_OPEN`: loads an IC of this order, clamps it, sends command 1. Without: waits |
| 2 | `LOADED` | Waits |
| 3 | `GRANTED` | Waits |
| 4 | `RUNNING` | Waits |
| 5 | `TERMINAL` | **Waits.** The result is known, the Site is not released |
| 6 | `UNLOAD` | Takes the IC out if `UNLOAD_PERMITTED` is set, then sends command 2 |
| 7 | `HELD` | Does not touch the Site, calls a person |
| 255 | `UNAVAILABLE` | Does not touch the Site. PLASMA cannot say what is true now |
| other | | As 255 |

| Bit of `flags` | Name | Meaning |
|---|---|---|
| 0 | `SESSION_OPEN` | A session takes ICs on this Site |
| 1 | `UNLOAD_PERMITTED` | The only permission to open the clamp. Copied from the Manager |
| 2 | `SITE_RELEASED` | PLASMA has released the Site |
| 3 | `ELECTRICAL_SAFE` | **Always 0 until AF-06.** A real machine must not unload while it is 0 |
| 4 | `ALARM` | An unloading was reported without permission |
| 8 | `PASS` | Good bin |
| 9 | `FAIL` | Reject bin |
| 10 | `UNKNOWN` | Never a good part; the state is `HELD` |
| 11 | `NOT_PROCESSED` | Not programmed; may be loaded again as a new load |

Bits 8 to 11: at most one, and none before the result. All others are 0.

## 5. Site command (address 2000 + (n-1) x 15)

| Offset | Size | Field | Meaning |
|---|---|---|---|
| 0 | 1 | `command` | 1 `PresentationReady`, 2 `UnloadAcknowledged`, 0 = no command for this Site |
| 1 | 1 | `command_seq` | Any number of the PLC; comes back as `answer_seq`. It decides nothing |
| 2 | 2 | `order_key` | u32. The order the machine is **set up for**, kept since the set-up. Not copied from the Site |
| 4 | 2 | `load_seq` | u32, higher than the one shown, for command 1. 0 for command 2 |
| 6 | 8 | `cycle_id` | Of the IC in this socket |
| 14 | 1 | `site_number` | `n` again. Finds a wrong array index |

- **One write = whole blocks.** Start at the first register of a Site, 1 to 8 complete blocks. Everything else is exception 02 or 03 and
  **no** command of that write is done. The adapter keeps no command registers: reading this area is exception 02.
- The commands of one write are independent. Each Site has its own answer.
- **The Modbus answer says "received". It never says "accepted".** Read the Site status.
- There is no command for UNKNOWN, `SiteCleared`, Continue, Stop, orders or sessions. 3 and above: `answer_code` 16.

## 6. `answer_code`

| Code | Name | From the Manager | The PLC |
|---|---|---|---|
| 0 | none | | No command since the adapter started. Read the state |
| 1 | `ACCEPTED` | 200, `duplicate` false | Goes on |
| 2 | `DUPLICATE` | 200, `duplicate` true | Goes on |
| 10 | `STALE` | `handler_event_stale`, `work_order_site_mismatch` | Reads the state. Never sends a new `cycle_id` for the same IC: section 10, rule 4 |
| 11 | `LOAD_SEQ_NOT_RISING` | `handler_load_seq_not_rising` | Uses a higher number |
| 12 | `SESSION_NOT_OPEN` | `handler_session_not_open` | PLASMA did not take this IC, and the next session does not take it with this `cycle_id`: section 10, rule 4 |
| 13 | `UNLOAD_NOT_PERMITTED` | `handler_unload_not_permitted` | Stops this Site and calls a person |
| 14 | `ORDER_MISMATCH` | adapter: `order_key` is not the order of this Site | Set-up is wrong. Reads the order block |
| 15 | `NOT_SERVED` | adapter, or `work_order_not_found` | No open order has this Site |
| 16 | `COMMAND_INVALID` | adapter, or `invalid_request` | Error in the PLC program |
| 17 | `CREDENTIAL_REFUSED` | any 401 or 403 | Calls the Owner |
| 19 | `REFUSED_OTHER` | any other 4xx | Reads the state |
| 30 | `NO_ANSWER` | none, or 5xx | **Not known.** Sends the same command again, or reads the state |
| 31 | `NOT_SENT` | adapter: no time left, or the Manager could not be read | Sends the same command again |

10 to 19: nothing was started. Answers live in memory only and are 0 after an adapter restart.

## 7. PPU name (address 3000 + (slot-1) x 32)

First 64 characters of the PPU alias; a character that is not ASCII is shown as `?`. For commissioning: compare it with the label at the machine before the first IC.

## 8. Order of a Site (address 10000 + (n-1) x 120)

| Offset | Size | Field | Meaning |
|---|---|---|---|
| 0 | 2 | `order_key` | u32: first 4 bytes of SHA-256 of the Work Order ID; 0 becomes 1. 0 = no order |
| 2 | 2 | `revision` | u32 |
| 4 | 1 | `ppu_class` | 1 Mock. 0 any other: do not start |
| 5 | 3 | reserved | 0 |
| 8 | 32 | `work_order_id` | Text, up to 64 |
| 40 | 48 | `icpn` | Text, up to 96. Which IC to load |
| 88 | 32 | `lot` | Text, up to 64 |

Two open orders may name one Handler, on different Sites. A Site has at most one open order (AF-02), so "order of Site n" is never
ambiguous and the adapter chooses nothing. Counts and the end of an order: REST, for the MES.

## 9. Example frames

Site 10 (slot 2, `site_id` 2), order `WO-1`, `cycle_id` `0123456789abcdef0123456789abcdef`.

| Frame | Bytes |
|---|---|
| Read status of slot 2 | `00 01 00 00 00 06 ff 03 04 60 00 78` |
| `PresentationReady`, `command_seq` 7, `load_seq` 7 | `00 02 00 00 00 25 ff 10 08 57 00 0f 1e 00 01 00 07 8f f4 01 10 00 00 00 07 01 23 45 67 89 ab cd ef 01 23 45 67 89 ab cd ef 00 0a` |
| Its answer: received | `00 02 00 00 00 06 ff 10 08 57 00 0f` |

`order_key` of `WO-1` is `8f f4 01 10`.

## 10. What the PLC program must do

Each Site on its own:

| It reads | It does |
|---|---|
| `EMPTY`, `SESSION_OPEN`, `order_low` as set up, socket empty | Loads and clamps an IC, a sensor sees it, sends command 1 |
| `UNLOAD`, `UNLOAD_PERMITTED`, and the `cycle_id` is that of this IC | Takes the IC out into the bin of its result, a sensor sees the empty socket, sends command 2 |
| `HELD`, `ALARM`, or answer 13, 16 or 17 | Does not touch the Site, calls a person |
| anything else | Waits |

1. After a failed read, a closed connection or a stop of the PLC, set its copy of
   the registers to 0. Otherwise it goes on with an old permission.
2. Keep the `cycle_id` of the IC in each socket, and the `order_key` of the set-up,
   in memory that survives a power failure.
3. Read the Site block immediately before each movement.
4. An IC that PLASMA never took (the Site shows `EMPTY`) comes out only if
   `SESSION_OPEN` is 0, or if `cycle_id` is not the one that was sent for it. A
   waiting time proves nothing. Otherwise: rule 5, or have the session stopped first.
   It may be loaded again as a new load.
   [Why, and what this does not permit](handler-integration.md#before-you-take-out-an-ic-that-plasma-never-took).
   `UNAVAILABLE` is not `EMPTY`. With `NOT_SERVED` and `link` 1 the order has ended:
   take it out. This is normal at the end of an order, on Sites that were loaded just
   before it.
   **`SESSION_OPEN` 0 alone is never a permission:** a Job may still run. On a real
   machine no rule here permits a movement (AF-06).
5. No answer, 30 or 31: send the same command again. It cannot start a second Job.

| Time | Value |
|---|---|
| PLC reads | At least twice a second. This is its sign of life; there is no register for it |
| Data | At most 100 ms old when the read arrives, and a Site never older than its own last command; otherwise the adapter asks the Manager first |
| Manager silent | After 1 s all Sites are `UNAVAILABLE`. No old value is shown |
| Commands of one write | Sent at the same time, at most 8 on their way for all connections; the write is answered when all have ended. 2 s together; the rest is `NOT_SENT` |
| PLC waits for an answer | 3 s, then it closes the connection and connects again. One request at a time |
| More than 2 PPUs | Use up to 4 connections, each for its own PPUs (8 PPUs: 2 each). One connection visits them in turn, so every answer waits for the round. All commands of one Site go over the same connection. With all 4 in use, a new connection after a broken cable can be refused for up to 10 s, until the old one is closed: try again |
| Connection without a request | Closed after 10 s |
| PLC silent | No state changes. A Job that runs ends normally, the Site waits, others go on |

After a restart of the adapter all answers are 0 and the states are read again.
After a restart of the Manager, and after a session was refused or ended, a Site has
no permission until the MES or the Owner opens
[a new session](handler-integration.md#sessions-the-part-of-the-mes); a PLC cannot do
that. It waits, also when the target of the order is reached.

## 11. Starting the adapter

```bash
plasmactl modbus serve --manager-url http://127.0.0.1:18180 --credential-file cell-1.token \
  --listen 192.168.50.1:502 --client 192.168.50.10 --ppu ppu-01 --ppu ppu-02
```

- One adapter serves one Handler credential and up to 8 PPUs. The order of `--ppu`
  is the order of the slots: compare the PPU names (section 7) with the labels at
  the machine before the first IC.
- It does not start without a credential file (mode 0600), without `--client`, or
  with an address that is not private IPv4. At most 4 connections.
- Port 502 needs a privilege on Linux. Another port is possible.
- Service, network and firewall: [Modbus TCP adapter](../deployment/modbus-adapter.md).
- Another host than the Controller: `--manager-url https://…`, as for the
  [machine API](../deployment/local-control-station.md).

**Modbus has no login and no encryption.** Whoever is on the network of the PLC can
speak as the PLC: read orders, and report an IC that is not there. The client list
does not stop a forged address. So use a network interface or VLAN for the PLC
alone, without routing, and a firewall that lets only the PLC reach this port.
Never forward the port. What nobody can do over Modbus: act as the Owner, clear a
Site, acknowledge an UNKNOWN, stop, continue, or make orders and sessions.
