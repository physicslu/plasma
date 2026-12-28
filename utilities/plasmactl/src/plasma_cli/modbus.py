"""Modbus TCP for the Handler of a Work Order (AF-04). Mock PPUs only.

A translator: the state of each Site from the Manager into registers, two commands
out of registers into the Manager's Handler events. It keeps no state that matters,
repeats nothing and decides nothing that could permit a movement; each check of its
own can only refuse. Register map: docs/development/modbus-register-map.md.
"""
from __future__ import annotations

import hashlib
import ipaddress
import socket
import struct
import sys
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

from . import api
from .programming import ORDERS

SITES = 64
OVERVIEW, STATUS, COMMAND, NAMES, ORDER = 0, 1000, 2000, 3000, 10000
#: First address -> registers of one block, number of blocks.
READABLE = {OVERVIEW: (56, 1), STATUS: (15, SITES), NAMES: (32, 8), ORDER: (120, SITES)}
STATES = {"EMPTY": 1, "LOADED": 2, "GRANTED": 3, "RUNNING": 4, "TERMINAL": 5, "UNLOAD": 6, "HELD": 7}
UNAVAILABLE = 255
SESSION_OPEN, UNLOAD_PERMITTED, SITE_RELEASED, ELECTRICAL_SAFE, ALARM = (1 << bit for bit in range(5))
RESULTS = {None: 0, "PASS": 1 << 8, "FAIL": 1 << 9, "OUTCOME_UNKNOWN": 1 << 10, "NOT_PROCESSED": 1 << 11}
OK, NO_MANAGER, CREDENTIAL = 1, 2, 3                                    # link
ACCEPTED, DUPLICATE, ORDER_MISMATCH, NOT_SERVED, INVALID = 1, 2, 14, 15, 16   # answer_code
CREDENTIAL_REFUSED, REFUSED_OTHER, NO_ANSWER, NOT_SENT = 17, 19, 30, 31
REFUSALS = {"handler_event_stale": 10, "work_order_site_mismatch": 10,
            "handler_load_seq_not_rising": 11, "handler_session_not_open": 12,
            "handler_unload_not_permitted": 13, "work_order_not_found": NOT_SERVED,
            "invalid_request": INVALID}
MAX_AGE_S, MANAGER_S, WRITE_S, IDLE_S, MAX_CLIENTS = .1, 1.0, 2.0, 10.0, 4
AT_ONCE = 8        # commands on their way to the Manager, of all connections together


def log(text: str) -> None:
    print(f"[modbus] {text}", file=sys.stderr, flush=True)


def order_key(order_id: str) -> int:
    return int.from_bytes(hashlib.sha256(order_id.encode()).digest()[:4], "big") or 1


def _text(value: str, registers: int) -> bytes:
    return value.encode("ascii", "replace")[:registers * 2].ljust(registers * 2, b"\0")


def _mask(sites: list[bool]) -> bytes:
    return struct.pack(">4H", *(sum(on << bit for bit, on in enumerate(sites[at:at + 16]))
                                for at in range(0, SITES, 16)))


class Refused(Exception):
    """A Modbus exception; nothing of the request was done."""


