"""Host-only: a PLC and a REST machine work through the same orders (AF-04).

Real Manager entry, workflow, coordinator and production log, and the real
``plasmactl modbus`` adapter over HTTP; only the PPUs and the machine are fakes, so
nothing here is a device result. One ``Machine`` uses both transports.
"""
from __future__ import annotations

import random
import struct
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn

from plasma_manager import asgi
from plasma_manager.bootstrap_server import BootstrapManagerRequest
from plasma_manager.machine_auth import MachineCredentials

from .test_handler_handshake import READY, UNLOADED, Shop, intents, jobs, refusal
from .test_programming_batch_targets import one
from .test_work_orders import CLOSE

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "utilities/plasmactl/src"))
from plasma_cli import api, modbus  # noqa: E402

STATES = {0: None, 1: "EMPTY", 2: "LOADED", 3: "GRANTED", 4: "RUNNING", 5: "TERMINAL", 6: "UNLOAD", 7: "HELD"}
CODES = {1: "ACCEPTED", 2: "DUPLICATE", 10: "handler_event_stale", 11: "handler_load_seq_not_rising",
         12: "handler_session_not_open", 13: "handler_unload_not_permitted"}


class Rest:
    def __init__(self, floor):
        self.floor = floor

    def read(self):
        orders = api.manager_call(self.floor.url, "GET", modbus.ORDERS)["work_orders"]
        return {(s["ppu_alias"], s["site_id"]): {
            "state": s["state"], "open": s["session"] is not None, "permitted": s["unload_permitted"],
            "result": s.get("result"), "cycle_id": s["cycle_id"], "load_seq": s["load_seq"]}
            for order in orders for s in order["sites"]}

    def send(self, event, key, cycle_id, load_seq):
        body = {"event": event, "ppu_alias": key[0], "site_id": key[1], "cycle_id": cycle_id,
                **({"load_seq": load_seq} if event == READY else {})}
        try:
            answer = api.manager_call(self.floor.url, "POST", f"{modbus.ORDERS}/WO-1/handler-events", body)
        except api.ManagerRefused as exc:
            return exc.code
        return "DUPLICATE" if answer["duplicate"] else "ACCEPTED"


class Plc:
    """The same through the registers, written from the register map."""

    def __init__(self, floor):
        self.floor, self.seq = floor, 0
        self.answer = modbus.Adapter(floor.url, list(floor.names)).answer

    def registers(self, first, count):
        reply = self.answer(struct.pack(">BHH", 3, first, count))
        assert reply[0] == 3
        return struct.unpack(f">{count}H", reply[2:])

    def site(self, n):
        r = self.registers(1000 + (n - 1) * 15, 15)
        assert r[0] in STATES, r
        return r

    def read(self):
        seen = {}
        for slot, alias in enumerate(self.floor.names):
            for number in self.floor.sites:
                r = self.site(slot * 8 + number)
                if r[0]:
                    seen[alias, number] = {
                        "state": STATES[r[0]], "open": bool(r[1] & 1), "permitted": bool(r[1] & 2),
                        "result": next((name for bit, name in ((8, "PASS"), (9, "FAIL"), (10, "OUTCOME_UNKNOWN"),
                                                               (11, "NOT_PROCESSED")) if r[1] >> bit & 1), None),
                        "cycle_id": struct.pack(">8H", *r[6:14]).hex(), "load_seq": r[4] << 16 | r[5]}
        return seen

    def send(self, event, key, cycle_id, load_seq):
        n = self.floor.names.index(key[0]) * 8 + key[1]
        self.seq += 1
        block = struct.pack(">HHII16sH", 1 if event == READY else 2, self.seq, 0x8FF40110,
                            load_seq if event == READY else 0, bytes.fromhex(cycle_id), n)
        assert self.answer(struct.pack(">BHHB", 16, 2000 + (n - 1) * 15, 15, 30) + block)[0] == 16
        r = self.site(n)
        assert r[2] == self.seq
        return CODES.get(r[3], r[3])


