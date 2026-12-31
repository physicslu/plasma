"""Host-only: the planned faults of the Virtual Factory (AF-05 PR 5) against the real Manager code and,
over Modbus, the real adapter. The PPUs are fakes, nothing is programmed."""
from __future__ import annotations

import gc
import json
import re
from collections import Counter

import pytest

from .test_virtual_factory import (  # noqa: F401
    FULL, ICPN, PLAN, ROOT, Factory, Journal, api, checks, command, floor, image, modbus, read_lines, rest, scenario, serve, way)

from plasma_manager import production_log  # noqa: E402
from virtual_factory import faults  # noqa: E402  (found through test_virtual_factory)

HASH = "8756e0392095b42d11dba265e812181d8f47f0df2e79d50cd6d222e7e70366d1"            # of version 0.4.0
ALWAYS = [kind for kind in scenario.FAULTS if kind != "late_copy"]
SAID = {"message_twice": {"DUPLICATE", "handler_event_stale"}, "message_late": {"DUPLICATE", "handler_event_stale"},
        "message_old": {"DUPLICATE", "handler_event_stale"}, "wrong_site": {"handler_event_stale", "work_order_site_mismatch"},
        "early_report": {"handler_unload_not_permitted"}, "answer_lost": {"ACCEPTED"},
        "frame_length": {"closed"}, "connection_fifth": {"closed"}, "order_twice": {"ACCEPTED"},
        "order_revision": {"ACCEPTED"}, "credential_wrong": {"HTTP 401"}}


@pytest.fixture(autouse=True)
def all_closed(monkeypatch, tmp_path):
    """All tests of the suite share one process: no connection or file of a finished test stays open."""
    made, init = [], Factory.__init__
    monkeypatch.setattr(Factory, "__init__", lambda self, *a, **k: (made.append(self), init(self, *a, **k))[1])
    yield
    for factory in made:
        for one in (factory.hands.transport, factory.hands.book, factory.book, factory.events):
            one.close()
        factory.hands._pool.shutdown()
        factory.shop.turn = None
    for name, log in list(production_log._OPEN.items()):
        if name.startswith(str(tmp_path.resolve())):
            log.close()
    made.clear()
    gc.collect()


class Troubled(Factory):
    def __init__(self, shop, folder, target, planned, **more):
        at = self.address(shop)
        self.address = lambda _: at
        self.plan = scenario.parse({**PLAN, "transport": at, "faults": planned})
        super().__init__(shop, folder, target, **more)
        shop.turn = self.turn

    def machine(self):
        super().machine()
        self.hands = faults.FaultyHandler(self.hands.transport, self.book, self.events, self.plan, 0, self.mes,
                                          clock=self.clock)
        self.mes.tick, self.look = lambda: self.hands.tick(), getattr(self, "look", self.mes.tick)
        self.hands.mes = self
        self.shop.turn = self.turn

    def turn(self):                         # here a whole order fits into one look of the MES: its faults come in between
        self.hands.step()
        look, self.look = self.look, lambda: True
        self.hands.tick()
        self.look = look

    # what the machine needs of the MES, with the look of the real one
    order = property(lambda self: self.mes.order, lambda self, new: setattr(self.mes, "order", new))
    view = property(lambda self: self.mes.view)
    url = property(lambda self: self.mes.url)
    submit = property(lambda self: self.mes.submit)
    tick = property(lambda self: self.look)

    def seen(self):
        found = {}
        for line in read_lines(self.folder / "events.jsonl"):
            if line["kind"] == "fault":
                found.setdefault(line["fault"], []).append((line["ic"], line["answer"]))
        return found


def plan_of(kinds, **where):
    return [{"kind": kind, **where, **({"seconds": .2} if kind == "line_silent" else {})} for kind in kinds]


def settled(factory, target):
    rules, facts = checks.judge(*factory.judge())
    assert all(rules.values()), (rules, facts)
    assert facts["bins"]["PASS"] == target == len(jobs_of(factory))
    for kind, done in factory.seen().items():
        assert {answer for _, answer in done} <= checks.ALLOWED.get(kind, {None}), (kind, done)