class Adapter:
    def __init__(self, url: str, ppus: list[str]):
        if api._credential is None:   # without one the Manager would take this process for the Owner
            raise api.FleetError("the Modbus adapter needs a machine credential")
        self.url, self.ppus = url, ppus
        self.handler = api._credential.partition(".")[0].removeprefix("plasma_mc_")
        self._lock, self._mark = threading.Lock(), threading.Lock()
        self._pool = ThreadPoolExecutor(AT_ONCE)
        self._link, self._heartbeat = 0, 0
        self._at = float("-inf")
        self._changed: dict[int, float] = {}                 # Site number -> end of its last command
        self._sites: dict[int, tuple[dict, dict]] = {}       # Site number -> order, Site
        self._answers: dict[int, tuple[int, int]] = {}       # Site number -> command_seq, answer_code

    # ------------------------------------------------------------------ Manager
    def view(self, numbers: Iterable[int] = ()) -> tuple[int, int, int, dict[int, tuple[dict, dict]]]:
        """Link, heartbeat, age in ms and all Sites, from one answer of the Manager.
        Read again if it is too old, or older than the last command of one of these
        Sites. Nothing old is kept after a failure."""
        asked = time.monotonic()
        with self._lock:
            if self._at < asked - MAX_AGE_S or any(     # equal: a coarse clock
                    self._at <= self._changed.get(number, self._at - 1) for number in numbers):
                link, why, sites, at = OK, "", {}, time.monotonic()
                try:
                    for order in api.manager_call(self.url, "GET", ORDERS, timeout=MANAGER_S)["work_orders"]:
                        if order.get("handler") != self.handler:
                            continue        # it submitted this one, another machine loads it
                        for site in order["sites"]:
                            if site["ppu_alias"] in self.ppus and 1 <= site["site_id"] <= 8:
                                number = self.ppus.index(site["ppu_alias"]) * 8 + site["site_id"]
                                if number in sites:
                                    raise api.FleetError("two open orders have the same Site")
                                self._status(sites.setdefault(number, (order, site)))   # readable, or no view
                                self._order(sites[number])
                    self._heartbeat = (self._heartbeat + 1) & 0xFFFF
                except Exception as exc:  # noqa: BLE001 - whatever it was, nothing is known now
                    link = CREDENTIAL if getattr(exc, "status", 0) in (401, 403) else NO_MANAGER
                    # Those who waited for this failure take it; they do not wait again.
                    why, sites, at = f": {exc or type(exc).__name__}", {}, time.monotonic()
                if link != self._link:
                    log(f"link {link}{why}")
                self._link, self._sites, self._at = link, sites, at
            age = int((time.monotonic() - self._at) * 1000) if self._link == OK else 0xFFFF
            return self._link, self._heartbeat, min(age, 0xFFFF), self._sites

    def _command(self, number: int, block: bytes, deadline: float, link: int,
                 sites: dict[int, tuple[dict, dict]]) -> int:
        """One command of one Site; its answer_code."""
        command, _, key, load_seq, cycle, repeated = struct.unpack(">HHII16sH", block)
        if command not in (1, 2) or repeated != number or (command == 2 and load_seq):
            return INVALID
        if link != OK:
            return CREDENTIAL_REFUSED if link == CREDENTIAL else NOT_SENT
        if number not in sites:
            return NOT_SERVED
        order, site = sites[number]
        if key != order_key(order["work_order_id"]):
            return ORDER_MISMATCH
        body = {"event": "PresentationReady", "load_seq": load_seq} if command == 1 else {
            "event": "UnloadAcknowledged"}
        body.update(ppu_alias=site["ppu_alias"], site_id=site["site_id"], cycle_id=cycle.hex())
        left = deadline - time.monotonic()
        if left < .1:
            return NOT_SENT
        try:
            answer = api.manager_call(
                self.url, "POST", f"{ORDERS}/{quote(order['work_order_id'], safe='')}/handler-events",
                body, timeout=min(MANAGER_S, left))
            return {True: DUPLICATE, False: ACCEPTED}.get(answer.get("duplicate"), NO_ANSWER)
        except api.ManagerRefused as exc:
            return CREDENTIAL_REFUSED if exc.status in (401, 403) else REFUSALS.get(exc.code, REFUSED_OTHER)
        except Exception:  # noqa: BLE001 - sent, perhaps done
            return NO_ANSWER
        finally:
            with self._mark:        # never back in time: an older picture would count as new
                self._changed[number] = time.monotonic()

    # ---------------------------------------------------------------- registers
    @staticmethod
    def _status(served: tuple[dict, dict] | None, link: int = OK,
                answer: tuple[int, int] = (0, 0)) -> bytes:
        if served is None:              # none is known without a link
            return struct.pack(">4H22x", 0 if link == OK else UNAVAILABLE, 0, *answer)
        order, site = served
        state, flags = STATES.get(site["state"]), RESULTS.get(site.get("result"))
        if state is None or flags is None:      # of a newer Manager: no permission from it
            state, flags = UNAVAILABLE, 0
        else:
            for bit, on in ((SESSION_OPEN, site["session"] is not None),
                            (UNLOAD_PERMITTED, site["unload_permitted"] is True),
                            (SITE_RELEASED, site["site_released"] is True),
                            (ELECTRICAL_SAFE, site["electrical_safe_to_unload"] is True),
                            (ALARM, "alarm" in site)):
                flags |= bit * on
        return struct.pack(">4HI16sH", state, flags, *answer, min(site["load_seq"], 0xFFFFFFFF),
                           bytes.fromhex(api.require_id(site["cycle_id"], "Cycle ID")),
                           order_key(order["work_order_id"]) & 0xFFFF)

    @staticmethod
    def _order(served: tuple[dict, dict] | None) -> bytes:
        if served is None:
            return bytes(240)
        order = served[0]
        return (struct.pack(">IIH6x", order_key(order["work_order_id"]), order["revision"],
                            order["ppu_class"] == "mock")
                + _text(order["work_order_id"], 32) + _text(order["icpn"], 48) + _text(order["lot"], 32))

    def _overview(self, link: int, heartbeat: int, age: int, status: list[bytes]) -> bytes:
        fields = [struct.unpack(">4H", block[:8]) for block in status]
        return struct.pack(">8H16x", 0x504C, 1, 0, link, heartbeat, age, 8, len(self.ppus)) + b"".join(
            _mask([bool(rule(state, flags, code)) for state, flags, _, code in fields]) for rule in (
                lambda state, flags, code: state not in (0, UNAVAILABLE),
                lambda state, flags, code: state == 1 and flags & SESSION_OPEN,
                lambda state, flags, code: 2 <= state <= 5,
                lambda state, flags, code: flags & UNLOAD_PERMITTED,
                lambda state, flags, code: flags & RESULTS["PASS"],
                lambda state, flags, code: flags & RESULTS["FAIL"],
                lambda state, flags, code: flags & RESULTS["NOT_PROCESSED"],
                lambda state, flags, code: state == 7,
                lambda state, flags, code: flags & ALARM,
                lambda state, flags, code: code >= 10))

    def read(self, first: int, count: int) -> bytes:
        area = max((start for start in READABLE if start <= first))
        size, blocks = READABLE[area]
        if first + count > area + size * blocks:
            raise Refused(2)
        numbers = range((first - area) // size + 1, (first + count - 1 - area) // size + 2)
        if area == NAMES:
            data = b"".join(_text((self.ppus + [""] * 8)[slot - 1], 32) for slot in numbers)
        else:
            shown = numbers if area != OVERVIEW else range(1, SITES + 1) if first + count > 8 else ()
            link, heartbeat, age, sites = self.view(shown)
            if area == ORDER:
                data = b"".join(self._order(sites.get(number)) for number in numbers)
            else:
                data = [self._status(sites.get(number), link, self._answers.get(number, (0, 0)))
                        for number in (numbers if area == STATUS else range(1, SITES + 1))]
                data = b"".join(data) if area == STATUS else self._overview(link, heartbeat, age, data)
        skip = (first - area - (numbers[0] - 1) * size) * 2
        return data[skip:skip + count * 2]

    def write(self, first: int, data: bytes) -> None:
        """One to eight complete Site blocks, or nothing at all."""
        deadline = time.monotonic() + WRITE_S
        index, offset = divmod(first - COMMAND, 15)
        blocks = [data[at:at + 30] for at in range(0, len(data), 30)]
        if offset or index < 0 or len(data) % 30 or index + len(blocks) > SITES:
            raise Refused(2)
        link, _, _, sites = self.view()     # whose order it is; what is true now, the Manager decides

        def one(number: int, block: bytes) -> None:
            command, seq = struct.unpack(">HH", block[:4])
            if command:
                self._answers[number] = seq, self._command(number, block, deadline, link, sites)

        # Different Sites at the same time. All have ended before the PLC gets its
        # reply, so the next command of a Site always comes after this one.
        list(self._pool.map(one, range(index + 1, SITES + 1), blocks))

    def answer(self, pdu: bytes) -> bytes:
        """One request to one answer, or to a Modbus exception."""
        try:
            if pdu[0] not in (3, 16):
                raise Refused(1)
            if len(pdu) < 5:
                raise Refused(3)
            first, count = struct.unpack(">HH", pdu[1:5])
            if pdu[0] == 3:
                if len(pdu) != 5 or not 1 <= count <= 125:
                    raise Refused(3)
                return bytes((3, count * 2)) + self.read(first, count)
            if not 1 <= count <= 123 or len(pdu) != 6 + count * 2 or pdu[5] != count * 2:
                raise Refused(3)
            self.write(first, pdu[6:])
            return pdu[:5]
        except Refused as exc:
            return bytes((pdu[0] | 0x80, exc.args[0]))


# --------------------------------------------------------------------- network
def _receive(peer: socket.socket, size: int, deadline: float) -> bytes:
    data = b""
    while len(data) < size:
        peer.settimeout(max(deadline - time.monotonic(), .001))
        part = peer.recv(size - len(data))
        if not part:
            raise ConnectionError("closed")
        data += part
    return data


def _talk(peer: socket.socket, answer: Callable[[bytes], bytes]) -> None:
    while True:
        deadline = time.monotonic() + IDLE_S
        transaction, protocol, length, unit = struct.unpack(">HHHB", _receive(peer, 7, deadline))
        if protocol or not 2 <= length <= 254:
            raise ConnectionError("not Modbus TCP")
        pdu = answer(_receive(peer, length - 1, deadline))
        peer.settimeout(WRITE_S)
        peer.sendall(struct.pack(">HHHB", transaction, 0, len(pdu) + 1, unit) + pdu)


def run(listener: socket.socket, clients: set[str], answer: Callable[[bytes], bytes]) -> None:
    """Serve listed clients until the listener is closed."""
    free, strangers = threading.BoundedSemaphore(MAX_CLIENTS), set()

    def serve(peer: socket.socket, name: str) -> None:
        try:
            with peer:
                peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                _talk(peer, answer)
        except OSError as exc:
            log(f"{name} disconnected: {exc}")
        finally:
            free.release()

    while True:
        try:
            peer, (host, port) = listener.accept()
        except OSError:
            if listener.fileno() < 0:
                return
            time.sleep(.1)
            continue
        if host not in clients or not free.acquire(blocking=False):
            peer.close()
            if host not in strangers and len(strangers) < 256:   # once for each address
                strangers.add(host)
                log(f"{host} refused: not a --client, or {MAX_CLIENTS} connections are open")
            continue
        log(f"{host}:{port} connected")
        threading.Thread(target=serve, args=(peer, f"{host}:{port}"), daemon=True).start()


def _address(text: str) -> str:
    try:
        address = ipaddress.IPv4Address(text)
    except ValueError:
        address = None
    if address is None or not address.is_private or address.is_unspecified or address.is_reserved:
        raise api.FleetError(f"{text!r} is not one private IPv4 address")
    return str(address)


def serve(url: str, listen: str, clients: list[str], ppus: list[str]) -> None:
    """Check every start option, then serve until the process ends."""
    host, _, port = listen.rpartition(":")
    host, allowed = _address(host), {_address(client) for client in clients}
    if not (port.isascii() and port.isdigit() and 1 <= int(port) <= 65535):
        raise api.FleetError("--listen is ADDRESS:PORT")
    if not 1 <= len(ppus) <= 8 or len(set(ppus)) != len(ppus) or not all(ppus):
        raise api.FleetError("--ppu names 1 to 8 different PPUs, in the order of their slots")
    api._origin(url, MANAGER_S)
    adapter = Adapter(url, ppus)
    try:
        listener = socket.create_server((host, int(port)))
    except OSError as exc:
        raise api.FleetError(f"cannot listen on {listen}: {exc.strerror}") from exc
    with listener:
        log(f"{listen} serves {', '.join(ppus)} for the Handler {adapter.handler}")
        run(listener, allowed, adapter.answer)
