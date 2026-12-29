"""The Handler's messages over Modbus TCP, for a PLC. Written from
docs/development/modbus-register-map.md alone: nothing of the adapter is used here,
so a mistake there cannot repeat itself on this side."""
from __future__ import annotations

import hashlib
import random
import socket
import struct
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from .handler import READY, Key, Site
from .rest import Refused

CONNECTIONS, WAIT_S = 4, 3.0
MAGIC, MAP, LINK_OK, MOCK = 0x504C, 1, 1, 1
STATUS, COMMAND, NAMES, ORDER = 1000, 2000, 3000, 10000
NOT_SERVED, UNAVAILABLE = 0, 255
STATES = {1: "EMPTY", 2: "LOADED", 3: "GRANTED", 4: "RUNNING", 5: "TERMINAL", 6: "UNLOAD", 7: "HELD"}
RESULTS = {1: "PASS", 2: "FAIL", 4: "OUTCOME_UNKNOWN", 8: "NOT_PROCESSED"}
STALE = 10
#: answer_code -> the name of the same answer over REST; 0, 30 and 31 say that nothing is known.
ANSWERS = {0: "NOT_KNOWN", 1: "ACCEPTED", 2: "DUPLICATE", STALE: "handler_event_stale",
           11: "handler_load_seq_not_rising", 12: "handler_session_not_open",
           13: "handler_unload_not_permitted", 15: "work_order_not_found", 30: "NOT_KNOWN", 31: "NOT_KNOWN"}


@dataclass(eq=False)                    # the same command twice is two commands
class Command:
    slot: int
    site: int                           # 1 to 64
    kind: int
    load_seq: int
    cycle: bytes
    seq: int = 0
    answer: str | None = None


class Line:
    """One connection with one request at a time. After a failure it is closed, and
    the next request connects again."""

    def __init__(self, address: str):
        host, _, port = address.removeprefix("modbus://").rpartition(":")
        self.address, self.lock = (host, int(port)), threading.Lock()
        self.waiting: list[Command] = []                    # that no write has taken yet
        self.seq = random.randrange(0xFFFF)                 # not the answer of a run before this one
        self._peer: socket.socket | None = None
        self._count, self.cut = 0, False                     # cut: a planned fault, before the answer

    def ask(self, pdu: bytes) -> bytes:
        try:
            if self._peer is None:
                self._peer = socket.create_connection(self.address, WAIT_S)
                self._peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._count = (self._count + 1) & 0xFFFF
            self._peer.sendall(struct.pack(">HHHB", self._count, 0, len(pdu) + 1, 0xFF) + pdu)
            if self.cut:
                self.cut = False
                raise ConnectionError("cut by the plan")
            transaction, protocol, length, _ = struct.unpack(">HHHB", self._receive(7))
            answer = self._receive(length - 1)
            if (transaction, protocol, answer[:1]) != (self._count, 0, pdu[:1]):
                raise ConnectionError(f"not the answer to this request: {answer[:2].hex()}")
            return answer
        except OSError:
            self.close()
            raise

    def _receive(self, size: int) -> bytes:
        data = b""
        while len(data) < size:
            part = self._peer.recv(size - len(data))
            if not part:
                raise ConnectionError("closed")
            data += part
        return data

    def read(self, first: int, count: int) -> bytes:
        data = self.ask(struct.pack(">BHH", 3, first, count))[2:]
        if len(data) != count * 2:
            raise ConnectionError("not as many registers as asked for")
        return data

    def close(self) -> None:
        if self._peer is not None:
            self._peer.close()
            self._peer = None


def slots(line: Line, ppus: list[str]) -> dict[str, int]:
    """PPU -> its slot, by the names that the adapter shows."""
    magic, major, _, link, _, _, _, used = struct.unpack(">8H", line.read(0, 8))
    if (magic, major) != (MAGIC, MAP):
        raise Refused(f"register map {magic:#x}/{major}; this version reads {MAGIC:#x}/{MAP}")
    if link != LINK_OK:
        raise ConnectionError(f"the Modbus adapter has no link to the Manager ({link})")
    shown = [line.read(NAMES + 32 * slot, 32).rstrip(b"\0") for slot in range(used)]
    names = {ppu: ppu.encode("ascii", "replace")[:64] for ppu in ppus}
    if wrong := [ppu for ppu, name in names.items() if shown.count(name) != 1]:
        raise Refused(f"the Modbus adapter does not show one PPU {', '.join(wrong)}")
    return {ppu: shown.index(name) for ppu, name in names.items()}