def jobs_of(factory):
    from .test_handler_handshake import jobs
    return jobs(factory.shop)


@pytest.mark.parametrize("kind", ALWAYS)
def test_each_fault_alone(way, floor, tmp_path, kind):  # noqa: F811
    factory = Troubled(floor(("a", "b"), (1, 2)), tmp_path / "run", 14, plan_of([kind], every=3))
    assert factory.run(ticks=200)["state"] == "COMPLETED"
    settled(factory, 14)
    done = factory.seen()
    assert set(done) == {kind} and len(done[kind]) >= (1 if kind == "early_report" else 3), done
    assert {answer for _, answer in done[kind]} & SAID.get(kind, {None}), done


@pytest.fixture
def wired(monkeypatch, serve):  # noqa: F811
    from plasma_cli import modbus as adapter
    monkeypatch.setattr(Factory, "address", staticmethod(
        lambda shop: serve(adapter.Adapter(shop.url, list(shop.names)).answer)))


@pytest.mark.parametrize("kind", scenario.MODBUS_FAULTS)
def test_each_fault_of_the_wire(wired, floor, tmp_path, kind):  # noqa: F811
    factory = Troubled(floor(("a", "b"), (1, 2)), tmp_path / "run", 14, plan_of([kind], every=3))
    assert factory.run(ticks=200)["state"] == "COMPLETED"
    settled(factory, 14)
    done = factory.seen()
    assert set(done) == {kind} and len(done[kind]) >= 3 and {a for _, a in done[kind]} & SAID.get(kind, {None}), done


@pytest.mark.parametrize("seed", range(3))
def test_all_faults_mixed(way, floor, tmp_path, seed):  # noqa: F811
    shop = floor(("a", "b"), (1, 2))
    kinds = ALWAYS + ([] if way(shop) == "rest" else [*scenario.MODBUS_FAULTS])
    factory = Troubled(shop, tmp_path / "run", 30, plan_of(kinds, every=9))
    factory.plan["seed"] = seed
    assert factory.run(ticks=200)["state"] == "COMPLETED"
    settled(factory, 30)
    assert len(factory.seen()) >= len(kinds) - 3


@pytest.mark.parametrize("kind", ["message_old", "request_lost", "connection_cut", "restart"])
def test_a_fault_is_done_and_not_only_written_down(wired, floor, tmp_path, monkeypatch, kind):  # noqa: F811
    """Counted at the transport and at the connections, not in the journal."""
    sent, closed, close = [], [], modbus.Line.close
    factory = Troubled(floor(sites=(1, 2)), tmp_path / "run", 8, plan_of([kind], every=2))
    send = factory.hands.transport.send
    monkeypatch.setattr(factory.hands.transport, "send", lambda *m: (sent.append((m[0], m[2].cycle_id)), send(*m))[1])
    monkeypatch.setattr(modbus.Line, "close", lambda line: (closed.append(line._peer), close(line))[1])
    assert factory.run(ticks=200)["state"] == "COMPLETED"
    settled(factory, 8)
    done = len(factory.seen()[kind])
    told = [line["answer"] for line in read_lines(factory.folder / "events.jsonl") if line["kind"] == "message"]
    assert done >= 3
    if kind == "message_old":
        assert len(sent) - len(set(sent)) == done
    elif kind == "request_lost":
        assert told.count("NOT_KNOWN") == done == len(told) - len(sent)
    else:                                                   # and nothing else closes a connection here
        assert len([peer for peer in closed if peer is not None]) >= done


def test_an_old_message_is_another_one(way, floor, tmp_path):  # noqa: F811
    """A message that never arrived and is sent again is not an old one: PLASMA takes it, and is right."""
    factory = Troubled(floor(("a", "b"), (1, 2)), tmp_path / "run", 14, plan_of(["request_lost", "message_old"], every=1))
    assert factory.run(ticks=200)["state"] == "COMPLETED"
    settled(factory, 14)
    assert len(factory.seen()["message_old"]) >= 5


