"""Host-only: the Virtual Factory against the real Manager entry and coordinator (AF-05).

The PPUs are fakes, so nothing here is a device result. ``jobs(shop)`` is what
those PPUs were really sent; the simulator does not see it.
"""
from __future__ import annotations

import ast
import copy
import http.client
import json
import os
import random
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "utilities/plasmactl/src"), str(ROOT / "tools/engineering/virtual-factory")]
from plasma_cli import api  # noqa: E402
from virtual_factory import __main__ as command  # noqa: E402
from plasma_cli import modbus as adapter  # noqa: E402
from virtual_factory import checks, engine, equipment, modbus, rest, scenario, ui  # noqa: E402
from virtual_factory.handler import READY, Handler, Journal, RuleBroken, Site, read_lines  # noqa: E402

from .test_bundle_programming_workflow import ICPN, image  # noqa: E402
from .test_handler_handshake import jobs  # noqa: E402
from .test_modbus_handler import floor  # noqa: E402,F401
from .test_programming_batch_targets import FULL, one  # noqa: E402

PLAN = {"schema": scenario.SCHEMA, "name": "t", "seed": 7, "orders": [{"target": 5}]}


@pytest.fixture
def serve():
    """A Modbus server on a loopback port; ``answer`` as in the adapter."""
    listeners = []

    def start(answer):
        listeners.append(socket.create_server(("127.0.0.1", 0)))
        threading.Thread(target=adapter.run, args=(listeners[-1], {"127.0.0.1"}, answer), daemon=True).start()
        return f"modbus://127.0.0.1:{listeners[-1].getsockname()[1]}"

    yield start
    for listener in listeners:
        listener.close()


@pytest.fixture(params=["rest", "modbus"])
def way(request, monkeypatch, serve):
    """The same test over both transports, over Modbus with the real adapter."""
    address = (lambda shop: "rest") if request.param == "rest" else (
        lambda shop: serve(adapter.Adapter(shop.url, list(shop.names)).answer))
    monkeypatch.setattr(Factory, "address", staticmethod(address))
    return address


class Factory:
    """One order of the simulator on the fake shop; the machine moves whenever a lane waits."""

    address = staticmethod(lambda shop: "rest")
    hands = None

    def __init__(self, shop, folder, target, make_up=0):
        self.shop, self.folder, self.now = shop, folder, 0.0
        folder.mkdir(exist_ok=True)
        self.events = Journal(folder / "events.jsonl")
        self.mes = rest.Mes(shop.url, "WO-1", {"ic": ICPN, "operations": FULL, "target": target, "make_up": make_up},
                            [one(alias, *shop.sites) for alias in shop.names], image(), self.events, self.clock)
        self.at = self.address(shop)
        self.machine()
        shop.turn = lambda: self.hands.step()

    def clock(self):
        self.now += 6                       # longer than settle_s: nobody waits in a test
        return self.now

    def machine(self):
        if self.hands is not None:
            self.hands.transport.close()
        self.book = Journal(self.folder / "ics.jsonl")
        transport = rest.RestTransport(self.shop.url, "WO-1") if self.at == "rest" else (
            modbus.ModbusTransport(self.at, "WO-1", list(self.shop.names)))
        self.hands = Handler(transport, self.book, self.events, clock=self.clock)

    def run(self, ticks=30):
        self.mes.submit()
        for _ in range(ticks):
            if not self.mes.tick():
                break
            self.hands.step()
        self.hands.step()
        end = time.monotonic() + 5          # as the engine: until the sockets of an ended order are empty
        while self.mes.view["state"] != "OPEN" and self.hands.sockets and time.monotonic() < end:
            self.hands.step()
        return self.mes.view

    def judge(self, ended=True):
        batches = {e["batch"] for e in read_lines(self.folder / "events.jsonl") if e.get("batch")}
        record = [r for batch in batches for r in checks.cycles(self.shop.url, batch)]
        told = Counter((r["ppu_alias"], r["site_id"], a.get("job_id") or f"?{r['cycle_id']}")
                       for r in record for a in r["attempts"])
        assert sum(told.values()) == len(jobs(self.shop))
        order = api.manager_call(self.shop.url, "GET", f"{rest.ORDERS}/WO-1")["work_order"]
        return (order, read_lines(self.folder / "ics.jsonl"), record, told, ended)


def bins(factory):
    return Counter(line["to"] for line in factory.judge()[1] if line["to"] != "SOCKET")


def refuse_after_loading(shop, step):
    """PPU ``b`` refuses its first session at the moment the machine loads its Sites."""
    def turn():
        sites = [s for s in shop.view().get("sites", ()) if s["ppu_alias"] == "b"]
        if sites and all(s["session"] and s["state"] == "EMPTY" for s in sites):
            shop.batches._reservation_blocks[sites[0]["session"]]["b"] = (
                "TARGET_NOT_READY", "RESOURCE_RESERVATION_REFUSED")
            shop.turn = step
        step()

    shop.turn = turn


@pytest.mark.parametrize("names, sites, target", [(("z2",), (1,), 3), (("a", "b"), (1, 2), 7)])
def test_an_order_ends_exactly_at_its_target(way, floor, tmp_path, names, sites, target):  # noqa: F811
    factory = Factory(floor(names, sites), tmp_path / "run", target)
    view = factory.run()
    rules, facts = checks.judge(*factory.judge())
    assert view["state"] == "COMPLETED" and all(rules.values()), (rules, facts)
    assert facts["bins"]["PASS"] == target == len(jobs(factory.shop))


def test_the_ics_of_a_refused_session_come_back_after_the_target(way, floor, tmp_path):  # noqa: F811
    """R2: without a new session after the target this order would never end."""
    shop = floor(("b", "a"), (1, 2))
    factory = Factory(shop, tmp_path / "run", 4)
    refuse_after_loading(shop, factory.hands.step)
    seen, tick = [], factory.mes.tick

    def watched():
        more = tick()
        view = shop.view()
        if view["counts"]["pass"] == 4 and view["state"] == "OPEN":
            seen.append({key[0] for key in factory.hands.sockets})
        return more

    factory.mes.tick = watched
    view = factory.run()
    assert any("b" in inside for inside in seen) and view["state"] == "COMPLETED"
    assert all(checks.judge(*factory.judge())[0].values()) and bins(factory)["NOT_PROCESSED"] >= 2