def check(address: str, ppus: list[str]) -> dict[str, int]:
    line = Line(address)
    try:
        return slots(line, ppus)
    except OSError as exc:
        raise Refused(f"{address}: {exc}") from exc
    finally:
        line.close()


class ModbusTransport:
    """Up to four connections, each for its own PPUs."""

    def __init__(self, address: str, order_id: str, ppus: list[str]):
        self.ppus, self.order_id = ppus, order_id.encode()
        self.key = int.from_bytes(hashlib.sha256(self.order_id).digest()[:4], "big") or 1
        self.lines = [Line(address) for _ in ppus[:CONNECTIONS]]
        self.slots: dict[str, int] = {}
        self._mine: set[int] = set()                        # Sites whose order block was read
        self._pool = ThreadPoolExecutor(len(self.lines))

    def close(self) -> None:
        self._pool.shutdown()
        for line in self.lines:
            line.close()

    def read(self) -> dict[Key, Site] | None:
        try:
            if not self.slots:
                self.slots = slots(self.lines[0], self.ppus)
            parts = list(self._pool.map(self._read, range(len(self.lines))))
        except OSError:
            return None
        return {key: site for part in parts for key, site in part.items()}

    def _read(self, number: int) -> dict[Key, Site]:
        line, seen = self.lines[number], {}
        with line.lock:
            if struct.unpack(">4H", line.read(0, 4))[3] != LINK_OK:
                raise ConnectionError("no link to the Manager")
            for ppu in self.ppus[number::len(self.lines)]:
                data = line.read(STATUS + self.slots[ppu] * 120, 120)
                for site_id in range(1, 9):
                    state, flags, _, _, load_seq, cycle, low = struct.unpack_from(">4HI16sH", data, site_id * 30 - 30)
                    if state != UNAVAILABLE and (state == NOT_SERVED or low != self.key & 0xFFFF):
                        continue                            # no order, or another one, has this Site
                    if state != UNAVAILABLE and not self._is_mine(line, self.slots[ppu] * 8 + site_id):
                        continue
                    seen[ppu, site_id] = Site(
                        STATES.get(state, "UNAVAILABLE"), bool(flags & 1), bool(flags & 2),
                        RESULTS.get(flags >> 8), cycle.hex(), load_seq)
        return seen

    def _is_mine(self, line: Line, site: int) -> bool:
        """The order block, read once for each Site: ``order_low`` is only half of the key."""
        if site not in self._mine:
            key, _, ppu_class, name = struct.unpack(">IIH6x64s", line.read(ORDER + (site - 1) * 120, 40))
            if (key, ppu_class, name.rstrip(b"\0")) == (self.key, MOCK, self.order_id):
                self._mine.add(site)
        return site in self._mine

    def line(self, key: Key) -> Line:
        return self.lines[self.ppus.index(key[0]) % len(self.lines)]

    def send(self, event: str, key: Key, site: Site) -> str:
        """The commands that wait for the same PPU go out in one write, as a PLC does it."""
        slot, line = self.slots[key[0]], self.line(key)
        command = Command(slot, slot * 8 + key[1], *((1, site.load_seq + 1) if event == READY else (2, 0)),
                          bytes.fromhex(site.cycle_id))
        line.waiting.append(command)
        with line.lock:
            if command.answer is None:
                self._write(line, command)
        return command.answer

    def _write(self, line: Line, own: Command) -> None:
        now = {own.site: own}
        for other in list(line.waiting):
            if other.slot == own.slot:
                now.setdefault(other.site, other)
        blocks = {}
        for number, command in now.items():
            line.waiting.remove(command)
            command.answer, command.seq = "NOT_KNOWN", line.seq % 0xFFFF + 1
            line.seq = command.seq
            blocks[number] = struct.pack(">HHII16sH", command.kind, command.seq, self.key,
                                         command.load_seq, command.cycle, number)
        first, last = min(blocks), max(blocks)
        data = b"".join(blocks.get(number, bytes(30)) for number in range(first, last + 1))
        try:
            line.ask(struct.pack(">BHHB", 16, COMMAND + (first - 1) * 15, len(data) // 2, len(data)) + data)
            shown = line.read(STATUS + (first - 1) * 15, len(data) // 2)
        except OSError:
            return                                          # sent, perhaps done
        for number, command in now.items():
            state, _, seq, code = struct.unpack_from(">4H", shown, (number - first) * 30)
            if seq == command.seq:
                # The map has one code for "not this load" and "not a Site of this order".
                command.answer = "work_order_site_mismatch" if (code, state) == (STALE, NOT_SERVED) else (
                    ANSWERS.get(code, f"answer_code {code}"))