def test_a_late_copy_of_a_refused_message_starts_no_job(way, floor, tmp_path):  # noqa: F811
    """It comes when its IC is out and the session is open."""
    shop = floor(sites=(1, 2))
    factory = Troubled(shop, tmp_path / "run", 4, plan_of(["late_copy"], at=1))
    factory.mes.submit()
    for _ in range(3):
        factory.hands.step()                                # no session yet: in, refused, out
    assert factory.run()["state"] == "COMPLETED"
    rules, facts = checks.judge(*factory.judge())
    assert factory.seen() == {"late_copy": [(1, "handler_event_stale")]}, facts
    assert all(rules.values()) and facts["bins"]["RETURNED"] >= 1, (rules, facts)
    assert len(jobs_of(factory)) == facts["bins"]["PASS"] == 4


def test_a_killed_run_does_no_fault_twice(way, floor, tmp_path):  # noqa: F811
    factory = Troubled(floor(("a", "b"), (1, 2)), tmp_path / "run", 14, plan_of(["order_revision", "answer_lost"], every=4))
    killed = []

    def turn():
        factory.turn()
        if not killed and len(factory.seen().get("order_revision", ())) == 2:
            killed.append(factory.seen())
            assert factory.mes.order["revision"] == 3
            factory.mes.order.update(revision=1, max_makeup=0)          # what a new process knows
            factory.events = Journal(factory.folder / "events.jsonl")
            factory.machine()
            factory.shop.turn = turn
            assert (factory.mes.order["revision"], factory.mes.order["max_makeup"]) == (3, 2)

    factory.shop.turn = turn
    assert factory.run(ticks=200)["state"] == "COMPLETED" and killed
    settled(factory, 14)
    for kind, done in factory.seen().items():
        assert len(done) == len({ic for ic, _ in done}) and done[:len(killed[0].get(kind, []))] == killed[0].get(kind, [])