@pytest.mark.parametrize("after", range(1, 10))
def test_a_killed_machine_goes_on_from_its_book(way, floor, tmp_path, after):  # noqa: F811
    """Killed after a movement and before its message, at every point of a short order."""
    shop = floor()
    factory = Factory(shop, tmp_path / "run", 3)
    write, killed = factory.book.write, []

    def dying(**line):
        done = write(**line)
        if factory.hands.moves + 1 == after:
            killed.append(line["to"])
            raise SystemExit
        return done

    factory.book.write = dying

    def turn():
        try:
            factory.hands.step()
        except SystemExit:
            factory.machine()

    shop.turn = turn
    view = factory.run()
    assert killed or after > 6
    assert view["state"] == "COMPLETED" and all(checks.judge(*factory.judge())[0].values())


def test_an_ic_that_plasma_never_took_leaves_after_the_wait(way, floor, tmp_path):  # noqa: F811
    factory = Factory(floor(sites=(1,)), tmp_path / "run", 2)
    factory.mes.submit()
    key, picture = ("z2", 1), factory.hands.transport.read()
    factory.book.write(ic=1, ppu="z2", site=1, to="SOCKET", cycle_id=picture[key].cycle_id, permitted=False)
    factory.machine()
    factory.hands.settle_s = 20
    for left in (1, 1, 1, 1, 0):            # 6 s each: out only after 20 s
        factory.hands.step()
        assert len(factory.hands.sockets) == left
    assert bins(factory) == {"RETURNED": 1} and not jobs(factory.shop)


def test_an_ic_from_before_a_session_comes_out_and_the_order_ends(way, floor, tmp_path):  # noqa: F811
    factory = Factory(floor(sites=(1,)), tmp_path / "run", 2)
    factory.mes.submit()
    picture = factory.hands.transport.read()
    factory.book.write(ic=1, ppu="z2", site=1, to="SOCKET", cycle_id=picture["z2", 1].cycle_id, permitted=False)
    factory.machine()
    factory.hands.settle_s = 1000
    factory.hands.step()                    # it waits inside; then a session opens
    assert factory.run()["state"] == "COMPLETED" and bins(factory)["PASS"] == 2
    assert [line["to"] for line in factory.judge()[1] if line["ic"] == 1] == ["SOCKET", "RETURNED"]
    assert all(checks.judge(*factory.judge())[0].values()) and len(jobs(factory.shop)) == 2


@pytest.mark.parametrize("make_up, state, fails", [(0, "CLOSED", 1), (3, "COMPLETED", 2)])
def test_fails_and_the_allowance(way, floor, tmp_path, make_up, state, fails):  # noqa: F811
    shop = floor(sites=(1,))
    shop.gateways["z2"].script = {1: ["success", "failed", "failed", "success"]}
    factory = Factory(shop, tmp_path / "run", 2, make_up)
    assert factory.run()["state"] == state
    rules, facts = checks.judge(*factory.judge())
    assert facts["bins"]["FAIL"] == fails
    assert [name for name, ok in rules.items() if not ok] == (
        [] if state == "COMPLETED" else ["K7 the order ended and no IC is left inside"])


def test_an_unknown_waits_for_a_person(way, floor, tmp_path):  # noqa: F811
    shop = floor(sites=(1, 2))
    shop.gateways["z2"].script = {1: ["lost"], 2: ["success"]}
    factory = Factory(shop, tmp_path / "run", 3)
    view = factory.run(ticks=8)
    held = [s["site_id"] for s in view["sites"] if s["state"] == "HELD"]
    assert held and view["state"] == "OPEN"
    assert {key[1] for key in factory.hands.sockets} == set(held)
    rules, _ = checks.judge(*factory.judge(ended=False))
    assert [name for name, ok in rules.items() if not ok] == ["K7 the order ended and no IC is left inside"]


def test_a_lost_answer_of_a_session_is_never_sent_again(floor, tmp_path, monkeypatch):  # noqa: F811
    factory = Factory(floor(), tmp_path / "run", 3)
    real, posts = api.manager_call, []

    def lossy(url, method, route, *args, **kwargs):
        answer = real(url, method, route, *args, **kwargs)
        if (method, route) == ("POST", rest.BATCHES):
            posts.append(args[0]["start_id"])
            raise api.ManagerUnknown("lost")
        return answer

    monkeypatch.setattr(api, "manager_call", lossy)
    assert factory.run()["state"] == "COMPLETED"
    assert len(posts) == len(set(posts)) and all(checks.judge(*factory.judge())[0].values())


def test_a_whole_run_and_its_report(way, floor, tmp_path, monkeypatch, capsys):  # noqa: F811
    """The command itself, two orders, and the same folder judged again and gone on with."""
    shop = floor()
    ppu = {"alias": "z2", "ppu_class": "mock", "execution_ready": True, "sites": [{"site_id": 1}, {"site_id": 2}]}
    monkeypatch.setattr(api, "manager_fleet", lambda url: {"contract_version": "1", "ppus": [ppu]})
    monkeypatch.setattr(scenario, "image", lambda plan: image())
    order = {"ppus": 1, "sites": 2, "ic": ICPN, "operations": FULL}
    (tmp_path / "s.json").write_text(json.dumps({
        **PLAN, "controller": shop.url, "transport": way(shop), "orders": [{**order, "target": 3}, {**order, "target": 2}],
        "handler": {"load_s": 0, "unload_s": 0, "poll_s": .05, "settle_s": 0}, "limits": {"max_minutes": 1}}))
    token = str(tmp_path / "0.token")
    run = ["run", str(tmp_path / "s.json"), "--credential-file", token, "--out", str(tmp_path / "out")]
    assert command.main(run) == 3                           # no log of the PPUs: at best NOT VERIFIED
    result = json.loads((tmp_path / "out/report.json").read_text())
    assert result["verdict"] == "NOT VERIFIED" and not result["broken"]
    assert [(o["state"], o["counts"]["pass"]) for o in result["orders"]] == [("COMPLETED", 3), ("COMPLETED", 2)]
    made = len(jobs(shop))
    messages = [e for e in read_lines(tmp_path / "out/events.jsonl") if e["kind"] == "message"]
    assert len(messages) >= 10 and result["run"]["transport"] == json.loads((tmp_path / "s.json").read_text())["transport"]
    assert command.main(run) == 3 and command.main(["report", str(tmp_path / "out"), "--credential-file", token]) == 3
    assert len(jobs(shop)) == made == 5
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "server.log").write_text("a PPU that knows nothing of these Jobs\n")
    assert command.main(["report", str(tmp_path / "out"), "--credential-file", token, "--ppu-logs", str(logs)]) == 1
    assert "K3 the PPUs did these Jobs" in capsys.readouterr().out


