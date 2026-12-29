"""Host-only: Modbus TCP for the Handler (AF-04) against a fake Manager.

``Plc`` is written from docs/development/modbus-register-map.md and shares no code
with the adapter, so one mistake cannot hide in both. No PLC, PPU or hardware.
"""
from __future__ import annotations

import json
import random
import re
import socket
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from plasma_cli import api, modbus
from plasma_cli.main import main

MAP = (Path(__file__).resolve().parents[3] / "docs/development/modbus-register-map.md").read_text()
CYCLE = "0123456789abcdef0123456789abcdef"
KEY = 0x8FF40110                                  # of WO-1, from the map
TOKEN = "plasma_mc_cell-1." + "s" * 43
ORDERS = "/api/programming/work-orders"


def site(number=1, alias="p1", **changes):
    return {"ppu_alias": alias, "site_id": number, "state": "EMPTY", "cycle_id": CYCLE,
            "load_seq": 6, "session": "b" * 32, "unload_permitted": False, "site_released": False,
            "electrical_safe_to_unload": False, **changes}


def order(*sites, name="WO-1", **changes):
    return {"work_order_id": name, "revision": 3, "ppu_class": "mock", "icpn": "STM32F103C8T6",
            "lot": "L-7", "handler": "cell-1", "sites": list(sites), **changes}


class Manager:
    """Stands in for ``api.manager_call``; ``answers`` are used up one by one, or are by Site."""

    def __init__(self, *orders):
        self.orders, self.reads, self.posts, self.answers = list(orders), 0, [], []
        self.down = None

    def __call__(self, url, method, route, body=None, *, timeout):
        assert 0 < timeout <= 1
        if method == "GET":
            assert route == ORDERS
            self.reads += 1
            if self.down:
                raise self.down
            return json.loads(json.dumps({"ok": True, "work_orders": self.orders}))
        self.posts.append((route, body))
        fine = {"ok": True, "duplicate": False}
        answer = (self.answers.get(body["site_id"], fine) if isinstance(self.answers, dict)
                  else self.answers.pop(0) if self.answers else fine)
        if isinstance(answer, Exception):
            raise answer
        return answer