class Machine:
    """Loads, unloads and keeps its own account. It never learns which transport it has."""

    def __init__(self, transport, noise=None):
        self.transport, self.noise = transport, noise
        self.sockets, self.bins, self.sent, self.answers = {}, [], [], []

    def send(self, event, key, site):
        message = (event, key, site["cycle_id"], site["load_seq"] + 1)
        answer = self.transport.send(*message)
        self.sent.append((message, answer))
        if self.noise is not None and self.noise.random() < .5:     # again, late, out of order
            old, first = self.noise.choice(self.sent)
            self.answers.append((first, self.transport.send(*old)))
        return answer

    def turn(self):
        for key, site in self.transport.read().items():
            if site["state"] == "EMPTY" and site["open"]:
                assert key not in self.sockets
                if self.send(READY, key, site) == "ACCEPTED":
                    self.sockets[key] = site["cycle_id"]
            elif site["state"] == "UNLOAD" and site["permitted"]:
                assert self.sockets.pop(key) == site["cycle_id"]
                self.bins.append((site["result"], site["cycle_id"]))
                assert self.send(UNLOADED, key, site) == "ACCEPTED"

    def bin(self, result):
        return sum(r == result for r, _ in self.bins)


@pytest.fixture
def floor(tmp_path):
    """The Manager on a loopback port with one Handler credential."""
    servers = []

    def build(names=("z2",), sites=(1, 2)):
        shop = Shop(tmp_path / str(len(servers)), aliases=names, sites=sites)
        shop.names = names
        store = MachineCredentials(tmp_path / f"registry-{len(servers)}.json")
        token = tmp_path / f"{len(servers)}.token"
        store.issue("handler", 1, token, {"sites": {a: list(range(1, 9)) for a in names},
                                          "actions": ["observe", "submit"],
                                          "operations": ["erase", "program", "verify"]})
        shop.store = store

        class Request(BootstrapManagerRequest):
            machine_credentials = store

            def _batches(self):
                return shop.batches

            def _programming(self):
                return shop.workflow

            def _poller(self):
                return SimpleNamespace(snapshot=lambda: {"ok": True, "ppus": []})

        server = uvicorn.Server(uvicorn.Config(asgi.create_app(Request), host="127.0.0.1", port=0,
                                               lifespan="off", log_level="error"))
        threading.Thread(target=server.run, daemon=True).start()
        while not server.started:
            time.sleep(.005)
        servers.append(server)
        shop.url = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
        api.use_credential(token)
        return shop

    yield build
    api.use_credential(None)
    for server in servers:
        server.should_exit = True


@pytest.fixture(params=[Rest, Plc])
def transport(request):
    return request.param


@pytest.mark.parametrize("names, sites, target", [
    (("z2",), (1, 2), 5), (("z2",), tuple(range(1, 9)), 12)])
def test_a_machine_makes_exactly_its_order(floor, transport, names, sites, target):
    shop = floor(names, sites)
    shop.order(target)
    line = Machine(transport(shop))
    shop.turn = line.turn
    shop.session()
    view = shop.view()
    assert (view["state"], view["counts"]["pass"], len(jobs(shop))) == ("COMPLETED", target, target)
    assert line.bin("PASS") == target and not line.sockets
    assert len({cycle for _, cycle in line.bins}) == len(line.bins)


@pytest.mark.parametrize("seed", range(3))
def test_repeated_late_and_disordered_messages(floor, transport, seed):
    shop = floor()
    shop.order(6)
    line = Machine(transport(shop), random.Random(seed))
    shop.turn = line.turn
    shop.session()
    assert (shop.view()["state"], len(jobs(shop)), line.bin("PASS")) == ("COMPLETED", 6, 6)
    # The session may close after the machine looked and before it reports: this
    # message was never taken, so the same one again is refused in the same way.
    assert line.answers and set(line.answers) <= {
        ("ACCEPTED", "DUPLICATE"), ("ACCEPTED", "handler_event_stale"),
        ("handler_session_not_open", "handler_session_not_open")}