def test_the_seed_says_which_ic():
    def ics(**change):
        plan = scenario.parse({**PLAN, "faults": plan_of(["jam", "restart"], every=50), **change})
        return [[ic for ic in range(1, 1001) if scenario.has_fault(plan, 0, n, ic)] for n in (0, 1)]
    assert ics() == ics() != ics(seed=8) and ics()[0] != ics()[1]
    assert all([(ic - 1) // 50 for ic in found] == list(range(20)) for found in ics())


@pytest.mark.parametrize("wrong", [
    {"kind": "fire", "at": 1}, {"kind": "jam"}, {"kind": "jam", "at": 1, "every": 2}, {"kind": "jam", "at": -1},
    {"kind": "jam", "at": 1, "seconds": 61}, {"kind": "restart", "at": 1, "seconds": 1}, {"kind": "frame_partial", "at": 1},
    {"kind": "jam", "at": 1.5}, "jam"])
def test_a_wrong_fault_is_refused(wrong):
    with pytest.raises(scenario.ScenarioError, match=r"faults\[0\]"):
        scenario.parse({**PLAN, "faults": [wrong]})


def test_a_plan_without_faults_keeps_its_hash():
    plan = scenario.load(ROOT / "tools/engineering/virtual-factory/examples/64-sites.json")
    assert scenario.plan_hash(plan) == HASH != scenario.plan_hash({**plan, "faults": plan_of(["jam"], at=1)})


def test_the_report_judges_the_faults(floor, tmp_path, monkeypatch, capsys):  # noqa: F811
    shop = floor()
    ppu = {"alias": "z2", "ppu_class": "mock", "execution_ready": True, "sites": [{"site_id": 1}, {"site_id": 2}]}
    monkeypatch.setattr(api, "manager_fleet", lambda url: {"contract_version": "1", "ppus": [ppu]})
    monkeypatch.setattr(scenario, "image", lambda plan: image())
    (tmp_path / "s.json").write_text(json.dumps({
        **PLAN, "controller": shop.url, "orders": [{"ppus": 1, "sites": 2, "ic": ICPN, "operations": FULL, "target": 5}],
        "handler": {"load_s": 0, "unload_s": 0, "poll_s": .05, "settle_s": 0}, "limits": {"max_minutes": 1},
        "faults": [{"kind": "message_twice", "at": 2}, {"kind": "answer_lost", "at": 900}]}))
    words = ["--credential-file", str(tmp_path / "0.token")]
    assert command.main(["run", str(tmp_path / "s.json"), *words, "--out", str(tmp_path / "out")]) == 3
    result = json.loads((tmp_path / "out/report.json").read_text())
    assert result["broken"] == [] and result["faults_that_never_came"] == ["answer_lost"]
    assert sum(result["faults"]["message_twice"].values()) == 1 and result["orders"][0]["counts"]["pass"] == 5
    monkeypatch.setattr(checks, "ppu_jobs", lambda logs, batches: Counter(
        (r["ppu_alias"], r["site_id"], a["job_id"]) for b in batches for r in checks.cycles(shop.url, b) for a in r["attempts"]))
    assert checks.report(tmp_path / "out", tmp_path)["verdict"] == "NOT VERIFIED"      # one never came
    events = tmp_path / "out/events.jsonl"
    lines = [json.loads(line) for line in events.read_text().splitlines()]
    more = {"t": lines[-1]["t"], "kind": "fault", "fault": "answer_lost", "n": 1, "order": 0, "ic": 3}
    events.write_text("".join(json.dumps(line) + "\n" for line in [*lines, {**more, "answer": "NOT_KNOWN"}]))
    assert checks.report(tmp_path / "out", tmp_path)["verdict"] == "NOT VERIFIED"      # nobody knows that it came
    events.write_text("".join(json.dumps(line) + "\n" for line in [*lines, {**more, "answer": "ACCEPTED"}]))
    assert checks.report(tmp_path / "out", tmp_path)["verdict"] == "PASS"
    events.write_text("".join(json.dumps(line) + "\n" for line in [*lines, {**more, "answer": "HTTP 500"}]))
    result = checks.report(tmp_path / "out", tmp_path)
    assert result["verdict"] == "FAIL" and result["broken"] == ["K8 answer to answer_lost at IC 3: HTTP 500"]


@pytest.mark.parametrize("accepted_after", [True, False])
def test_a_load_that_plasma_never_took_goes_to_the_next_ic(floor, tmp_path, monkeypatch, accepted_after):  # noqa: F811
    """Its ID may come again. But only if PLASMA took the message of the IC that is inside, not a late one."""
    factory = Factory(floor(sites=(1, 2)), tmp_path / "run", 4)
    assert factory.run()["state"] == "COMPLETED"
    folder, book = factory.folder, read_lines(factory.folder / "ics.jsonl")
    first, at = book[0], book[0]["t"]
    lost = [{**first, "t": at - 9}, {**first, "t": at - 5, "to": "RETURNED", "permitted": False}]
    lines = read_lines(folder / "events.jsonl")
    for line in lines:
        if line.get("event") == "PresentationReady" and line["cycle_id"] == first["cycle_id"]:
            line["t"] = at + 1 if accepted_after else at - 1
    lines = [{"t": 1, "kind": "order", "order": 0, "id": "WO-1"}, *lines, {"t": 3, "kind": "ended", "order": 0, "state": "COMPLETED"}]
    for name, content in (("ics-1.jsonl", [*lost, *({**line, "ic": line["ic"] + 1} for line in book)]), ("events.jsonl", lines),
                          ("scenario.json", [PLAN]), ("run.json", [{
                              "controller": factory.shop.url, "orders": [[{"ppu_alias": "z2"}]], "run": "r", "simulator": "0",
                              "transport": "rest", "plan_sha256": "", "mock_ppus": ["z2"], "contract": "1"}])):
        (folder / name).write_text("".join(json.dumps(line) + "\n" for line in content))
    result = checks.report(folder)
    assert (result["broken"] == []) is accepted_after, result["broken"]
    assert accepted_after or any("K1" in rule for rule in result["broken"])


def added(log, line):
    """The line at the end of the log, with the next number and in no durable group."""
    at, _, rest = re.sub('"group":[^]]*],', "", line).split(" ", 2)
    return [*log, f"{at} {int(log[-1].split(' ')[1]) + 1} {rest}"]


@pytest.mark.parametrize("change, passes", [
    ("nothing", True), ("another number", False), ("another Site", False), ("UnloadAcknowledged", False),
    ("not returned", False), ("no PPU log", False), ("a Job at a PPU", False), ("an intent", False),
    ("no Manager log", False), ("no session start", False), ("not in one group", False),
    ("an intent, half written", False), ("an intent without its line end", False), ("no intents", False),
    ("one intent is missing", False), ("the intent of another Job", False), ("a line twice", False),
    ("no first lines", False), ("cut after the session start", False), ("cut before the order ended", False),
    ("no Sites in the session", False), ("another number in the session", False),
    ("the intent is missing, only its number shows it", False), ("a group that is not whole", False),
    ("handler_load_seq_not_rising", False),
    # The Manager deleted its first file: None is NOT VERIFIED.
    ("first file deleted", None), ("first file deleted before the session start", None),
    ("first file deleted, the load is still there", False), ("first file deleted, no word of a complete one", False),
    ("first file deleted, another one was complete", False), ("first file deleted, the order was not open", False),
    ("first file deleted, no such Site", False), ("first file deleted, its first line too", False),
    ("first file deleted, a line is missing", False), ("first file deleted, one line twice", False),
    ("first file deleted, half a line", False), ("first file deleted, not to the end", False),
    ("first file deleted, a later intent is missing", False), ("first file deleted, an intent of the load", False),
    ("first file deleted, another number", False), ("first file deleted, not returned", False),
    ("first file deleted, a Job at a PPU", False), ("first file deleted, no PPU log", False),
    ("first file deleted, another refusal", False)])
def test_a_stale_answer_needs_its_whole_proof(floor, tmp_path, monkeypatch, change, passes):  # noqa: F811
    """K8: expected only for a load that a session start voided, that came back and that never got a Job."""
    shop = floor(sites=(1,))
    factory = Factory(shop, tmp_path / "run", 2)
    factory.mes.submit()
    old = factory.hands.transport.read()["z2", 1]
    shop.turn = lambda: (said.append(factory.hands.transport.send("PresentationReady", ("z2", 1), old)) if not said else None,
                         factory.hands.step())
    cut, change = change.startswith("first file deleted"), change.removeprefix("first file deleted").removeprefix(", ")
    if change == " before the session start":
        shop.batches.production_log.rotate()
    elif cut:                                               # while the first IC is inside
        step = factory.hands.step
        factory.hands.step = lambda: (step(), rotated or (rotated.append(1), shop.batches.production_log.rotate()))[0]
    said, folder, rotated, other = [], factory.folder, [], []
    assert factory.run()["state"] == "COMPLETED" and said == ["handler_event_stale"]
    book = [{**line, "ic": line["ic"] + 1} for line in read_lines(folder / "ics.jsonl")]
    lost = {**book[0], "ic": 1, "cycle_id": old.cycle_id, "permitted": False}
    message = {"kind": "message", "event": "PresentationReady", "ppu": "z2", "site": 1, "cycle_id": old.cycle_id,
               "answer": said[0], "ms": 1, "t": 1}
    message.update({"another number": {"cycle_id": "7" * 32}, "another Site": {"site": 2},
                    "UnloadAcknowledged": {"event": change},
                    "handler_load_seq_not_rising": {"answer": change}}.get(change, {}))
    logs = tmp_path / "logs/production-log"
    logs.mkdir(parents=True)
    log = "".join(file.read_text() for file in sorted(shop.path.glob("production-log/*.log"))).splitlines(True)
    intent = next(line for line in log if " RUN.INTENT " in line)
    log = added(log, intent.replace('"reservation"', '"other"'))            # a Job without an order
    load, bad = next(n for n, line in enumerate(log) if " WORK_ORDER.LOAD " in line), added(log, intent.replace(book[0]["cycle_id"], old.cycle_id))
    group = re.search('"group":[^]]*', log[load])[0]
    log = {
        "an intent": bad, "an intent, half written": [*log, bad[-1][:-9]], "an intent without its line end": [*log, bad[-1][:-1]],
        "one intent is missing": [line for line in log if line != intent], "a line twice": [log[0], *log],
        "the intent of another Job": [line.replace(book[0]["cycle_id"], "6" * 32) if line == intent else line for line in log],
        "no first lines": log[load - 3:], "cut after the session start": log[:load + 1],
        "another number in the session": [line.replace('"cycle_id":"', '"cycle_id":"0') if " SITE.ACCEPTED " in line else line for line in log],
        "the intent is missing, only its number shows it": [line for line in added(bad, log[-1]) if line != bad[-1]],
        "a group that is not whole": [line.replace(group, group + "0") for line in log],        # ten times as many lines
        "not in one group": [line.replace('"group":[', '"group":[9') if " WORK_ORDER.LOAD " in line else line for line in log],
    }.get(change, log)
    if cut:
        log = log[next(n for n, line in enumerate(log) if n and " LOG.OPEN " in line):]
        later = next(n for n, line in enumerate(log) if " RUN.INTENT " in line)
        site = re.search('"site:z2#1":{"cycle_id":"([^"]*)', log[0])[1]
        log = {
            "the load is still there": [log[0].replace(site, old.cycle_id), *log[1:]],
            "no word of a complete one": [re.sub('"previous_complete":[^]]*]', '"previous_complete":null', log[0]), *log[1:]],
            "another one was complete": [log[0].replace('"previous_complete":["', '"previous_complete":["0'), *log[1:]],
            "the order was not open": [log[0].replace('"WO-1":{"counts"', '"WO-2":{"counts"'), *log[1:]],
            "no such Site": [log[0].replace("site:z2#1", "site:z2#2"), *log[1:]],
            "its first line too": log[1:], "a line is missing": log[:3] + log[4:], "one line twice": [*log[:3], *log[2:]],
            "half a line": [*log[:-1], log[-1][:-9]],
            "not to the end": log[:next(n for n, line in enumerate(log) if " WORK_ORDER.COMPLETED " in line)],
            "a later intent is missing": [line.replace(" RUN.INTENT ", " RUN.OTHER ") for line in log],
            "an intent of the load": added(log, re.sub('"unit":"[^"]*', '"unit":"' + old.cycle_id, log[later])),
        }.get(change, log)
        if change == "another refusal":
            other = [{**message, "answer": "handler_load_seq_not_rising"}]
    gone = {"no session start": "BATCH.ACCEPTED", "no intents": "RUN.INTENT", "no Sites in the session": "SITE.ACCEPTED"}.get(change)
    log = [line for line in log if f" {gone} " not in line]
    if change == "cut before the order ended":
        log = log[:next(n for n, line in enumerate(log) if " WORK_ORDER.COMPLETED " in line)]
    for name, part in (("1.log", log[:9]), ("2.log", log[9:])) if change != "no Manager log" else ():
        (logs / name).write_text("".join(part))
    done = Counter((r["ppu_alias"], r["site_id"], a["job_id"]) for r in factory.judge()[2] for a in r["attempts"])
    monkeypatch.setattr(checks, "ppu_jobs", lambda *_: done + Counter({("z2", 1, "job-x"): change == "a Job at a PPU"}))
    events = [{"t": 0, "kind": "order", "order": 0, "id": "WO-1"}, *read_lines(folder / "events.jsonl"), message, *other,
              {"t": 3, "kind": "ended", "order": 0, "state": "COMPLETED"}]
    for name, content in (("ics-1.jsonl", [lost, {**lost, "to": "BY_HAND" if change == "not returned" else "RETURNED"}, *book]),
                          ("events.jsonl", events), ("scenario.json", [PLAN]), ("run.json", [{
                              "controller": shop.url, "orders": [[{"ppu_alias": "z2"}]], "run": "r", "simulator": "0",
                              "transport": "rest", "plan_sha256": "", "mock_ppus": ["z2"], "contract": "1"}])):
        (folder / name).write_text("".join(json.dumps(line) + "\n" for line in content))
    result = checks.report(folder, None if change == "no PPU log" else tmp_path / "logs")
    assert result["verdict"] == {True: "PASS", False: "FAIL", None: "NOT VERIFIED"}[passes], result["broken"]
    assert any(rule.startswith("K8 refusal nobody expects") for rule in result["broken"]) is (passes is False)
    # What is not proved is named, once, and never together with a proof.
    named = [text for text in result["not_proved"] if old.cycle_id in text]
    assert len(result["not_proved"]) == len(named) == (passes is None or change == "another refusal")