# ------------------------------------------------------------------ messages and wire
class Noisy:
    """Half of the messages come again, with an older one after them, late and out of order."""

    def __init__(self, transport, seed):
        self.transport, self.random = transport, random.Random(seed)
        self.read, self.close, self.sent, self.answers = transport.read, transport.close, [], []

    def send(self, *message):
        answer = self.transport.send(*message)
        self.sent.append(message)
        if self.random.random() < .5:
            self.answers += [self.transport.send(*old) for old in (message, self.random.choice(self.sent))]
        return answer


@pytest.mark.parametrize("seed", [0, 8, 57])
def test_repeated_late_and_disordered_commands(way, floor, tmp_path, seed):  # noqa: F811
    factory = Factory(floor(), tmp_path / "run", 6)
    noisy = factory.hands.transport = Noisy(factory.hands.transport, seed)
    assert factory.run()["state"] == "COMPLETED" and len(jobs(factory.shop)) == 6
    rules, facts = checks.judge(*factory.judge())
    assert all(rules.values()), (rules, facts)
    assert "DUPLICATE" in noisy.answers and set(noisy.answers) <= {
        "DUPLICATE", "handler_event_stale"} | checks.EXPECTED


@pytest.mark.parametrize("seed", range(3))
def test_a_connection_that_breaks_before_and_after_a_request(floor, serve, tmp_path, monkeypatch, seed):  # noqa: F811
    """Requests are lost, or done without an answer: the next look at the Site decides, nothing is done twice."""
    shop = floor(("a", "b"), (1, 2))
    monkeypatch.setattr(Factory, "address", staticmethod(
        lambda shop: serve(adapter.Adapter(shop.url, list(shop.names)).answer)))
    real, dice, lost = modbus.Line.ask, random.Random(seed), Counter()

    def broken(line, pdu):
        chance = dice.random()
        if chance < .05:
            line.close()
            lost["before", pdu[0]] += 1
            raise ConnectionError("cut")
        answer = real(line, pdu)
        if chance > (.6 if pdu[0] == 16 else .95):
            line.close()
            lost["after", pdu[0]] += 1
            raise ConnectionError("cut")
        return answer

    monkeypatch.setattr(modbus.Line, "ask", broken)
    factory = Factory(shop, tmp_path / "run", 8)
    assert factory.run()["state"] == "COMPLETED" and len(jobs(shop)) == 8
    assert all(checks.judge(*factory.judge())[0].values())
    answers = Counter(e["answer"] for e in read_lines(tmp_path / "run/events.jsonl") if e["kind"] == "message")
    assert lost["after", 16] and lost["before", 3] and answers["NOT_KNOWN"]
    assert set(answers) <= checks.EXPECTED