def test_a_load_reported_after_the_session_closed_is_refused_each_time(floor, transport):
    """The machine looked while the session was open and reports after it closed (#2086)."""
    shop = floor()
    shop.order(2)
    link, answers = transport(shop), []

    def turn():
        if answers:
            return
        seen = link.read()
        assert all((site["state"], site["open"]) == ("EMPTY", True) for site in seen.values())
        shop.stop()
        for key, site in seen.items():
            answers.extend(link.send(READY, key, site["cycle_id"], 1) for _ in range(3))
        assert {key: (site["state"], site["cycle_id"], site["load_seq"]) for key, site in link.read().items()} == {
            key: ("EMPTY", site["cycle_id"], 0) for key, site in seen.items()}

    shop.turn = turn
    shop.session()
    assert answers == ["handler_session_not_open"] * 6 and not jobs(shop)


def test_a_fail_and_an_unknown(floor, transport):
    shop = floor(sites=(1,))
    shop.order(4, max_makeup=2)
    shop.gateways["z2"].script = {1: ["failed", "success", "lost"]}
    line, key = Machine(transport(shop)), ("z2", 1)
    shop.turn = line.turn
    shop.session()
    time.sleep(.11)                                 # the adapter's picture is older than that now
    held = line.transport.read()[key]
    assert (held["state"], held["result"], held["permitted"]) == ("HELD", "OUTCOME_UNKNOWN", False)
    assert [result for result, _ in line.bins] == ["FAIL", "PASS"]
    assert line.sockets == {key: held["cycle_id"]}
    # Nothing that this machine can send takes the Site out of HELD.
    assert line.transport.send(UNLOADED, key, held["cycle_id"], 0) == "handler_unload_not_permitted"
    assert line.transport.send(READY, key, held["cycle_id"], 99) == "handler_event_stale"
    assert line.transport.read()[key]["state"] == "HELD" and shop.site()["alarm"]


def test_the_ics_of_a_refused_session_come_out_with_a_new_one(floor, transport):
    """The rule of handler-integration.md for the MES, also when the target is reached."""
    shop = floor(("a", "b"))
    shop.order(4)
    line = Machine(transport(shop))

    def refused():                                  # by the PPU, at the moment its Sites are loaded
        shop.batches._reservation_blocks[shop.site(alias="b")["session"]]["b"] = (
            "TARGET_NOT_READY", "RESOURCE_RESERVATION_REFUSED")
        shop.turn = line.turn
        line.turn()

    shop.turn = refused
    shop.session("b")
    shop.session("a")
    view = shop.view()
    assert (view["counts"]["pass"], view["missing"], view["state"]) == (4, 0, "OPEN")
    assert set(line.sockets) == {("b", 1), ("b", 2)}
    time.sleep(.11)
    seen = line.transport.read()
    assert all((seen[key]["state"], seen[key]["permitted"], seen[key]["result"])
               == ("TERMINAL", False, "NOT_PROCESSED") for key in line.sockets)
    assert refusal(shop.batches.close_work_order, "WO-1", CLOSE) == (409, "work_order_in_use")
    shop.gateways["b"].resource_reservation = None  # it is ready again
    shop.session("b")
    view = shop.view()
    assert (view["state"], view["counts"]["pass"], len(jobs(shop))) == ("COMPLETED", 4, 4)
    assert not line.sockets and line.bin("NOT_PROCESSED") == 2


def test_a_restart_of_the_manager_after_the_target(floor, transport):
    """Finished ICs are still inside: they keep their result and get no second Job."""
    shop = floor()
    shop.order(2)
    line = Machine(transport(shop))
    read = line.transport.read
    # It stands still before any unload, also when both Jobs end during one turn (#2056).
    line.transport.read = lambda: {key: site for key, site in read().items() if site["state"] != "UNLOAD"}

    def stuck():                                    # the machine stands still after the last Job
        if shop.view()["counts"]["pass"] < 2:
            line.turn()
            return
        for blocks in shop.batches._reservation_blocks.values():
            blocks["z2"] = ("TARGET_NOT_READY", "RESOURCE_RESERVATION_LOST")
        shop.turn = lambda: None

    shop.turn = stuck
    shop.session()
    inside = dict(line.sockets)
    assert len(inside) == 2 and shop.view()["counts"]["pass"] == 2 and len(jobs(shop)) == 2
    line.transport.read = read
    shop.restart()
    time.sleep(.11)
    seen = line.transport.read()
    assert all((seen[key]["state"], seen[key]["permitted"]) == ("TERMINAL", False) for key in inside)
    made = len(jobs(shop))
    shop.turn = line.turn
    shop.session()
    assert shop.view()["state"] == "COMPLETED" and len(jobs(shop)) == made
    assert not line.sockets and line.bin("PASS") == 2