class Plc:
    """Talks to the adapter in Modbus PDUs."""

    def __init__(self, answer):
        self.pdu, self.seq = answer, 0

    def read(self, first, count):
        reply = self.pdu(struct.pack(">BHH", 3, first, count))
        if reply[0] == 0x83:
            return reply[1]
        assert reply[:2] == bytes((3, count * 2)) and len(reply) == 2 + count * 2
        return struct.unpack(f">{count}H", reply[2:])

    def site(self, n):
        r = self.read(1000 + (n - 1) * 15, 15)
        return {"state": r[0], "flags": r[1], "seq": r[2], "code": r[3], "load_seq": r[4] << 16 | r[5],
                "cycle_id": "".join(f"{x:04x}" for x in r[6:14]), "order_low": r[14]}

    def mask(self, offset):
        words = self.read(offset, 4)
        return {n for n in range(1, 65) if words[(n - 1) // 16] >> (n - 1) % 16 & 1}

    def block(self, n, command, load_seq=0, key=KEY, cycle=CYCLE, site_number=None):
        self.seq = (self.seq + 1) & 0xFFFF
        return struct.pack(">HHII16sH", command, self.seq, key, load_seq, bytes.fromhex(cycle),
                           n if site_number is None else site_number)

    def write(self, n, *blocks):
        data = b"".join(blocks)
        return self.pdu(struct.pack(">BHHB", 16, 2000 + (n - 1) * 15, len(data) // 2, len(data)) + data)

    def send(self, n, command, *args, **kwargs):
        """One command; the answer_code that belongs to it."""
        assert self.write(n, self.block(n, command, *args, **kwargs))[0] == 16
        got = self.site(n)
        assert got["seq"] == self.seq
        return got["code"]


@pytest.fixture
def rig(monkeypatch):
    def build(*orders, ppus=("p1", "p2")):
        manager = Manager(*orders)
        monkeypatch.setattr(api, "_credential", TOKEN)
        monkeypatch.setattr(api, "manager_call", manager)
        manager.adapter = modbus.Adapter("http://127.0.0.1:1", list(ppus))
        return manager, Plc(manager.adapter.answer)
    return build


def refused(status, code):
    return api.ManagerRefused(status, code, None)


# ------------------------------------------------------------------ the map itself
def test_the_example_frames_of_the_map(rig):
    manager, plc = rig(order(site(2, "p2")))
    frames = [bytes.fromhex(f) for f in re.findall(r"^\| [^|]+ \| `((?:[0-9a-f]{2} ){9,}[0-9a-f]{2})` \|", MAP, re.M)]
    read, ready, reply = frames
    assert plc.pdu(ready[7:]) == reply[7:]
    assert manager.posts == [(f"{ORDERS}/WO-1/handler-events", {
        "event": "PresentationReady", "ppu_alias": "p2", "site_id": 2, "cycle_id": CYCLE, "load_seq": 7})]
    status = plc.pdu(read[7:])
    assert len(status) == 242 and struct.unpack(">4H", status[32:40]) == (1, 1, 7, 1)


def test_the_tables_of_the_map_name_what_the_adapter_uses():
    def table(section):
        text = re.search(rf"^## {section}\. .*?(?=^## )", MAP, re.M | re.S)[0]
        return {name: int(n) for n, name in re.findall(r"^\| (\d+) \| `(\w+)`", text, re.M)}

    states, codes, fields = table(4), table(6), table(4)
    assert {k: v for k, v in states.items() if k in modbus.STATES} == modbus.STATES
    assert codes == {"ACCEPTED": 1, "DUPLICATE": 2, "STALE": 10, "LOAD_SEQ_NOT_RISING": 11,
                     "SESSION_NOT_OPEN": 12, "UNLOAD_NOT_PERMITTED": 13, "ORDER_MISMATCH": 14,
                     "NOT_SERVED": 15, "COMMAND_INVALID": 16, "CREDENTIAL_REFUSED": 17,
                     "REFUSED_OTHER": 19, "NO_ANSWER": 30, "NOT_SENT": 31}
    assert (fields["SESSION_OPEN"], fields["UNLOAD_PERMITTED"], fields["ALARM"]) == (0, 1, 4)
    assert (fields["PASS"], fields["FAIL"], fields["UNKNOWN"], fields["NOT_PROCESSED"]) == (8, 9, 10, 11)


@pytest.mark.parametrize("shown, state, flags", [
    ({}, 1, 1), ({"session": None}, 1, 0), ({"state": "LOADED"}, 2, 1), ({"state": "GRANTED"}, 3, 1),
    ({"state": "RUNNING"}, 4, 1), ({"state": "TERMINAL", "result": "PASS"}, 5, 1 | 1 << 8),
    ({"state": "UNLOAD", "result": "PASS", "unload_permitted": True, "site_released": True}, 6, 0b111 | 1 << 8),
    ({"state": "UNLOAD", "result": "FAIL", "unload_permitted": True, "site_released": True}, 6, 0b111 | 1 << 9),
    ({"state": "UNLOAD", "result": "NOT_PROCESSED", "site_released": True}, 6, 0b101 | 1 << 11),
    ({"state": "HELD", "result": "OUTCOME_UNKNOWN", "session": None}, 7, 1 << 10),
    ({"state": "TERMINAL", "result": "PASS", "alarm": "X"}, 5, 0b10001 | 1 << 8),
    # Of a newer Manager: nothing that PLASMA says in new words permits anything.
    ({"state": "NEW", "unload_permitted": True}, 255, 0),
    ({"state": "UNLOAD", "result": "NEW", "unload_permitted": True}, 255, 0),
])
def test_what_a_site_shows(rig, shown, state, flags):
    _, plc = rig(order(site(3, **shown)))
    got = plc.site(3)
    assert (got["state"], got["flags"]) == (state, flags)
    if state != 255:
        assert (got["load_seq"], got["cycle_id"], got["order_low"]) == (6, CYCLE, KEY & 0xFFFF)
    assert plc.site(4) == {"state": 0, "flags": 0, "seq": 0, "code": 0, "load_seq": 0,
                           "cycle_id": "0" * 32, "order_low": 0}


def test_each_answer_of_the_manager_is_encoded_once(rig, monkeypatch):
    """A PLC reads far more often than the data changes; that was most of the adapter's CPU."""
    manager, plc = rig(order(*(site(n, p) for p in ("p1", "p2") for n in range(1, 9))))
    encoded, encode = [], modbus.Adapter._status
    monkeypatch.setattr(manager.adapter, "_status", lambda *args: encoded.append(1) or encode(*args))
    monkeypatch.setattr(modbus, "MAX_AGE_S", 60)
    for _ in range(5):
        plc.read(0, 8), plc.read(1000, 120), plc.read(1120, 120), plc.read(0, 56), plc.read(10000, 120)
    assert (manager.reads, len(encoded)) == (1, 16)
    assert plc.send(3, 2) == 1 and plc.site(3)["seq"] == plc.seq        # the answer is not in the old block
    assert (manager.reads, len(encoded)) == (2, 32)


def test_the_overview_and_its_masks(rig):
    _, plc = rig(order(site(1), site(8, session=None), site(2, "p2", state="RUNNING"),
                       site(8, "p2", state="UNLOAD", result="PASS", unload_permitted=True)),
                 order(site(3, state="HELD", result="OUTCOME_UNKNOWN"),
                       site(4, state="UNLOAD", result="FAIL", alarm="X"),
                       site(5, state="TERMINAL", result="NOT_PROCESSED"), name="WO-2"))
    head = plc.read(0, 16)
    assert head[:5] == (0x504C, 1, 0, 1, 1) and head[5] < 1000 and head[6:] == (8, 2) + (0,) * 8
    masks = [plc.mask(offset) for offset in range(16, 56, 4)]
    assert masks == [{1, 3, 4, 5, 8, 10, 16}, {1}, {5, 10}, {16}, {16}, {4}, {5}, {3}, {4}, set()]
    assert plc.send(1, 1, 7, key=1) == 14 and plc.mask(52) == {1}


def test_64_sites_on_8_ppus(rig):
    names = [f"ppu-{i}" for i in range(1, 9)]
    _, plc = rig(order(*(site(s, a, load_seq=i * 8 + s) for i, a in enumerate(names) for s in range(1, 9))),
                 ppus=names)
    assert [plc.site(n)["load_seq"] for n in range(1, 65)] == list(range(1, 65))
    assert plc.mask(20) == set(range(1, 65))
    text = b"".join(struct.pack(">H", r) for r in plc.read(3000 + 7 * 32, 32))
    assert text == b"ppu-8".ljust(64, b"\0")


def test_the_order_of_a_site(rig):
    _, plc = rig(order(site(1), site(2), icpn="I" * 96, name="W" * 64), order(site(1, "p2"), ppu_class="z2"))
    block = struct.pack(">120H", *plc.read(10000, 120))
    assert struct.unpack(">IIH", block[4 - 4:10]) == (modbus.order_key("W" * 64), 3, 1)
    assert (block[16:80], block[80:176], block[176:240]) == (b"W" * 64, b"I" * 96, b"L-7".ljust(64, b"\0"))
    assert plc.read(10000 + 8 * 120, 5) == (KEY >> 16, KEY & 0xFFFF, 0, 3, 0)     # not a Mock: 0
    assert plc.read(10000 + 2 * 120, 120) == (0,) * 120


def test_only_orders_of_this_handler_and_these_ppus(rig):
    _, plc = rig(order(site(1), handler="other"), {"work_order_id": "WO-9", "handler": None},
                 order(site(1, "p9"), site(9), site(2)))
    assert plc.mask(16) == {2}


# ------------------------------------------------------------------------ commands
@pytest.mark.parametrize("answer, code", [
    ({"ok": True, "duplicate": False}, 1), ({"ok": True, "duplicate": True}, 2), ({"ok": True}, 30),
    (refused(409, "handler_event_stale"), 10), (refused(409, "work_order_site_mismatch"), 10),
    (refused(409, "handler_load_seq_not_rising"), 11), (refused(409, "handler_session_not_open"), 12),
    (refused(409, "handler_unload_not_permitted"), 13), (refused(404, "work_order_not_found"), 15),
    (refused(400, "invalid_request"), 16), (refused(401, "machine_credential_refused"), 17),
    (refused(403, "machine_scope_denied"), 17), (refused(409, "something_new"), 19),
    (api.ManagerUnknown("lost"), 30), (RuntimeError("anything"), 30)])
def test_every_answer_of_the_manager(rig, answer, code):
    manager, plc = rig(order(site()))
    manager.answers = [answer]
    assert plc.send(1, 2) == code
    assert manager.posts == [(f"{ORDERS}/WO-1/handler-events", {
        "event": "UnloadAcknowledged", "ppu_alias": "p1", "site_id": 1, "cycle_id": CYCLE})]


def test_only_two_commands_exist(rig):
    manager, plc = rig(order(site()))
    for command in range(65536):
        block = plc.block(1, command, 0)
        manager.adapter.write(2000, block)
    assert [body["event"] for _, body in manager.posts] == ["PresentationReady", "UnloadAcknowledged"]
    assert plc.site(1)["code"] == 16


def test_what_the_adapter_refuses_itself(rig):
    manager, plc = rig(order(site(1)), order(site(2), name="WO-2"))
    assert plc.send(1, 1, 7, site_number=2) == 16           # a wrong index in the PLC program
    assert plc.send(1, 2, 7) == 16
    assert plc.send(1, 1, 7, key=KEY + 1) == 14
    assert plc.send(2, 1, 7) == 14                          # set up for WO-1, the Site is of WO-2
    assert plc.send(1, 1, 7, key=(KEY & 0xFFFF) << 16 | KEY >> 16) == 14        # words swapped
    assert plc.send(3, 1, 7) == 15
    assert manager.posts == []


def test_a_write_is_whole_or_nothing_and_each_site_has_its_answer(rig):
    manager, plc = rig(order(*(site(n) for n in range(1, 9))))
    manager.answers = {3: refused(409, "handler_event_stale"), 4: api.ManagerUnknown("lost")}
    blocks = [plc.block(1, 1, 7), plc.block(2, 0, 5, site_number=99), plc.block(3, 1, 7), plc.block(4, 2)]
    good = b"".join(blocks)
    for first, data in ((2000, good[:-2]), (2001, good), (1999, good), (1985, good), (2945, good),
                        (0, good), (1000, good), (10000, good)):
        reply = plc.pdu(struct.pack(">BHHB", 16, first, len(data) // 2, len(data)) + data)
        assert reply == b"\x90\x02", first
    assert manager.posts == []
    assert plc.write(1, *blocks) == struct.pack(">BHH", 16, 2000, 60)
    assert sorted(body["site_id"] for _, body in manager.posts) == [1, 3, 4]
    assert [plc.site(n)["code"] for n in range(1, 5)] == [1, 0, 10, 30]
    assert plc.write(57, *(plc.block(n, 1, 7) for n in range(57, 65)))[0] == 16
    assert plc.site(64)["code"] == 15


@pytest.mark.parametrize("pdu, error", [
    ("01 00 00 00 01", 1), ("04 03 e8 00 0f", 1), ("06 07 d0 00 01", 1), ("17 00 00", 1), ("03", 3), ("10 07", 3),
    ("03 00 00 00 00", 3), ("03 03 e8 00 7e", 3), ("03 00 00 00 01 00", 3), ("10 07 d0 00 00 00", 3),
    ("10 07 d0 00 0f 1e 00", 3), ("10 07 d0 00 01 04 00 00", 3), ("03 00 38 00 01", 2), ("03 00 37 00 02", 2),
    ("03 03 e7 00 01", 2), ("03 07 a7 00 02", 2), ("03 07 d0 00 0f", 2), ("03 ff ff 00 01", 2),
    ("03 0c b8 00 01", 2), ("03 45 10 00 01", 2), ("03 ff ff 00 7d", 2)])
def test_requests_that_the_map_does_not_have(rig, pdu, error):
    manager, plc = rig(order(site()))
    data = bytes.fromhex(pdu)
    assert plc.pdu(data) == bytes((data[0] | 0x80, error))
    assert manager.posts == [] and manager.reads == 0


def test_any_part_of_an_area_is_the_same_as_the_whole(rig):
    _, plc = rig(order(*(site(n, load_seq=n) for n in range(1, 9))))
    whole = plc.read(1000, 120)
    rng = random.Random(4)
    for _ in range(200):
        first = rng.randrange(120)
        count = rng.randint(1, 120 - first)
        assert plc.read(1000 + first, count) == whole[first:first + count]
    assert plc.read(1959, 1) == (0,) and plc.read(17679, 1) == (0,) and plc.read(3255, 1) == (0,)


# --------------------------------------------------------------- age and failures
def test_one_picture_serves_many_reads_but_never_an_old_one(rig, monkeypatch):
    manager, plc = rig(order(site(), site(2)))
    now = [100.0]
    monkeypatch.setattr(modbus.time, "monotonic", lambda: now[0])
    for _ in range(8):
        plc.site(1)
    assert manager.reads == 1
    now[0] += .09
    assert plc.read(5, 1) == (90,) and manager.reads == 1
    now[0] += .02
    assert plc.read(4, 2) == (2, 0) and manager.reads == 2
    manager.orders = [order(site(state="LOADED"), site(2, state="LOADED"))]
    plc.write(1, plc.block(1, 1, 7))
    now[0] += .001
    assert plc.site(2)["state"] == 1 and manager.reads == 2    # another Site: still at most 100 ms old
    assert plc.read(4, 1) == (2,) and manager.reads == 2       # the head shows no Site
    assert plc.site(1)["state"] == 2 and manager.reads == 3    # its own command: the old picture is gone
    assert plc.site(2)["state"] == 2 and manager.reads == 3
    for shows_site_1 in (lambda: plc.mask(28), lambda: plc.read(1000, 120), lambda: plc.read(10000, 8)):
        plc.write(1, plc.block(1, 1, 7))
        now[0] += .001
        reads = manager.reads
        shows_site_1()
        assert manager.reads == reads + 1
    plc.write(1, plc.block(1, 1, 7))
    now[0] += .11
    reads = manager.reads
    assert plc.site(2)["state"] == 2 and manager.reads == reads + 1    # 100 ms hold for every Site


@pytest.mark.parametrize("failure, link, code", [
    (api.FleetError("no answer"), 2, 31), (ValueError("not caught by the client"), 2, 31),
    (refused(409, "x"), 2, 31), (refused(401, "x"), 3, 17), (refused(403, "x"), 3, 17)])
def test_without_the_manager_nothing_is_shown(rig, monkeypatch, failure, link, code):
    manager, plc = rig(order(site(state="UNLOAD", result="PASS", unload_permitted=True)))
    now = [100.0]
    monkeypatch.setattr(modbus.time, "monotonic", lambda: now[0])
    assert plc.site(1)["flags"] & 2
    beat = plc.read(4, 1)
    now[0] += 1
    manager.down = failure
    for n in (1, 64):
        assert plc.site(n) == {"state": 255, "flags": 0, "seq": 0, "code": 0, "load_seq": 0,
                               "cycle_id": "0" * 32, "order_low": 0}
    assert plc.read(3, 3) == (link, *beat, 65535)
    assert all(plc.mask(offset) == set() for offset in range(16, 56, 4))
    assert plc.read(10000, 120) == (0,) * 120
    assert plc.send(1, 2) == code and manager.posts == []
    manager.down = None
    now[0] += 1
    assert plc.site(1)["flags"] & 2 and plc.site(1)["code"] == code


@pytest.mark.parametrize("bad", [
    {"cycle_id": "short"}, {"cycle_id": None}, {"load_seq": -1}, {"load_seq": "7"}, {"ppu_alias": None, "session": 1}])
def test_a_picture_that_cannot_be_read_is_no_picture(rig, bad):
    broken = {**site(2), **bad}
    if broken["ppu_alias"] is None:
        del broken["state"]
        broken["ppu_alias"] = "p1"
    _, plc = rig(order(site(1, state="UNLOAD", result="PASS", unload_permitted=True), broken))
    assert plc.site(1)["state"] == 255 and plc.read(3, 1) == (2,)


def test_two_orders_for_one_site_are_not_chosen_between(rig):
    _, plc = rig(order(site(1)), order(site(1), name="WO-2"))
    assert plc.site(1)["state"] == 255


def test_load_seq_above_32_bits_and_numbers_that_wrap(rig):
    manager, plc = rig(order(site(load_seq=2**40)))
    assert plc.site(1)["load_seq"] == 0xFFFFFFFF
    manager.adapter._heartbeat, manager.adapter._at = 65535, float("-inf")
    assert plc.read(4, 1) == (0,)


def test_the_time_of_one_write_is_limited(rig, monkeypatch):
    manager, plc = rig(order(*(site(n) for n in range(1, 9))))
    now = [100.0]
    monkeypatch.setattr(modbus.time, "monotonic", lambda: now[0])
    inner = manager.__call__

    def slow(url, method, *args, **kwargs):
        now[0] += .01 if method == "GET" else .6
        return inner(url, method, *args, **kwargs)

    monkeypatch.setattr(api, "manager_call", slow)
    manager.adapter._pool = ThreadPoolExecutor(1)      # as if other connections used the rest
    plc.write(1, *(plc.block(n, 1, 7) for n in range(1, 9)))
    assert manager.reads == 1
    codes = [plc.site(n)["code"] for n in range(1, 9)]
    assert codes == [1] * len(manager.posts) + [31] * (8 - len(manager.posts))
    assert len(manager.posts) == 4 and now[0] < 103


def test_the_sites_of_one_write_go_at_the_same_time_and_fail_alone(rig, monkeypatch):
    manager, plc = rig(order(*(site(n) for n in range(1, 9))))
    inner, together = manager.__call__, threading.Barrier(8)

    def call(url, method, route, body=None, *, timeout):
        if method == "POST":
            together.wait(5)                                # broken if they came one by one
            if body["site_id"] == 5:
                raise api.ManagerUnknown("lost")
            if body["site_id"] == 6:
                raise RuntimeError("anything")
        return inner(url, method, route, body, timeout=timeout)

    monkeypatch.setattr(api, "manager_call", call)
    blocks = [plc.block(n, 1, 7) for n in range(1, 9)]
    assert plc.write(1, *blocks)[0] == 16
    seen = [plc.site(n) for n in range(1, 9)]
    assert [s["code"] for s in seen] == [1, 1, 1, 1, 30, 30, 1, 1]
    assert [s["seq"] for s in seen] == list(range(1, 9))


def test_a_write_is_answered_after_its_last_command_and_a_site_keeps_its_order(rig, monkeypatch):
    manager, plc = rig(order(*(site(n) for n in range(1, 9))))
    inner, ended, pick = manager.__call__, [], random.Random(1)

    def call(url, method, route, body=None, *, timeout):
        if method == "POST":
            time.sleep(pick.random() / 100)
            ended.append((body["site_id"], body["load_seq"]))
        return inner(url, method, route, body, timeout=timeout)

    monkeypatch.setattr(api, "manager_call", call)
    for load in range(7, 27):
        plc.write(1, *(plc.block(n, 1, load) for n in range(1, 9)))
        assert len(ended) == (load - 6) * 8                 # none is still on its way
    assert all([load for n, load in ended if n == number] == list(range(7, 27)) for number in range(1, 9))


def test_never_more_than_eight_commands_on_their_way(rig, monkeypatch):
    aliases = [f"p{slot}" for slot in range(1, 5)]
    manager, plc = rig(order(*(site(n, alias) for alias in aliases for n in range(1, 9))), ppus=aliases)
    inner, lock, now, most = manager.__call__, threading.Lock(), [0], [0]

    def call(url, method, route, body=None, *, timeout):
        if method == "POST":
            with lock:
                now[0] += 1
                most[0] = max(most[0], now[0])
            time.sleep(.02)
            with lock:
                now[0] -= 1
        return inner(url, method, route, body, timeout=timeout)

    monkeypatch.setattr(api, "manager_call", call)
    blocks = {first: [plc.block(n, 1, 7) for n in range(first, first + 8)] for first in (1, 9, 17, 25)}
    before = threading.active_count()
    with ThreadPoolExecutor(4) as four:                     # as many as there are connections
        assert all(reply[0] == 16 for reply in four.map(lambda first: plc.write(first, *blocks[first]), blocks))
    assert most[0] == 8 and len(manager.posts) == 32 and threading.active_count() <= before + 8
    assert {plc.site(n)["code"] for n in range(1, 33)} == {1}


def test_the_time_of_the_last_command_never_goes_back(rig, monkeypatch):
    """One command is stopped between its look at the clock and the mark; the other must not pass it."""
    manager, plc = rig(order(site()))
    first, marks = threading.Event(), []

    class Marks(dict):
        def __setitem__(self, number, value):
            if not first.is_set():
                first.set()
                time.sleep(.1)
            marks.append(value)
            super().__setitem__(number, value)

    manager.adapter._changed = Marks()
    blocks = [plc.block(1, 1, 7), plc.block(1, 1, 7)]
    with ThreadPoolExecutor(2) as two:                      # the same Site over two connections
        list(two.map(lambda block: plc.write(1, block), blocks))
    assert len(marks) == 2 and marks == sorted(marks)


# --------------------------------------------------------------------- the network
class Line:
    """The adapter on a real socket."""

    def __init__(self, manager, clients=("127.0.0.1",)):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.thread = threading.Thread(target=modbus.run, args=(
            self.listener, set(clients), manager.adapter.answer), daemon=True)
        self.thread.start()

    def connect(self):
        peer = socket.create_connection(self.listener.getsockname(), timeout=5)
        peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return peer

    def ask(self, peer, pdu, transaction=1, unit=255):
        peer.sendall(struct.pack(">HHHB", transaction, 0, len(pdu) + 1, unit) + pdu)
        return self.reply(peer, transaction, unit)

    def reply(self, peer, transaction=1, unit=255):
        def exactly(size):
            data = b""
            while len(data) < size:
                part = peer.recv(size - len(data))
                assert part, "closed"
                data += part
            return data
        head = struct.unpack(">HHHB", exactly(7))
        assert (head[0], head[1], head[3]) == (transaction, 0, unit)
        return exactly(head[2] - 1)


READ = bytes.fromhex("03 03 e8 00 0f")


def gone(peer):
    try:
        return peer.recv(1) == b""
    except ConnectionError:
        return True


@pytest.fixture
def line(rig):
    manager, _ = rig(order(site()))
    line = Line(manager)
    line.manager = manager
    yield line
    line.listener.shutdown(socket.SHUT_RDWR)
    line.listener.close()
    line.thread.join(5)
    assert not line.thread.is_alive()


def test_split_and_joined_frames(line):
    peer = line.connect()
    assert line.ask(peer, READ, 0xABCD, 7)[:2] == b"\x03\x1e"
    frame = struct.pack(">HHHB", 5, 0, 6, 255) + READ
    for byte in frame:
        peer.sendall(bytes((byte,)))
        time.sleep(.002)
    assert line.reply(peer, 5)[0] == 3
    peer.sendall(frame + frame + frame[:4])
    assert line.reply(peer, 5) == line.reply(peer, 5)
    peer.sendall(frame[4:])
    assert line.reply(peer, 5)[0] == 3
    assert line.ask(peer, b"\x07") == b"\x87\x01" and line.ask(peer, READ)[0] == 3


@pytest.mark.parametrize("head", ["0001 0001 0006 ff", "0001 0000 0001 ff", "0001 0000 0000 ff",
                                  "0001 0000 00ff ff", "0001 0000 ffff ff", "4745 5420 2f20 48"])
def test_what_is_not_modbus_ends_the_connection(line, head):
    peer = line.connect()
    peer.sendall(bytes.fromhex(head))
    assert gone(peer)
    assert line.ask(line.connect(), READ)[0] == 3


def test_random_bytes_do_no_command_and_leave_it_alive(line):
    rng = random.Random(7)
    for _ in range(150):
        with line.connect() as peer:
            data = rng.randbytes(rng.randint(1, 40))
            if rng.random() < .7:       # a valid head, so that the rest is looked at
                data = struct.pack(">HHHB", 1, 0, len(data) + 1, 1) + rng.choice((b"\x03", b"\x10")) + data[1:]
            peer.sendall(data)
    deadline = time.monotonic() + 5
    while True:
        try:
            assert line.ask(line.connect(), READ)[0] == 3
            break
        except (AssertionError, OSError):
            assert time.monotonic() < deadline
            time.sleep(.05)
    assert line.manager.posts == []


def test_four_connections_and_the_fifth(line):
    peers = [line.connect() for _ in range(4)]
    assert all(line.ask(peer, READ)[0] == 3 for peer in peers)
    assert gone(line.connect())
    peers[0].close()
    deadline = time.monotonic() + 5
    while True:
        peer = line.connect()
        try:
            assert line.ask(peer, READ)[0] == 3
            break
        except (AssertionError, OSError):
            assert time.monotonic() < deadline
            time.sleep(.02)
    assert line.ask(peers[1], READ)[0] == 3


def test_a_device_that_is_not_listed(rig, capfd):
    manager, _ = rig(order(site()))
    line = Line(manager, clients=("10.1.2.3",))
    for _ in range(3):
        assert gone(line.connect())
    assert manager.reads == 0
    assert capfd.readouterr().err.count("127.0.0.1 refused") == 1
    line.listener.close()


def test_a_silent_connection_is_closed_and_a_slow_one_too(line, monkeypatch):
    monkeypatch.setattr(modbus, "IDLE_S", .3)
    silent, slow = line.connect(), line.connect()
    began = time.monotonic()
    with pytest.raises((AssertionError, OSError)):
        for byte in struct.pack(">HHHB", 1, 0, 6, 255) + READ:     # never .3 s without a byte
            slow.sendall(bytes((byte,)))
            time.sleep(.1)
        line.reply(slow)
    assert gone(silent) and time.monotonic() - began < 4
    assert line.manager.reads == 0                                  # silence asks nothing


def test_reads_go_on_while_a_command_waits(line, monkeypatch):
    held, inner = threading.Event(), line.manager.__call__

    def wait(url, method, *args, **kwargs):
        if method == "POST":
            held.wait(5)
        return inner(url, method, *args, **kwargs)

    monkeypatch.setattr(api, "manager_call", wait)
    writer, reader, plc = line.connect(), line.connect(), Plc(None)
    block = plc.block(1, 1, 7)
    pdu = struct.pack(">BHHB", 16, 2000, 15, 30) + block
    writer.sendall(struct.pack(">HHHB", 1, 0, len(pdu) + 1, 255) + pdu)
    assert line.ask(reader, READ)[0] == 3
    held.set()
    assert line.reply(writer)[0] == 16


# ------------------------------------------------------------------- start options
@pytest.fixture
def token(tmp_path):
    path = tmp_path / "cell-1.token"
    path.write_text(TOKEN + "\n")
    path.chmod(0o600)
    yield path
    api.use_credential(None)


def start(token, *more, listen="127.0.0.1:1502", client="127.0.0.1", ppu="p1", url="http://127.0.0.1:1"):
    return main(["modbus", "serve", "--manager-url", url, "--listen", listen, "--client", client,
                 "--ppu", ppu, *(["--credential-file", str(token)] if token else []), *more])


@pytest.mark.parametrize("wrong", [
    {"listen": value} for value in ("0.0.0.0:502", ":502", "502", "8.8.8.8:502", "[::]:502", "::1:502",
                                    "localhost:502", "plc.example.com:502", "100.64.0.1:502",
                                    "255.255.255.255:502", "127.0.0.1:0", "127.0.0.1:65536", "127.0.0.1:x",
                                    "127.0.0.1", "127.0.0.1:-5")
] + [{"client": value} for value in ("8.8.8.8", "0.0.0.0", "192.168.1.0/24", "plc", "")]
  + [{"ppu": ""}, {"url": "ftp://x"}, {"url": "http://u:p@127.0.0.1"}])
def test_it_does_not_start(token, monkeypatch, wrong, capsys):
    monkeypatch.setattr(modbus.socket, "create_server", lambda *_: pytest.fail("a port was opened"))
    assert start(token, **wrong) == 2
    assert TOKEN not in capsys.readouterr().err


def test_it_does_not_start_without_a_credential_or_with_wrong_ppus(token, monkeypatch, capsys):
    monkeypatch.setattr(modbus.socket, "create_server", lambda *_: pytest.fail("a port was opened"))
    with pytest.raises(SystemExit):
        start(None)
    token.chmod(0o644)
    assert start(token) == 2
    token.chmod(0o600)
    token.write_text("")
    assert start(token) == 2
    api.use_credential(None)
    with pytest.raises(api.FleetError):         # never the Owner, whoever calls it
        modbus.serve("http://127.0.0.1:1", "127.0.0.1:1502", ["127.0.0.1"], ["p1"])
    token.write_text(TOKEN)
    assert start(token, "--ppu", "p1") == 2
    assert start(token, *(x for i in range(8) for x in ("--ppu", f"q{i}"))) == 2


def test_a_port_in_use(token, capsys):
    with socket.create_server(("127.0.0.1", 0)) as taken:
        assert start(token, listen=f"127.0.0.1:{taken.getsockname()[1]}") == 2
    assert "cannot listen" in capsys.readouterr().err


def test_every_request_carries_the_credential(token, monkeypatch):
    """The whole command against an HTTP Manager: one request without it would be the Owner's."""
    seen, listeners = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.command, self.path, self.headers.get_all("Authorization")))
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            body = json.dumps({"ok": True, "duplicate": False, "work_orders": [order(site())]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET

        def log_message(self, *_):
            pass

    create = socket.create_server
    monkeypatch.setattr(modbus.socket, "create_server",
                        lambda _address: listeners.append(create(("127.0.0.1", 0))) or listeners[0])
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=start, args=(token,), daemon=True,
                     kwargs={"url": f"http://127.0.0.1:{server.server_address[1]}"}).start()
    deadline = time.monotonic() + 5
    while not listeners and time.monotonic() < deadline:
        time.sleep(.01)
    line, plc = Line.__new__(Line), None
    line.listener = listeners[0]
    peer = line.connect()
    plc = Plc(lambda pdu: line.ask(peer, pdu))
    assert plc.site(1)["state"] == 1 and plc.send(1, 1, 7) == 1 and plc.send(1, 2) == 1
    assert {(m, p) for m, p, _ in seen} == {("GET", ORDERS), ("POST", f"{ORDERS}/WO-1/handler-events")}
    assert len(seen) >= 4 and all(sent == ["Bearer " + TOKEN] for *_, sent in seen)
    server.shutdown()
    listeners[0].shutdown(socket.SHUT_RDWR)
    listeners[0].close()


# ----------------------------------------------------------------- the Linux unit
ROOT = Path(__file__).resolve().parents[3]
UNIT = ROOT / "utilities/plasmactl/systemd/plasma-modbus@.service"


def test_the_unit_and_the_example_of_the_guide_start_the_adapter(monkeypatch):
    guide = (ROOT / "docs/deployment/modbus-adapter.md").read_text()
    line = re.search(r"^ExecStart=/opt/plasma-modbus/bin/plasmactl (.+)$", UNIT.read_text(), re.M)[1]
    argv = line.replace("$ARGS", re.search(r"^ARGS=(.+)$", guide, re.M)[1]).split()
    started = []
    monkeypatch.setattr(modbus, "serve", lambda *args: started.append(args))
    monkeypatch.setattr("plasma_cli.main.use_credential", started.append)
    assert main(argv) == 0
    assert started == [Path("/etc/plasma-modbus/%i.token"), (
        "http://127.0.0.1:18180", "192.168.50.1:502", ["192.168.50.10"], ["ppu-01", "ppu-02"])]


def test_the_unit_reaches_nobody_and_no_installer_knows_it():
    unit = UNIT.read_text().splitlines()
    assert {"IPAddressDeny=any", "IPAddressAllow=localhost", "User=plasma-modbus",
            "CapabilityBoundingSet=CAP_NET_BIND_SERVICE"} <= set(unit)
    for path in [*ROOT.glob("utilities/plasmactl/backends/*"), *ROOT.glob("controller/packaging/**/*")]:
        if path.is_file():
            assert b"plasma-modbus" not in path.read_bytes(), path