class Registers:
    """The registers of one order as the map describes them, without an adapter."""

    def __init__(self, names=("a", "p"), order="WO-1", key=0x8FF40110):
        self.head = [0x504C, 1, 0, 1, 5, 0, 8, len(names)]
        self.names, self.order, self.key, self.frames, self.answered = names, order, key, [], {}
        self.gate = threading.Event()
        self.gate.set()

    def answer(self, pdu):
        self.frames.append(pdu)
        first, count = struct.unpack(">HH", pdu[1:5])
        if pdu[0] == 16:
            self.gate.wait(5)
            for at in range(6, len(pdu), 30):
                kind, seq = struct.unpack(">HH", pdu[at:at + 4])
                if kind:
                    self.answered[(first - 2000) // 15 + (at - 6) // 30] = seq
            return pdu[:5]
        if first < 1000:
            data = struct.pack(">8H", *self.head)
        elif first < 3000:
            data = b"".join(struct.pack(">4HI16sH", 1, 1, self.answered.get(n, 0), n in self.answered, 6,
                                        bytes(range(16)), self.key & 0xFFFF)
                            for n in range((first - 1000) // 15, (first - 1000 + count) // 15))
        elif first < 10000:
            data = self.names[(first - 3000) // 32].encode().ljust(64, b"\0")
        else:
            data = struct.pack(">IIH6x64s", self.key, 1, 1, self.order.encode())
        return bytes((3, count * 2)) + data[:count * 2]


CYCLE = Site("EMPTY", True, False, None, "0123456789abcdef0123456789abcdef", 6)


def test_the_frames_of_the_register_map(serve):
    """Section 9 of docs/development/modbus-register-map.md, byte for byte."""
    plc = Registers()
    link = modbus.ModbusTransport(serve(plc.answer), "WO-1", ["p"])
    assert link.read()["p", 2] == Site("EMPTY", True, False, None, bytes(range(16)).hex(), 6)
    assert bytes.fromhex("0304600078") in plc.frames
    link.lines[0].seq = 6
    assert link.send(READY, ("p", 2), CYCLE) == "ACCEPTED"
    assert plc.frames[-2].hex(" ") == (
        "10 08 57 00 0f 1e 00 01 00 07 8f f4 01 10 00 00 00 07 01 23 45 67 89 ab cd ef 01 23 45 67 89 ab cd ef 00 0a")
    link.close()


def test_commands_of_one_ppu_go_out_together(serve):
    plc = Registers()
    link = modbus.ModbusTransport(serve(plc.answer), "WO-1", ["p"])
    link.read()
    plc.gate.clear()                        # the first write is on its way while the others come
    said = {}
    sends = [threading.Thread(target=lambda n=n: said.update({n: link.send(READY, ("p", n), CYCLE)}))
             for n in range(1, 9)]
    for thread in sends:
        thread.start()
    while len(link.lines[0].waiting) < 7:
        pass
    plc.gate.set()
    for thread in sends:
        thread.join(10)
    writes = [pdu for pdu in plc.frames if pdu[0] == 16]
    twice = modbus.Command(1, 9, 1, 7, b""), modbus.Command(1, 9, 1, 7, b"")
    assert twice[0] != twice[1]             # each of them gets an answer of its own
    assert said == dict.fromkeys(range(1, 9), "ACCEPTED") and len(writes) == 2
    assert not link.lines[0].waiting
    link.close()


@pytest.mark.parametrize("order, key", [("WO-2", 0x8FF40110), ("WO-1", 0x12340110), ("WO-1", 0x8FF40111)])
def test_a_site_of_another_order_is_not_shown(serve, order, key):
    link = modbus.ModbusTransport(serve(Registers(order=order, key=key).answer), "WO-1", ["p"])
    assert link.read() == {}
    link.close()


def test_a_wrong_adapter_is_refused_before_the_start(serve):
    def refused(why, ppus=("p",), names=("a", "p"), **head):
        plc = Registers(names)
        for at, value in head.items():
            plc.head[int(at[1:])] = value
        with pytest.raises(rest.Refused, match=why):
            modbus.check(serve(plc.answer), list(ppus))

    refused("register map", _0=1)
    refused("register map", _1=2)
    refused("no link", _3=2)
    refused("does not show one PPU q", ppus=("p", "q"))
    refused("does not show one PPU p", names=("p", "p"))
    with pytest.raises(rest.Refused, match="modbus://127.0.0.1:1"):
        modbus.check("modbus://127.0.0.1:1", ["p"])


def test_nothing_is_known_after_a_wrong_answer(serve):
    """No link, an exception, too few registers: never an old or half picture."""
    plc = Registers()
    wrong = {"answer": None}
    link = modbus.ModbusTransport(serve(lambda pdu: wrong["answer"] or plc.answer(pdu)), "WO-1", ["a", "p"])
    assert len(link.read()) == 16
    for answer in (b"\x83\x02", b"\x03\x02\x00\x01"):
        wrong["answer"] = answer
        assert link.read() is None and link.send(READY, ("p", 1), CYCLE) == "NOT_KNOWN"
    wrong["answer"], plc.head[3] = None, 2
    assert link.read() is None
    plc.head[3] = 1
    assert len(link.read()) == 16
    link.close()


# ------------------------------------------------------------- a wrong result is found
@pytest.fixture(scope="module")
def right(tmp_path_factory):
    """One right run as plain data: 3 PASS, 1 FAIL, 1 NOT_PROCESSED."""
    outcomes = ["PASS", "PASS", "FAIL", "PASS", "NOT_PROCESSED"]
    book, record, told = [], [], Counter()
    for ic, outcome in enumerate(outcomes, 1):
        place = {"ic": ic, "ppu": "p", "site": ic, "cycle_id": f"c{ic}"}
        book += [{**place, "to": "SOCKET", "permitted": False}, {**place, "to": outcome, "permitted": True}]
        if outcome != "NOT_PROCESSED":
            record.append({"ppu_alias": "p", "site_id": ic, "cycle_id": f"c{ic}", "outcome": outcome,
                           "attempts": [{"job_id": f"j{ic}"}]})
            told["p", ic, f"j{ic}"] += 1
    order = {"state": "COMPLETED", "status": "COMPLETED", "target_quantity": 3,
             "counts": {"pass": 3, "fail": 1, "unknown": 0}}
    return order, book, record, told, True


def _wrong_bin(order, book, record, told):
    book[5]["to"] = "PASS"


def _false_pass(order, book, record, told):
    book[5]["to"] = record[2]["outcome"] = "PASS"          # the Manager says it too, but not its count


def _second_job(order, book, record, told):
    record.append({**record[0], "attempts": [{"job_id": "j9"}]})
    told["p", 1, "j9"] += 1


def _job_nobody_ordered(order, book, record, told):
    told["p", 5, "j9"] += 1


def _job_that_never_ran(order, book, record, told):
    del told["p", 1, "j1"]


def _one_too_many(order, book, record, told):
    order["counts"]["pass"] = 4


def _lost_ic(order, book, record, told):
    del book[0:2]


def _ic_left_inside(order, book, record, told):
    book.pop()


def _taken_without_permission(order, book, record, told):
    book[1]["permitted"] = False


def _unknown_as_good(order, book, record, told):
    record[0]["outcome"] = "OUTCOME_UNKNOWN"


def _job_for_an_unprocessed_ic(order, book, record, told):
    record.append({"ppu_alias": "p", "site_id": 5, "cycle_id": "c5", "outcome": "OUTCOME_UNKNOWN",
                   "attempts": [{"job_id": "j5"}]})
    told["p", 5, "j5"] += 1


def _put_in_twice(order, book, record, told):
    book.insert(1, dict(book[0]))


def _put_in_again_later(order, book, record, told):
    book.append({**book[0], "site": 6})
    book.append({**book[1], "site": 6})


def _taken_out_twice(order, book, record, told):
    book.insert(2, dict(book[1]))


def _taken_out_before_it_was_in(order, book, record, told):
    book[0], book[1] = book[1], book[0]


def _taken_from_another_site(order, book, record, told):
    book[1]["site"] = 2


def _unknown_place(order, book, record, told):
    book[9]["to"] = "FLOOR"


def _two_in_one_site(order, book, record, told):
    """IC 2 goes into Site 1 while IC 1 is in it; Manager and PPU agree with the place."""
    for line in book[2:4]:
        line["site"] = 1
    book[1], book[2] = book[2], book[1]
    record[1]["site_id"] = 1
    told["p", 1, "j2"] = told.pop(("p", 2, "j2"))


def _job_at_another_site(order, book, record, told):
    """Manager and PPU agree on a place where the machine did not put the IC."""
    record[0]["site_id"] = 6
    told["p", 6, "j1"] = told.pop(("p", 1, "j1"))


def _job_at_another_ppu(order, book, record, told):
    record[0]["ppu_alias"] = "q"
    told["q", 1, "j1"] = told.pop(("p", 1, "j1"))


def _jobs_exchanged(order, book, record, told):
    for one_, other in ((0, 1), (1, 0)):
        record[one_]["cycle_id"] = f"c{other + 1}"


def test_a_right_run_is_right(right):
    assert all(checks.judge(*right)[0].values())


def test_a_job_of_an_unknown_may_be_at_the_ppu_without_a_number(right):
    order, book, record, told, _ = copy.deepcopy(right)
    del book[1]                                             # it stays in the socket
    order["counts"].update({"pass": 2, "unknown": 1})
    record[0].update(outcome="OUTCOME_UNKNOWN", attempts=[{"job_id": None}])
    rule = "K3 the PPUs did these Jobs and no other"
    assert checks.judge(order, book, record, told, False)[0][rule]
    told["p", 1, "j8"] += 1
    assert not checks.judge(order, book, record, told, False)[0][rule]


@pytest.mark.parametrize("wrong, rule", [
    (_wrong_bin, "K3"), (_false_pass, "K4"), (_second_job, "K2"), (_job_nobody_ordered, "K3"),
    (_job_that_never_ran, "K3"), (_one_too_many, "K4"), (_lost_ic, "K1"), (_ic_left_inside, "K7"),
    (_taken_without_permission, "K5"), (_unknown_as_good, "K6"), (_job_for_an_unprocessed_ic, "K6"),
    (_put_in_twice, "K1"), (_put_in_again_later, "K1"), (_taken_out_twice, "K1"), (_taken_out_before_it_was_in, "K1"),
    (_taken_from_another_site, "K1"), (_unknown_place, "K1"), (_two_in_one_site, "K1"),
    (_job_at_another_site, "K3"), (_job_at_another_ppu, "K3"), (_jobs_exchanged, "K3")])
def test_each_wrong_result_is_found(right, wrong, rule):
    *data, ended = copy.deepcopy(right)
    wrong(*data)
    assert rule in {name[:2] for name, ok in checks.judge(*data, ended)[0].items() if not ok}


def test_a_site_is_used_again_after_every_legal_way_out(right):
    """Site 1: an IC PLASMA never took, one a person took out, then a good one."""
    order, _, record, told, _ = copy.deepcopy(right)
    book = []
    for ic, (to, more) in enumerate((("RETURNED", {}), ("BY_HAND", {}), ("PASS", {"cycle_id": "c3", "permitted": True})), 1):
        place = {"ic": ic, "ppu": "p", "site": 1}
        book += [{**place, "to": "SOCKET", "cycle_id": f"c{ic}", "permitted": False}, {**place, "to": to, **more}]
    record = [{**record[0], "cycle_id": "c2", "outcome": "OUTCOME_UNKNOWN", "attempts": [{"job_id": "j1"}]},
              {**record[0], "cycle_id": "c3", "attempts": [{"job_id": "j2"}]}]
    order.update(target_quantity=1, counts={"pass": 1, "fail": 0, "unknown": 1})
    told = Counter({("p", 1, "j1"): 1, ("p", 1, "j2"): 1})
    assert all(checks.judge(order, book, record, told, True)[0].values())


def test_the_record_of_a_ppu(tmp_path):
    (tmp_path / "p/2026-12-29").mkdir(parents=True)
    line = ("2026-12-28T14:52:41.748852+00:00 INFO  job_queued ppu_id='p' facility_id='f' job_id='{}' site_id={} "
            "operation='programming' execution_owner_kind='rest_client' execution_owner_id='{}' x={{'a': 0.1}}\n")
    (tmp_path / "p/2026-12-29/server.log").write_text(
        line.format("j1", 1, "mine") + line.format("j2", 2, "other") + line.format("j1", 1, "mine"))
    assert checks.ppu_jobs(tmp_path, {"mine"}) == {("p", 1, "j1"): 2}


def test_a_machine_refuses_a_permission_for_another_ic(tmp_path):
    here = Site("UNLOAD", True, True, "PASS", "c2", 1)
    transport = type("T", (), {"read": lambda self: {("p", 1): here}, "send": lambda *a: "ACCEPTED"})()
    book = Journal(tmp_path / "ics")
    book.write(ic=1, ppu="p", site=1, to="SOCKET", cycle_id="c1", permitted=False)
    book.close()
    with pytest.raises(RuleBroken):
        Handler(transport, Journal(tmp_path / "ics"), Journal(tmp_path / "e")).step()


def test_one_arm_serves_the_sites_in_turn(tmp_path):
    now, sent = [0.0], []
    empty = {("p", n): Site("EMPTY", True, False, None, f"c{n}", 0) for n in (1, 2, 3)}

    class Transport:
        def read(self):
            return {k: s for k, s in empty.items() if k[1] not in {n for n, _ in sent}} | {
                ("p", n): empty["p", n]._replace(state="LOADED") for n, _ in sent}

        def send(self, event, key, site):
            sent.append((key[1], now[0]))
            return "ACCEPTED"

    hands = Handler(Transport(), Journal(tmp_path / "i"), Journal(tmp_path / "e"), arms=1,
                    seconds=lambda ic, movement: 2.0, clock=lambda: now[0])
    for now[0] in range(8):
        hands.step()
    assert sorted(at for _, at in sent) == [2, 4, 6]


# ----------------------------------------------------------- scenario, boundary, command
def test_the_same_seed_is_the_same_plan():
    a, b, other = (scenario.parse({**PLAN, **more}) for more in (
        {}, {"name": "other", "controller": "https://x"}, {"seed": 8}))
    assert scenario.plan_hash(a) == scenario.plan_hash(b) != scenario.plan_hash(other)
    assert scenario.image(a) == scenario.image(b) != scenario.image(other)
    a["handler"]["load_s"] = other["handler"]["load_s"] = [0, 9]
    assert scenario.seconds(a, 0, 3, "load_s") == scenario.seconds(a, 0, 3, "load_s")
    assert scenario.seconds(a, 0, 3, "load_s") != scenario.seconds(other, 0, 3, "load_s")
    assert scenario.parse(json.loads(json.dumps(a))) == a
    assert scenario.plan_hash(scenario.parse({**PLAN, "transport": "modbus://10.0.0.5:1502"})) == scenario.plan_hash(b)


@pytest.mark.parametrize("wrong", [
    {"schema": "x/2"}, {"seed": None}, {"seed": True}, {"orders": []}, {"extra": 1}, {"transport": "modbus"}, {"transport": "modbus://a"},
    {"orders": [{"target": 0}]}, {"orders": [{"target": 1, "sites": 9}]}, {"orders": [{"target": 1, "ppus": ["a", "a"]}]},
    {"handler": {"load_s": [2, 1]}}, {"handler": {"arms": 9}}, {"limits": {"max_minutes": 0}}])
def test_a_wrong_scenario_is_refused_as_a_whole(wrong):
    with pytest.raises(scenario.ScenarioError):
        scenario.parse({**PLAN, **wrong})


def test_only_mock_ppus_of_a_known_contract(monkeypatch):
    ppu = {"alias": "p", "ppu_class": "mock", "execution_ready": True, "sites": [{"site_id": n} for n in range(1, 9)]}
    answer = {"contract_version": "1", "ppus": [ppu]}
    monkeypatch.setattr(api, "manager_fleet", lambda url: answer)
    plan = scenario.parse({**PLAN, "orders": [{"target": 1, "ppus": 1}]})
    monkeypatch.setattr(api, "_credential", None)
    with pytest.raises(rest.Refused, match="credential"):
        engine.check(plan)
    monkeypatch.setattr(api, "_credential", "plasma_mc_x." + "a" * 43)
    assert engine.check(plan)["orders"] == [[{"ppu_alias": "p", "site_ids": list(range(1, 9))}]]
    for change, why in (({"contract_version": "2"}, "contract"),
                        ({"ppus": [ppu, {**ppu, "alias": "q", "ppu_class": "physical"}]}, "not a Mock"),
                        ({"ppus": [{**ppu, "execution_ready": False}]}, "not ready"),
                        ({"ppus": [{**ppu, "sites": ppu["sites"][:4]}]}, "scope"), ({"ppus": []}, "scope")):
        monkeypatch.setattr(api, "manager_fleet", lambda url, change=change: {**answer, **change})
        with pytest.raises(rest.Refused, match=why):
            engine.check(plan)


def test_nothing_of_the_manager_is_used():
    files = list((ROOT / "tools/engineering/virtual-factory").rglob("*.py"))
    used = {name for file in files for node in ast.walk(ast.parse(file.read_text())) for name in (
        [a.name for a in node.names] if isinstance(node, ast.Import) else
        [f"{node.module}.{a.name}" for a in node.names] if isinstance(node, ast.ImportFrom) and node.level == 0 else [])}
    assert files and not {name for name in used if name.startswith("plasma") and name not in ("plasma_cli", "plasma_cli.api")}


def test_a_refused_start_writes_nothing(tmp_path, capsys):
    (tmp_path / "s.json").write_text(json.dumps({**PLAN, "seed": -1}))
    token = tmp_path / "token"
    token.write_text("plasma_mc_x." + "a" * 43)
    token.chmod(0o600)
    out = tmp_path / "out"
    assert command.main(["run", str(tmp_path / "s.json"), "--credential-file", str(token), "--out", str(out)]) == 4
    assert "refused" in capsys.readouterr().err and not out.exists()


# ------------------------------------------------ one writer, stop, equipment view, page
TOOL = ROOT / "tools/engineering/virtual-factory"
HOLD = ("import sys, time, pathlib; from virtual_factory import engine; "
        "f = engine.lock(pathlib.Path(sys.argv[1])); print('has it', flush=True); time.sleep(60)")


def tool(*words):
    path = os.pathsep.join([str(TOOL), str(ROOT / "utilities/plasmactl/src")])
    return subprocess.Popen([sys.executable, *map(str, words)], cwd=TOOL, env={**os.environ, "PYTHONPATH": path},
                            text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


@pytest.fixture
def small(floor, tmp_path, monkeypatch):  # noqa: F811
    """The command on a small shop: run(), run("report"), run(out=another folder) -> the exit code."""
    shop, out = floor(), tmp_path / "out"
    ppu = {"alias": "z2", "ppu_class": "mock", "execution_ready": True, "sites": [{"site_id": 1}, {"site_id": 2}]}
    monkeypatch.setattr(api, "manager_fleet", lambda url: {"contract_version": "1", "ppus": [ppu]})
    monkeypatch.setattr(scenario, "image", lambda plan: image())
    order = {"ppus": 1, "sites": 2, "ic": ICPN, "operations": FULL, "target": 3}
    (tmp_path / "s.json").write_text(json.dumps({
        **PLAN, "controller": shop.url, "orders": [order], "limits": {"max_minutes": 1},
        "handler": {"load_s": 0, "unload_s": 0, "poll_s": .05, "settle_s": 0}}))

    def run(what="run", out=out):
        words = [what, str(out)] if what == "report" else [what, str(tmp_path / "s.json"), "--out", str(out)]
        return command.main([*words, "--credential-file", str(tmp_path / "0.token")])

    return shop, out, run


@pytest.mark.parametrize("end", [signal.SIGKILL, signal.SIGTERM])
def test_a_folder_has_one_writer_and_a_dead_one_blocks_nobody(small, tmp_path, capsys, end):
    shop, out, run = small
    out.mkdir()
    (out / "events.jsonl").write_text('{"t": 1, "kind": "start"}\n')
    (out / "stop").touch()
    before = {p.name: p.read_bytes() for p in out.iterdir()}
    first = tool("-c", HOLD, out)
    try:
        assert first.stdout.readline() == "has it\n"
        lock = (out / "lock").stat().st_ino
        assert run() == 4 and run("report") == 4 and capsys.readouterr().err.count("another run") == 2
        first.send_signal(signal.SIGSTOP)                   # it stands still, but it lives: the lock stays its own
        assert run() == 4 and "another run" in capsys.readouterr().err
        assert {p.name: p.read_bytes() for p in out.iterdir() if p.name != "lock"} == before and not jobs(shop)
        assert run(out=tmp_path / "other") == 3 and len(jobs(shop)) == 3        # another folder is free
    finally:
        first.send_signal(signal.SIGCONT)
        first.send_signal(end)
        first.wait(10)
    assert run() == 3 and len(jobs(shop)) == 6              # no log of the PPUs: at best NOT VERIFIED
    assert (out / "lock").stat().st_ino == lock             # never removed, never replaced


def test_stop_and_go_on(small, monkeypatch):
    shop, out, run = small
    submit = rest.Mes.submit
    monkeypatch.setattr(rest.Mes, "submit", lambda mes: (submit(mes), (out / "stop").touch()))
    assert run() == 2
    assert [e["why"] for e in json.loads((out / "report.json").read_text())["stops"]] == ["stopped by the user"]
    monkeypatch.setattr(rest.Mes, "submit", submit)
    assert run() == 3 and len(jobs(shop)) == 3
    view = json.loads((out / "report.json").read_text())["equipment"]
    assert view["recorded"] and view["orders"][0]["bins"]["PASS"] == 3 and view["in_sockets"] == 0
    assert "run stopped" in {alarm[0] for alarm in view["alarms"]}
    assert sum(view["ms"].values()) == sum(sum(site["ms"].values()) for site in view["sites"]) > 0


def test_a_stopped_run_waits_for_the_jobs_that_run(small, monkeypatch):
    """Else the PPUs have Jobs that the Manager's record has not yet, and a right run gets FAIL."""
    shop, out, run = small
    submit, tick, late = rest.Mes.submit, rest.Mes.tick, []

    def slow(mes):
        tick(mes)
        if (out / "stop").exists():
            late.append(1)
            mes.view = {**mes.view, "sites": [{"state": "RUNNING" if len(late) < 4 else "HELD"}]}
        return True

    monkeypatch.setattr(rest.Mes, "submit", lambda mes: (submit(mes), (out / "stop").touch()))
    monkeypatch.setattr(rest.Mes, "tick", slow)
    assert run() == 2 and len(late) >= 4


def test_half_a_line_is_dropped_and_the_others_stay(tmp_path):
    (tmp_path / "j").write_bytes(b'{"a":  1}\n{"b": ')
    Journal(tmp_path / "j").close()
    assert (tmp_path / "j").read_bytes() == b'{"a":  1}\n'


def equip(*lines, target=9, now=None):
    machine = equipment.Equipment([target])
    for t, kind, *more in lines:
        machine.add({"t": t, **({} if kind == "book" else {"kind": kind}), **(more[0] if more else {})})
    return machine.view(now)


def at(state, site=1, is_open=True, permitted=False, ic=True, hand="", starts=0):
    return {"sites": [["p", site, state, is_open, permitted, ic, hand, starts]]}


LOOK = {"sites": []}


def test_every_millisecond_of_a_site_has_one_activity():
    view = equip((1, "look", at("EMPTY", ic=False, hand="load", starts=3)), (4.5, "look", at("EMPTY")),
                 (5, "look", at("LOADED")), (5.2, "look", at("GRANTED")), (5.75, "look", at("RUNNING")),
                 (9, "look", at("UNLOAD")), (9.1, "look", at("UNLOAD", permitted=True, hand="unload", starts=9.1)),
                 (10, "look", at("UNLOAD", permitted=True, ic=False)), (10.4, "look", at("EMPTY", is_open=False, ic=False)),
                 (12.123, "ended"))
    assert view["ms"] == {"waiting for an arm": 2000, "loading": 1500, "waiting to be taken over": 500,
                          "waiting for PLASMA": 1150, "programming": 3250, "waiting for permission": 100,
                          "unloading": 900, "no session": 1723}
    assert sum(view["ms"].values()) == 11123 and view["sites"][0]["activity"] is None and not view["alarms"]


@pytest.mark.parametrize("lines, now, unknown", [
    ([(4, "blind", {"since": 2}), (8, "look", at("RUNNING"))], 9, 6000),            # no answer
    ([(3, "look", LOOK), (8, "start"), (8, "look", at("RUNNING"))], 9, 5000),       # killed and started again
    ([(3, "look", LOOK)], None, 0), ([(3, "look", LOOK)], 9, 0),                    # killed; quiet for 6 s
    ([(3, "look", LOOK)], 60, 57000), ([(60, "look", LOOK)], 60, 59000),            # nobody looked
    ([(3, "look", LOOK), (4, "incomplete", {"why": "x"})], None, 1000),             # stopped
    ([(3, "look", at("SOMETHING NEW"))], 9, 6000)])
def test_time_without_evidence_is_not_known(lines, now, unknown):
    view = equip((1, "look", at("RUNNING")), *lines, now=now)
    assert view["ms"].get("not known", 0) == unknown and sum(view["ms"].values()) == view["to"] - 1000
    if now is None or unknown == 57000:                     # the last observed state stays, with its time
        site = view["sites"][0]
        assert (site["activity"], site["state"], site["seen"]) == ("not known", "RUNNING", 1000)


def test_alarms_have_a_start_an_end_and_a_reason():
    view = equip((1, "order", {"order": 0}), (1, "look", at("EMPTY", 2, is_open=False, ic=False)),
                 (2, "book", {"ppu": "p", "site": 1, "ic": 1, "to": "SOCKET"}), (3, "look", at("HELD")),
                 (8, "look", LOOK), (14, "look", at("EMPTY", 2)), (15, "blind", {"since": 14}), (16, "look", LOOK),
                 (17, "blind", {"since": 17}), (22, "look", LOOK), (23, "session", {"ppu": "p", "refused": "no"}),
                 (24, "message", {"ppu": "p", "site": 2, "answer": "odd"}),
                 (24, "message", {"ppu": "p", "site": 2, "answer": "ACCEPTED"}))
    assert [(a[0], a[2], a[3]) for a in view["alarms"]] == [
        ("no session", 1000, 14000), ("no answer", 17000, 22000), ("session refused", 23000, 23000),
        ("refusal nobody expects", 24000, 24000), ("Site held", 3000, None)]
    lines = [(1, "order", {"order": 0}), (1, "look", at("EMPTY", is_open=False, ic=False)),
             (2, "book", {"ppu": "p", "site": 2, "ic": 1, "to": "SOCKET"}), (14, "look", LOOK)]
    assert not equip(*lines, target=1)["alarms"] and equip(*lines, target=2)["alarms"]


def test_the_view_does_not_grow():
    lines = [(1 + n, "message", {"ppu": "p", "site": 1, "answer": "odd"}) for n in range(5000)]
    view = equip((1, "look", at("RUNNING")), *lines)
    assert view["alarm_count"] == 5000 and len(view["alarms"]) == 200


@pytest.fixture
def desk(tmp_path):
    """The page's server as a process: ask(path, body, **headers) -> status, answer."""
    (tmp_path / "secret.token").write_text("plasma_mc_x.TOPSECRET")
    server = tool("-m", "virtual_factory", "ui", tmp_path / "home", "--credential-file", tmp_path / "secret.token")
    here, key = server.stdout.readline().strip().split("/#")
    host = here.removeprefix("http://")

    def ask(path, body=None, **headers):
        peer = http.client.HTTPConnection(host, timeout=30)
        data = b"" if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        given = {"X-Key": key, "Host": host, "Content-Length": str(len(data)), **({} if body is None else {"Origin": here}),
                 **{name.replace("_", "-"): value for name, value in headers.items()}}
        peer.putrequest("GET" if body is None else "POST", path, skip_host=True)
        for name, value in given.items():
            if value is not None:
                peer.putheader(name, value)
        peer.endheaders(data)
        answer = peer.getresponse()
        return answer.status, answer.read().decode()

    ask.home, ask.port, ask.key = tmp_path / "home", int(host.rpartition(":")[2]), key
    yield ask
    server.kill()
    server.wait()


def test_the_page_answers_only_its_own_reader(desk):
    assert desk("/api/list")[0] == 200 and desk("/")[0] == 200
    assert desk.key not in desk("/")[1] and "Not a hardware result" in desk("/")[1]
    for address in ("127.0.0.2", socket.gethostbyname(socket.gethostname())):
        if address != "127.0.0.1":
            with pytest.raises(OSError):
                socket.create_connection((address, desk.port), 2)
    for path, body in (("/api/list", None), ("/api/start", {"name": "x"})):
        for wrong in ({"X_Key": None}, {"X_Key": "0" * 32}, {"X_Key": "é"}, {"Host": "evil.example"},
                      {"Host": f"localhost:{desk.port}"}, {"Origin": "https://evil.example"}, {"Origin": "null"},
                      *([] if body is None else [{"Origin": None}])):
            assert desk(path, body, **wrong)[0] == 403, wrong
    assert desk("/", Host="evil.example")[0] == 403 and not list((desk.home / "runs").iterdir())


def test_no_name_leads_out_of_the_folder(desk, tmp_path):
    (tmp_path / "s.json").write_text("{}")
    (desk.home / "scenarios/link.json").symlink_to(tmp_path / "s.json")
    (desk.home / "runs/link").symlink_to(tmp_path)
    for name in ("../s", "..", ".", "", "/etc/passwd", "a/b", "a\\b", "%2e%2e%2fs", "a\0", "-x", "a\n", "link", "x" * 101):
        for path, body in (("save", {"name": name, "text": json.dumps(PLAN)}), ("check", {"name": name}),
                           ("start", {"name": name}), ("start", {"run": name}), ("stop", {"run": name})):
            assert desk(f"/api/{path}", body)[0] == 400, (path, name)
        if name.isprintable():
            assert desk(f"/api/run/{name}")[0] == 400 and desk(f"/api/scenario/{name}")[0] == 400, name
    assert (tmp_path / "s.json").read_text() == "{}"
    for what in ("_alive", "__init__", "lock", "start", "serve"):
        assert desk(f"/api/{what}")[0] == 404
    for body in (b"no json", b"[]", b"1", b'{"name": 1, "text": ""}', b'{"x": 1}', b'{"name": "a", "text": "[]"}'):
        assert desk("/api/save", body)[0] == 400, body
    assert "too long" in desk("/api/save", b"", Content_Length="999999999")[1]


def test_the_page_starts_the_command_and_a_live_run_only_once(desk):
    plan = {**PLAN, "name": "<script>alert(1)</script>", "controller": "http://127.0.0.1:1"}
    assert desk("/api/save", {"name": "a", "text": json.dumps({**plan, "orders": []})})[0] == 400
    assert desk("/api/save", {"name": "a", "text": json.dumps(plan)})[0] == 200
    said = [desk("/api/check", {"name": "a"})[1]]
    run = json.loads(desk("/api/start", {"name": "a"})[1])["run"]
    assert "is running" in desk("/api/start", {"name": "a"})[1]                 # the second click
    end = time.monotonic() + 20
    while json.loads(desk(f"/api/run/{run}")[1])["alive"] and time.monotonic() < end:
        time.sleep(.1)
    said += [desk(f"/api/run/{run}")[1], *(p.read_text() for p in desk.home.rglob("*") if p.is_file())]
    assert "refused" in said[0] and "refused" in said[1] and "verdict" not in said[1]
    assert not any("TOPSECRET" in text for text in said)
    assert desk("/api/start", {"run": run})[0] == 400       # it was refused: no order to go on with
    folder = desk.home / "runs" / run                       # now a run that somebody else started here
    (folder / "scenario.json").write_text(json.dumps(plan))
    with engine.lock(folder):
        for body in ({"name": "a"}, {"run": run}):
            assert "is running" in desk("/api/start", body)[1]
        assert desk("/api/stop", {"run": run})[0] == 200 and (folder / "stop").exists()
    assert desk("/api/stop", {"run": run})[0] == 400 and len(list((desk.home / "runs").iterdir())) == 1


def test_an_old_or_changed_run_has_no_verdict_of_before(tmp_path):
    folder = tmp_path / "home/runs/r"
    folder.mkdir(parents=True)
    (folder / "scenario.json").write_text(json.dumps(scenario.parse(PLAN)))
    (folder / "run.json").write_text("{}")
    (folder / "events.jsonl").write_text('{"t": 1, "kind": "start"}\n')
    (folder / "report.json").write_text(json.dumps({"verdict": "PASS", "lines": 1}))
    page = ui.Desk(tmp_path / "home", tmp_path / "t", None)
    assert page.run("r")["verdict"] == "PASS" and page.run("r")["equipment"]["recorded"] is False
    with engine.lock(folder):
        assert "verdict" not in page.run("r")
    with open(folder / "events.jsonl", "a") as events:      # it went on and was killed in the middle of a line
        events.write('{"t": 2, "kind": "start"}\n{"t": 3, "ki')
    assert "verdict" not in page.run("r")


def test_a_name_with_html_stays_a_name():
    evil = "</script><script>alert(1)</script><img src=x onerror=alert(1)>"
    text = equipment.page({"name": evil})
    data = text.partition('id="data">')[2].partition("</script>")[0]
    assert evil not in text and json.loads(data) == {"name": evil} and text.count("<script") == 2
    assert not re.search(r"innerHTML|outerHTML|insertAdjacent|document\.write|eval\(|https?://", text)


def test_the_judge_asks_again_when_an_answer_is_lost(monkeypatch):
    naps, asked = [], []
    monkeypatch.setattr(checks.time, "sleep", naps.append)

    def lossy(lost, error=api.FleetError("lost")):
        asked.append(1)
        if len(asked) <= lost:
            raise error
        return "read"

    assert checks._read(lossy, 4) == "read" and naps == [1, 2, 4, 8]
    asked.clear()
    with pytest.raises(api.FleetError):
        checks._read(lossy, 9)
    assert len(asked) == 5
    asked.clear()
    with pytest.raises(api.ManagerRefused):
        checks._read(lossy, 9, error=api.ManagerRefused(404, "no", ""))
    assert len(asked) == 1


def test_a_run_that_could_not_be_judged_says_so(monkeypatch, tmp_path):
    def gone(*_):
        raise api.FleetError("Manager GET failed")
    monkeypatch.setattr(checks, "report", gone)
    with pytest.raises(api.FleetError, match="is not judged, use `report` later: Manager GET failed"):
        equipment.report(tmp_path)