def test_the_same_refusals(floor, transport):
    shop = floor()
    shop.order(2)
    link = transport(shop)
    site = link.read()["z2", 1]
    assert (site["state"], site["open"]) == ("EMPTY", False)
    assert link.send(READY, ("z2", 1), site["cycle_id"], 1) == "handler_session_not_open"
    assert link.send(READY, ("z2", 1), "0" * 32, 1) == "handler_event_stale"
    assert link.send(READY, ("z2", 1), site["cycle_id"], 0) == "handler_load_seq_not_rising"
    assert link.send(UNLOADED, ("z2", 1), site["cycle_id"], 0) == "handler_unload_not_permitted"
    assert jobs(shop) == []


def test_a_message_from_before_a_session_starts_no_job_in_it(floor, transport):
    """Refused, never seen until now, or of a session that ended: in the next session it is void."""
    shop = floor(sites=(1,))
    shop.order(2)
    link, key, sent, answers = transport(shop), ("z2", 1), [], []
    sent.append(link.read()[key]["cycle_id"])
    assert {link.send(READY, key, sent[0], 1) for _ in range(20)} == {"handler_session_not_open"}

    def ended():                                    # a second number, whose message is still on its way
        if len(sent) == 1:
            time.sleep(.11)
            sent.append(link.read()[key]["cycle_id"])
            shop.stop()

    shop.turn = ended
    shop.session()
    time.sleep(.11)
    seen = link.read()[key]                         # the IC may leave now: this number is dead
    assert (seen["state"], seen["open"], seen["cycle_id"]) == ("EMPTY", False, sent[1])
    line = Machine(link)

    def turn():
        answers.extend(link.send(READY, key, old, number) for old in sent for number in (1, 99))
        line.turn()

    shop.turn = turn
    shop.session()
    assert len(set(sent)) == 2 and set(answers) == {"handler_event_stale"}
    assert (shop.view()["state"], len(jobs(shop)), line.bin("PASS")) == ("COMPLETED", 2, 2)
    assert not set(sent) & {r["unit"] for r in intents(shop)}


def test_two_orders_and_the_wrong_set_up(floor):
    shop = floor(("a", "b"), (1,))
    shop.order(2, targets=[one("a", 1)])
    shop.order(2, targets=[one("b", 1)], work_order_id="WO-2")
    plc = Plc(shop)
    seen = plc.read()
    assert set(seen) == {("a", 1), ("b", 1)}
    assert plc.send(READY, ("b", 1), seen["b", 1]["cycle_id"], 1) == 14      # the machine is set up for WO-1
    assert plc.registers(10000 + 8 * 120, 5)[4] == 1                         # a Mock


def test_a_revoked_credential_shows_and_does_nothing(floor):
    shop = floor()
    shop.order(2)
    plc = Plc(shop)
    cycle = plc.read()["z2", 1]["cycle_id"]
    shop.store.revoke("handler")
    time.sleep(.11)
    assert plc.registers(1000, 2) == (255, 0) and plc.registers(3, 1) == (3,)
    block = struct.pack(">HHII16sH", 2, 9, 0x8FF40110, 0, bytes.fromhex(cycle), 1)
    plc.answer(struct.pack(">BHHB", 16, 2000, 15, 30) + block)
    assert plc.registers(1002, 2) == (9, 17)
    assert jobs(shop) == []


def test_the_manager_goes_away(floor):
    shop = floor()
    shop.order(2)
    plc = Plc(shop)
    assert plc.read()
    adapter = plc.answer.__self__
    adapter.url = "http://127.0.0.1:1"
    time.sleep(.11)
    assert plc.registers(1000, 2) == (255, 0) and plc.registers(3, 1) == (2,)
    adapter.url = shop.url
    time.sleep(.11)
    assert plc.read()["z2", 1]["state"] == "EMPTY"
