"""Host-only: the Automation Handler handshake on the Batch coordinator (AF-03).

Real workflow, coordinator and production log; the PPUs and the Handler are
fakes, so nothing here is a device result. ``Line`` is the machine: it knows
which IC is in which socket and learns everything else from the Work Order.
"""
from __future__ import annotations

import json
import random
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from plasma_manager import production_log as pl
from plasma_manager.machine_auth import Machine
from plasma_manager.programming import ProgrammingError
from plasma_manager.programming_batch import PPU_CLASS_MOCK, PPU_CLASS_PHYSICAL

from .event_log_fixture import crash_after, lines
from .test_machine_auth import Rig, code
from .test_programming_batch_targets import FULL, one
from .test_work_orders import CLOSE, STOP, Shop as OrderShop
from .test_bundle_programming_workflow import FakeGateway

READY, UNLOADED = "PresentationReady", "UnloadAcknowledged"


def machine(name="handler", sites=range(1, 9), aliases=("z2", "a", "b"), operations=FULL):
    return Machine(name, {alias: frozenset(sites) for alias in aliases},
                   frozenset({"submit"}), frozenset(operations))


HANDLER = machine()


class Shop(OrderShop):
    """The Work Order shop with Mock PPUs that answer ``/api/node``. The lanes
    call ``turn`` whenever they wait, so the machine needs no thread."""

    def __init__(self, path, aliases=("z2",), sites=(1, 2)):
        path.mkdir(exist_ok=True)
        super().__init__(path, aliases, sites)
        self.sealed, self.dark, self.turn = set(), set(), lambda: None
        self.mock()
        for alias, gateway in self.gateways.items():
            relay = gateway.relay

            def node(method, path, *, alias=alias, relay=relay, gateway=gateway, **kwargs):
                if path != "/api/node":
                    return relay(method, path, **kwargs)
                if alias in self.dark:
                    raise TimeoutError("PPU does not answer")
                # The Sites and the Reservation, without the Jobs of /api/status.
                status, headers, raw = FakeGateway.relay(gateway, method, "/api/status", **kwargs)
                payload, held = json.loads(raw), gateway.resource_reservation
                if held is not None:
                    payload["ppu"]["resource_reservation"] = {
                        k: v for k, v in held.items() if k != "token"}
                payload["ppu"].update(operation_state="BUSY", sealed_sites={
                    str(site): "SEALED" for a, site in self.sealed if a == alias})
                return status, headers, json.dumps(payload).encode()

            gateway.relay = node
            self.workflow.gateway_client_factory(
                self.workflow.registry.record_by_alias(alias).endpoint, 1).relay = node

    def mock(self, kind=PPU_CLASS_MOCK):
        self.workflow.ppu_class = lambda _alias: kind
        # The fixture's one Programming Route serves the Mock class here.
        routes = type(self.workflow).routes_for
        self.workflow.routes_for = lambda *, mock: routes(self.workflow, mock=False)
        turns = iter(range(8_000))

        def wait(_seconds):
            next(turns)                     # a session that never ends fails the test
            time.sleep(.001)                # the Jobs run in threads of their own
            self.turn()

        self.batches.sleep = wait
        self.batches.monotonic = lambda now=[0.0]: now.__setitem__(0, now[0] + .01) or now[0]

    def restart(self, path=None):
        super().restart(path)
        self.mock()
        return self

    def order(self, target, **changes):
        return super().order(target, **{"handler": "handler", **changes})

    def session(self, alias="z2", sites=None, order_id="WO-1", revision=1, **extra):
        """Runs until every lane has ended (or is held back by ``hold``)."""
        request = self.request([one(alias, *(sites or self.sites))], seq=1, **extra)
        request["work_order"] = {"work_order_id": order_id, "revision": revision}
        batch_id = self.batches.start_batch(request)["batch"]["batch_id"]
        return self.batches.status_batch(batch_id)["batch"]

    def stop(self):
        for batch in list(self.batches._batches.values()):
            if batch["outcome"] is None:
                self.batches.request_stop_batch(batch["batch_id"], STOP)

    def site(self, number=1, alias="z2", order_id="WO-1"):
        return next(s for s in self.view(order_id)["sites"]
                    if (s["ppu_alias"], s["site_id"]) == (alias, number))

    def send(self, event, site, caller=HANDLER, order_id="WO-1", **changes):
        return self.batches.handler_event(order_id, {
            "event": event, "ppu_alias": site["ppu_alias"], "site_id": site["site_id"],
            "cycle_id": site["cycle_id"],
            **({"load_seq": site["load_seq"] + 1} if event == READY else {}), **changes}, caller)

    def clear(self, site, caller=None, **changes):
        return self.batches.clear_site("WO-1", {
            "clear": "SITE_CLEARED", "reason": "IC removed by hand", "ppu_alias": site["ppu_alias"],
            "site_id": site["site_id"], "cycle_id": site["cycle_id"], **changes}, caller)


class Line:
    """A truthful Handler. ``placed`` and ``bins`` are its own account."""

    def __init__(self, shop, supply=10**6, slow=lambda key: 0, noise=None):
        self.shop, self.supply, self.slow, self.noise = shop, supply, slow, noise
        self.socket, self.bins, self.wait, self.sent, self.seen = {}, [], {}, [], []
        self.lock = threading.Lock()
        shop.turn = self.turn

    def post(self, event, site):
        self.sent.append((event, dict(site)))
        try:
            return self.shop.send(event, site)
        except ProgrammingError as exc:
            return exc.code

    def turn(self):
        with self.lock:
            view = self.shop.view()
            for site in view.get("sites", ()):
                self.step((site["ppu_alias"], site["site_id"]), site)
            self.seen.append(view)

    def step(self, key, site):
        if self.noise is not None and self.sent and self.noise.random() < .3:
            old = self.noise.choice(self.sent)          # late, repeated, reordered
            try:
                self.shop.send(old[0], old[1])
            except ProgrammingError:
                pass
        self.wait[key] = self.wait.get(key, self.slow(key)) - 1
        if self.wait[key] >= 0:
            return
        if site["state"] == "EMPTY" and site["session"] and self.supply:
            if key not in self.socket:
                self.supply -= 1
                self.socket[key] = f"IC-{self.supply}"
            if self.post(READY, site) == "handler_session_not_open":
                self.socket.pop(key)            # refused: PLASMA never had this IC
                self.supply += 1
        elif site["state"] == "UNLOAD":
            assert site["site_released"] and site["unload_permitted"]
            if key in self.socket:
                self.bins.append((self.socket.pop(key), site["result"], site["cycle_id"]))
            self.post(UNLOADED, site)
        else:
            return
        self.wait.pop(key)

    def made(self, result):
        return sum(r == result for _, r, _ in self.bins)


def refusal(call, *args, **kwargs):
    with pytest.raises(ProgrammingError) as caught:
        call(*args, **kwargs)
    return caught.value.status, caught.value.code


def jobs(shop):
    """What the PPUs were given: (Batch, Site, final), a refused Job left out."""
    return [item for gateway in shop.gateways.values() for item in gateway.did
            if item[2] != "denied"]


def intents(shop):
    return [r["data"]["reservation"] for r in lines(shop.path) if r["event"] == "RUN.INTENT"]


@pytest.fixture
def shop(tmp_path):
    return Shop(tmp_path)


# --------------------------------------------------------------- the normal line
@pytest.mark.parametrize("sites, target", [((1,), 3), ((1, 2), 5), (tuple(range(1, 9)), 20)])
def test_a_line_makes_exactly_its_order(tmp_path, sites, target):
    shop = Shop(tmp_path, sites=sites)
    shop.order(target)
    line = Line(shop)
    batch = shop.session()
    view = shop.view()
    assert (view["state"], view["counts"]["pass"], len(jobs(shop))) == ("COMPLETED", target, target)
    assert line.made("PASS") == target and not line.socket and "sites" not in view
    assert len({c for _, _, c in line.bins}) == len(line.bins)     # one number for each IC
    assert batch["outcome"] in ("PASS", "PARTIAL")
    units = [r["unit"] for r in intents(shop)]
    assert len(units) == len(set(units)) == target
    assert {r["load_seq"] for r in intents(shop)} <= set(range(1, target + 2))


def test_the_seven_events_in_order(shop):
    shop.order(1, targets=[one("z2", 1)])
    states = []

    def turn():
        site = shop.site()
        if not states or states[-1] != site["state"]:
            states.append(site["state"])
        if site["state"] == "EMPTY" and site["session"]:
            states.append(shop.send(READY, site)["site"]["state"])
        elif site["state"] == "UNLOAD":
            assert (site["result"], site["proof"]) == ("PASS", "TERMINAL_SAFE_OFF_VERIFIED")
            assert site["site_released"] and site["electrical_safe_to_unload"] is False
            assert shop.view()["state"] == "OPEN"                  # the IC is still inside
            shop.send(UNLOADED, site)

    relay = shop.workflow.gateway_client_factory(
        shop.workflow.registry.record_by_alias("z2").endpoint, 1)
    inner = relay.relay

    def spy(method, path, **kwargs):
        if path == "/api/jobs" or path == "/api/node":
            states.append(shop.site()["state"])
        return inner(method, path, **kwargs)

    relay.relay = spy
    shop.turn = turn
    shop.session(sites=(1,))
    states = [s for s in states if s != "GRANTED"]                 # short: may be missed
    assert [s for i, s in enumerate(states) if i == 0 or states[i - 1] != s][:5] == [
        "EMPTY", "LOADED", "RUNNING", "TERMINAL", "UNLOAD"]
    assert shop.view()["state"] == "COMPLETED"


def test_a_slow_site_holds_nobody_back(tmp_path):
    shop = Shop(tmp_path, sites=(1, 2, 3, 4))
    shop.order(40)
    line = Line(shop, slow=lambda key: 400 if key[1] == 1 else 0)
    shop.session()
    done = [site for _, site, _ in jobs(shop)]
    assert len(done) == 40 and done.count(1) <= 4 < min(done.count(s) for s in (2, 3, 4))
    assert line.made("PASS") == 40


def test_a_site_that_is_never_loaded_or_unloaded_holds_nobody_back(tmp_path):
    shop = Shop(tmp_path, sites=(1, 2, 3))
    shop.order(12)
    line, step = Line(shop), Line.step
    line.step = lambda key, site: None if key[1] == 1 or (
        key[1] == 2 and site["state"] == "UNLOAD") else step(line, key, site)
    turn, count = line.turn, [0]

    def limited():
        turn()
        count[0] += 1
        if shop.view()["counts"]["pass"] == 12 and count[0] > 100:
            view = shop.site(2)
            if view["state"] == "UNLOAD":
                assert shop.view()["state"] == "OPEN"
                shop.send(UNLOADED, view)

    shop.turn = limited
    shop.session()
    done = [site for _, site, _ in jobs(shop)]
    assert (done.count(1), done.count(2), done.count(3)) == (0, 1, 11)
    assert shop.view()["state"] == "COMPLETED"


# ---------------------------------------------------- repeated, late, reordered
def drive(shop, until, number=1):
    """A line for one Site that stops acting once ``until(site)`` holds; what
    follows runs inside that moment, then the session is stopped."""
    line, hit = Line(shop), []
    turn = line.turn

    def limited():
        if not hit and until(shop.site(number)):
            hit.append(shop.site(number))
            limited.then(hit[0])
            line.supply = 0
            shop.stop()
        turn()

    limited.then = lambda site: None
    shop.turn = limited
    return line, limited


def test_a_message_sent_twice_changes_nothing(shop):
    shop.order(5, targets=[one("z2", 1)])
    line, limited = drive(shop, lambda site: site["state"] == "EMPTY" and site["session"])

    def then(site):
        first = shop.send(READY, site)
        again = shop.send(READY, site)
        assert (first["duplicate"], again["duplicate"]) == (False, True)
        assert refusal(shop.send, READY, site, load_seq=9) == (409, "handler_event_stale")
        line.socket["z2", 1] = "IC"

    limited.then = then
    shop.session(sites=(1,))
    assert len(jobs(shop)) <= 1 and not line.socket
    # The unloading of the last load, reported again after everything ended.
    event, site = line.sent[-1]
    assert event == UNLOADED and shop.send(UNLOADED, site)["duplicate"] is True
    assert refusal(shop.send, READY, site) == (409, "handler_event_stale")


def test_an_old_load_number_is_refused(shop):
    shop.order(5, targets=[one("z2", 1)])
    line, limited = drive(shop, lambda site: site["state"] == "EMPTY" and site["session"]
                          and site["load_seq"] == 2)

    def then(site):
        for number in (0, 1, 2):
            assert refusal(shop.send, READY, site, load_seq=number) == (
                409, "handler_load_seq_not_rising")

    limited.then = then
    shop.session(sites=(1,))
    assert shop.view()["counts"]["pass"] == 2


def test_no_load_is_taken_once_a_lane_has_decided_to_end(shop, monkeypatch):
    """Otherwise its IC would sit there without a session."""
    shop.order(1, targets=[one("z2", 1)])
    answers = []
    Line(shop)
    conclude = type(shop.batches)._conclude

    def late(unit, outcome, reason):                       # between the lane and its record
        site = shop.site()
        answers.append((shop.view()["state"], site["state"], *refusal(shop.send, READY, site)))
        return conclude(unit, outcome, reason)

    monkeypatch.setattr(shop.batches, "_conclude", late)
    shop.session(sites=(1,))
    assert answers == [("OPEN", "EMPTY", 409, "handler_session_not_open")]
    assert shop.view()["state"] == "COMPLETED" and len(jobs(shop)) == 1


def test_a_held_site_is_not_cleared_under_its_lane(shop, monkeypatch):
    """The lane would go on with the next load after a missing SAFE_OFF."""
    shop.order(3, targets=[one("z2", 1)], max_makeup=2)
    shop.gateways["z2"].script = {1: ["unsafe"]}
    Line(shop)
    answers, release = [], shop.batches._release_attempt_runs

    def early(batch, attempts):                            # settled; the lane has not looked yet
        if shop.site()["state"] == "HELD" and batch["outcome"] is None and attempts:
            answers.append(refusal(shop.clear, shop.site()))
        return release(batch, attempts)

    monkeypatch.setattr(shop.batches, "_release_attempt_runs", early)
    shop.session(sites=(1,))
    assert answers == [(409, "site_not_clearable")] and len(jobs(shop)) == 1
    assert shop.clear(shop.site())["site"]["state"] == "EMPTY"


def test_a_site_in_use_cannot_be_cleared_and_a_clearing_is_durable(shop, monkeypatch):
    shop.order(5, targets=[one("z2", 1)])
    line, seen, synced, append = Line(shop), set(), [], pl.ProductionLog.append
    send, step = line.post, Line.step

    def spy(log, events, *, barrier=False):
        synced.extend((e["event"], barrier) for e in events)
        return append(log, events, barrier=barrier)

    monkeypatch.setattr(pl.ProductionLog, "append", spy)

    def post(event, site):
        answer = send(event, site)
        if event == READY:
            assert shop.site()["state"] == "LOADED"
            assert refusal(shop.clear, site) == (409, "handler_event_stale")
            seen.add("LOADED")
        return answer

    def steps(key, site):
        if site["state"] == "EMPTY":
            assert refusal(shop.clear, site) == (409, "handler_event_stale")
            seen.add("EMPTY")
        if site["state"] in ("TERMINAL", "UNLOAD") and "TERMINAL" not in seen:
            seen.add("TERMINAL")                           # a person was faster
            assert shop.clear(site)["site"]["state"] == "EMPTY"
            line.socket.pop(key)
            return
        step(line, key, site)

    line.post, line.step = post, steps
    shop.session(sites=(1,))
    assert seen == {"EMPTY", "LOADED", "TERMINAL"}
    assert ("WORK_ORDER.SITE_CLEARED", True) in synced
    assert ("WORK_ORDER.SITE_CLEARED", False) not in synced
    assert shop.view()["counts"]["pass"] == len(jobs(shop)) == 5


@pytest.mark.parametrize("state", ["LOADED", "TERMINAL"])
def test_unloading_is_refused_until_the_site_is_released(shop, state):
    shop.order(5, targets=[one("z2", 1)])
    if state == "TERMINAL":
        shop.sealed.add(("z2", 1))              # its result is there, its release is not
    line, limited = drive(shop, lambda site: site["state"] == state)
    if state == "LOADED":
        send = line.post

        def post(event, site):
            answer = send(event, site)
            if event == READY:
                assert refusal(shop.send, UNLOADED, site) == (409, "handler_unload_not_permitted")
            return answer

        line.post = post

    def then(site):
        assert not site["site_released"] and not site["unload_permitted"]
        for _ in range(2):
            assert refusal(shop.send, UNLOADED, site) == (409, "handler_unload_not_permitted")
        assert shop.site()["alarm"] == "UNLOAD_REPORTED_WITHOUT_RELEASE"
        assert refusal(shop.send, READY, site) == (409, "handler_event_stale")
        shop.sealed.clear()

    limited.then = then
    shop.session(sites=(1,))
    alarms = [r for r in lines(shop.path) if r["event"] == "WORK_ORDER.HANDLER_ALARM"]
    assert alarms and len(jobs(shop)) <= (1 if state == "TERMINAL" else 5)


@pytest.mark.parametrize("seed", range(16))
def test_random_noise_never_makes_an_extra_job(tmp_path, seed):
    rnd = random.Random(seed)
    shop = Shop(tmp_path, sites=tuple(range(1, rnd.choice((2, 3, 5)))))
    target, makeup = rnd.randint(2, 12), rnd.choice((0, 3))
    shop.order(target, max_makeup=makeup)
    shop.gateways["z2"].script = {site: rnd.choices(
        ("success", "failed", "denied"), (10, 2, 1), k=40) for site in shop.sites}
    line = Line(shop, noise=rnd, slow=lambda key: rnd.randint(0, 6))
    shop.session()
    view, truth = shop.view(), [final for _, _, final in jobs(shop)]
    good = truth.count("success")
    assert (view["counts"]["pass"], view["counts"]["fail"]) == (good, len(truth) - good)
    assert good <= target and len(truth) <= target + makeup and not line.socket
    assert (line.made("PASS"), line.made("FAIL")) == (good, len(truth) - good)
    assert view["status"] in ("COMPLETED", "SHORTAGE")
    for seen in line.seen:
        assert seen["counts"]["pass"] + seen["running"] <= target
    units = [r["unit"] for r in intents(shop)]
    assert len(units) == len(set(units))


# ------------------------------------------------------------- failure and UNKNOWN
def test_unknown_is_held_until_the_owner_acts_and_the_other_site_goes_on(shop):
    shop.order(6, max_makeup=2)
    shop.gateways["z2"].script = {1: ["success", "lost", "success"], 2: ["success"]}
    line, step = Line(shop), Line.step
    # Site 2 is loaded once Site 1 is held, so that they never share a command.
    line.step = lambda key, site: None if key[1] == 2 and shop.site(1)["state"] != "HELD" else (
        step(line, key, site))
    batch = shop.session()
    held = shop.site(1)
    assert (held["state"], held["result"], held["unload_permitted"]) == (
        "HELD", "OUTCOME_UNKNOWN", False)
    assert batch["outcome"] == "OUTCOME_UNKNOWN" and shop.site(2)["state"] == "EMPTY"
    assert shop.view()["unknown_unresolved"] == 1
    # Not by the machine, not before the acknowledgement, not with another number.
    assert refusal(shop.send, UNLOADED, held) == (409, "handler_unload_not_permitted")
    assert refusal(shop.clear, held, caller=HANDLER) == (404, "work_order_not_found")
    assert refusal(shop.clear, held) == (409, "site_not_clearable")
    before = shop.view()["counts"]
    # The healthy Site goes on in a new session.
    turn = line.turn

    def until_the_last_place():             # it belongs to the UNKNOWN for now
        if shop.view()["counts"]["pass"] == 5:
            shop.stop()
        turn()

    shop.turn = until_the_last_place
    shop.session(sites=(2,))
    shop.turn = turn
    line.step = lambda key, site: step(line, key, site)
    assert shop.view()["counts"]["pass"] == 5 and shop.site(1) == {
        **held, "alarm": "UNLOAD_REPORTED_WITHOUT_RELEASE"}
    shop.acknowledge(batch)
    assert shop.site(1)["state"] == "HELD"             # an acknowledgement empties nothing
    assert refusal(shop.clear, held, cycle_id="0" * 32) == (409, "handler_event_stale")
    assert refusal(shop.clear, held, reason="") == (400, "invalid_request")
    counted = shop.view()["counts"]
    assert shop.clear(held)["duplicate"] is False and shop.clear(held)["duplicate"] is True
    assert shop.view()["counts"] == counted and counted["unknown"] == before["unknown"] == 1
    line.socket.pop(("z2", 1))
    shop.session()
    assert (shop.view()["state"], shop.view()["counts"]["pass"]) == ("COMPLETED", 6)
    record = next(r["data"]["record"] for r in lines(shop.path)
                  if r["event"] == "WORK_ORDER.SITE_CLEARED")
    assert {k: record[k] for k in ("state", "result", "cycle_id", "clear_reason", "actor")} == {
        "state": "HELD", "result": "OUTCOME_UNKNOWN", "cycle_id": held["cycle_id"],
        "clear_reason": "IC removed by hand", "actor": "owner"}


def test_a_load_waits_for_a_place_an_unknown_still_holds(shop):
    shop.order(2, max_makeup=2)
    shop.gateways["z2"].script = {1: ["lost"], 2: ["success"]}
    line, step, waited = Line(shop), Line.step, []
    line.step = lambda key, site: None if key[1] == 2 and shop.site(1)["state"] != "HELD" else (
        step(line, key, site))
    lost = shop.session()
    turn = line.turn

    def slow_owner():
        if shop.view()["counts"]["pass"] == 1 and shop.site(2)["state"] == "LOADED":
            waited.append(len(jobs(shop)))
            if len(waited) == 100:
                shop.acknowledge(lost)
        turn()

    shop.turn = slow_owner
    shop.session(sites=(2,))
    assert set(waited) == {2} and line.made("PASS") == 2       # no Job while it waited
    assert shop.view()["state"] == "OPEN"
    shop.clear(shop.site(1))
    assert shop.view()["state"] == "COMPLETED"


def test_a_result_without_safe_off_is_held(shop):
    shop.order(6, max_makeup=2)
    shop.gateways["z2"].script = {1: ["unsafe"], 2: ["success"]}
    line = Line(shop)
    shop.session()
    held = shop.site(1)
    assert (held["state"], held["result"], held["proof"]) == ("HELD", "FAIL", "SAFE_OFF_NOT_VERIFIED")
    assert shop.view()["counts"]["pass"] == 6 and shop.view()["state"] == "OPEN"
    assert line.socket.keys() == {("z2", 1)}
    assert refusal(shop.batches.close_work_order, "WO-1", CLOSE) == (409, "work_order_in_use")
    shop.clear(held)
    assert shop.view()["state"] == "COMPLETED"


@pytest.mark.parametrize("doubt", ["sealed", "dark"])
def test_no_release_without_a_fresh_answer_of_the_ppu(shop, doubt):
    shop.order(2, targets=[one("z2", 1)])
    line, seen, count = Line(shop), [], [0]
    turn = line.turn
    put = (lambda: shop.sealed.add(("z2", 1))) if doubt == "sealed" else (
        lambda: shop.dark.add("z2"))
    put()

    def slow():
        site = shop.site()
        if site["state"] in ("TERMINAL", "UNLOAD"):
            seen.append(site["state"])
            count[0] += 1
            if count[0] == 50:
                shop.sealed.clear(), shop.dark.clear()
            if count[0] < 100:
                return
            if count[0] == 100:
                assert site["state"] == "UNLOAD"
                put()
            if count[0] < 100 + 400:                       # 4 s: the answer is too old now
                return
            assert site["state"] == "TERMINAL"
            shop.sealed.clear(), shop.dark.clear()
            shop.turn = turn
            return
        turn()

    shop.turn = slow
    shop.session(sites=(1,))
    assert "UNLOAD" not in seen[:49] and shop.view()["state"] == "COMPLETED"


def test_a_lost_reservation_permits_nothing(shop):
    shop.order(3, targets=[one("z2", 1)])
    line = Line(shop)
    turn = line.turn

    def lose():
        if shop.site()["state"] == "UNLOAD":
            for blocks in shop.batches._reservation_blocks.values():
                blocks["z2"] = ("TARGET_NOT_READY", "RESOURCE_RESERVATION_LOST")
            assert not shop.site()["unload_permitted"]
            shop.turn = lambda: None
            return
        turn()

    shop.turn = lose
    shop.session(sites=(1,))
    site = shop.site()
    assert (site["state"], site["result"], site["unload_permitted"]) == ("TERMINAL", "PASS", False)
    shop.turn = turn                                       # a new session, a new proof
    shop.gateways["z2"].resource_reservation = None
    shop.session(sites=(1,))
    assert shop.view()["state"] == "COMPLETED" and len(jobs(shop)) == 3


# ----------------------------------------------------------- physical PPU, repeat
def test_a_physical_ppu_takes_no_handler_order(shop):
    shop.mock(PPU_CLASS_PHYSICAL)
    assert refusal(shop.order, 5) == (409, "handler_requires_mock")
    shop.mock()
    shop.order(5)
    assert all(s["electrical_safe_to_unload"] is False and "AF-06" in s["electrical_reason"]
               for s in shop.view()["sites"])
    shop.mock(PPU_CLASS_PHYSICAL)                          # the alias became another PPU
    assert refusal(shop.session) == (409, "handler_requires_mock")
    assert not jobs(shop)


def test_there_is_no_way_around_the_handshake(shop):
    shop.order(5)
    assert refusal(shop.run) == (400, "invalid_request")   # one Batch per load, as in AF-02
    assert refusal(shop.session, repeat=3) == (400, "invalid_request")
    assert refusal(shop.batches.start_batch, shop.request(
        [one("z2", 1)], order_id="NONE")) == (404, "work_order_not_found")
    assert refusal(shop.send, READY, shop.site()) == (409, "handler_session_not_open")
    shop.stop()
    assert not jobs(shop)


def test_an_ended_order_takes_no_message(shop):
    shop.order(1, targets=[one("z2", 1)])
    line = Line(shop)
    shop.session(sites=(1,))
    event, site = line.sent[-1]
    assert event == UNLOADED and shop.send(UNLOADED, site)["duplicate"]
    shop.batches._orders.clear()                           # only its permanent record is left
    assert shop.view()["state"] == "COMPLETED"
    for call in (lambda: shop.send(UNLOADED, site), lambda: shop.clear(site)):
        assert refusal(call) == (409, "work_order_site_mismatch")


def test_a_batch_of_nobody_is_not_the_session(shop):
    """A Batch that ran before the order existed never takes its loads."""
    shop.hold = True
    request = shop.request([one("z2", 1)])
    del request["work_order"]
    shop.batches.start_batch(request)
    assert refusal(shop.order, 2, targets=[one("z2", 1)]) == (409, "programming_batch_in_progress")
    shop.release()
    shop.order(2, targets=[one("z2", 1)])
    del request["start_id"]
    request["start_id"] = shop.request(seq=1)["start_id"]
    assert refusal(shop.batches.start_batch, request) == (409, "work_order_owns_site")


def test_a_session_is_one_ppu(tmp_path):
    shop = Shop(tmp_path, ("a", "b"))
    shop.order(5)
    request = shop.request(seq=1)
    del request["work_order"]["load_seq"]
    assert refusal(shop.batches.start_batch, request) == (400, "handler_session_one_ppu")


def test_an_order_without_a_handler_is_unchanged(shop):
    view = OrderShop.order(shop, 2)
    assert "sites" not in view and "handler" not in view
    site = {"ppu_alias": "z2", "site_id": 1, "cycle_id": "0" * 32, "load_seq": 0}
    assert refusal(shop.send, READY, site) == (404, "work_order_not_found")
    assert shop.run()["outcome"] == "PASS" and shop.view()["state"] == "COMPLETED"


# ---------------------------------------------------------------- who may do what
def test_only_the_named_handler_reports_events(shop):
    shop.order(5, caller=machine("mes"))
    site = shop.site()
    for caller, answer in ((None, (403, "handler_credential_required")),
                           (machine("mes"), (403, "handler_credential_required")),
                           (machine("other"), (404, "work_order_not_found")),
                           (machine(sites=[2]), (403, "machine_scope_denied")),
                           (machine(operations=["verify"]), (403, "machine_scope_denied")),
                           (HANDLER, (409, "handler_session_not_open"))):
        assert refusal(shop.send, READY, site, caller=caller) == answer
    assert shop.batches.work_orders("WO-1", HANDLER)["work_order"]["sites"]
    assert refusal(shop.batches.close_work_order, "WO-1", CLOSE, HANDLER) == (
        404, "work_order_not_found")
    request = shop.request(seq=1)
    del request["work_order"]["load_seq"]
    request["start_id"] = shop.workflow.issue_batch_start(
        {"kind": "batch"}, HANDLER)["start"]["start_id"]
    assert refusal(shop.batches.start_batch, request, HANDLER) == (404, "work_order_not_found")
    for changes in ({"cycle_id": 1}, {"site_id": True}, {"load_seq": "1"}, {"extra": 1}):
        assert refusal(shop.send, READY, site, **changes) == (400, "invalid_request")
    assert refusal(shop.send, READY, site, site_id=7) == (409, "work_order_site_mismatch")
    assert refusal(shop.send, "SafeToUnload", site) == (400, "invalid_request")
    assert shop.site() == site


def test_a_handler_finds_the_orders_that_name_it(tmp_path):
    shop = Shop(tmp_path, aliases=("a", "b", "z2"), sites=(1,))
    shop.order(5, caller=machine("mes"), targets=[one("a", 1)])
    shop.order(5, caller=machine("mes"), targets=[one("b", 1)], work_order_id="WO-2",
               handler="other")
    shop.order(5, targets=[one("z2", 1)], work_order_id="WO-3")

    def seen(caller):
        return [o["work_order_id"] for o in shop.batches.work_orders(None, caller)["work_orders"]]

    everyone = ((HANDLER, ["WO-1", "WO-3"]), (machine("other"), ["WO-2"]),
                (machine("mes"), ["WO-1", "WO-2"]), (machine("stranger"), []))
    for _ in range(2):
        assert seen(None) == ["WO-1", "WO-2", "WO-3"]
        assert all(seen(caller) == orders for caller, orders in everyone)
        shop.restart()
    listed = shop.batches.work_orders(None, HANDLER)["work_orders"][0]
    assert listed == shop.batches.work_orders("WO-1", HANDLER)["work_order"] and listed["sites"]
    # To read is not to own: only the submitter ends an order. An ended one is not listed.
    assert refusal(shop.batches.close_work_order, "WO-1", CLOSE, HANDLER) == (
        404, "work_order_not_found")
    shop.batches.close_work_order("WO-1", CLOSE, machine("mes"))
    assert seen(HANDLER) == ["WO-3"]


def test_an_order_without_a_handler_is_listed_for_its_submitter_only(tmp_path):
    shop = OrderShop(tmp_path)
    shop.order(5, caller=machine("mes"))
    assert [len(shop.batches.work_orders(None, caller)["work_orders"])
            for caller in (None, machine("mes"), HANDLER)] == [1, 1, 0]


def test_the_routes(tmp_path):
    rig = Rig(tmp_path)
    handler = rig.issue("handler")
    path = "/api/programming/work-orders/WO-9/"
    assert code(rig.client.post(path + "handler-events", json={"event": READY},
                                headers=handler)) == (404, "work_order_not_found")
    assert code(rig.client.post(path + "handler-events", json={}, headers=handler)) == (
        400, "invalid_request")
    assert code(rig.client.post(path + "site-cleared", json={}, headers=handler)) == (
        403, "machine_action_denied")
    assert code(rig.client.post(path + "site-cleared", json={})) == (404, "work_order_not_found")
    watcher = rig.issue("watcher", actions=["observe"])
    assert code(rig.client.post(path + "handler-events", json={"event": READY},
                                headers=watcher)) == (403, "machine_action_denied")


# ------------------------------------------------------------ restart and the log
def finish(shop, line):
    """Sessions, acknowledgements and the Owner until the order has ended."""
    for _ in range(12):
        view = shop.view()
        if view["status"] in ("COMPLETED", "SHORTAGE") and not line.socket:
            return view
        for batch in list(shop.batches._batches.values()):
            shop.acknowledge(batch)
        for site in shop.view().get("sites", ()):
            if site["state"] == "HELD":
                shop.clear(site)
                line.socket.pop((site["ppu_alias"], site["site_id"]), None)
        try:
            shop.session()
        except ProgrammingError as exc:
            assert exc.code in ("work_order_quota_unavailable", "work_order_ended")
    raise AssertionError(shop.view())


@pytest.mark.parametrize("part", range(3))
@pytest.mark.parametrize("script, retry", [
    ({1: ["success"], 2: ["success"]}, 0), ({1: ["failed", "success"], 2: ["denied", "success"]}, 1),
    ({1: ["success", "lost"], 2: ["success"]}, 0), ({1: ["unsafe"], 2: ["success"]}, 0)])
def test_a_crash_after_any_line_repeats_no_load(tmp_path, script, retry, part):
    shop = Shop(tmp_path / "live")
    shop.order(3, max_makeup=6)
    shop.gateways["z2"].script = {site: list(finals) for site, finals in script.items()}
    Line(shop)
    shop.session(retry_limit=retry)
    live, all_lines = shop.path, lines(shop.path)
    start = next(i for i, r in enumerate(all_lines) if r["event"] == "WORK_ORDER.ACCEPTED")
    tested = 0
    for cut in all_lines[start + part::3]:
        copy = tmp_path / f"cut-{cut['seq']}"
        shutil.copytree(live, copy, ignore=shutil.ignore_patterns("*.lock"))
        crash_after(copy, lambda r: r["seq"] == cut["seq"])
        sent = {r["data"]["reservation"]["unit"] for r in lines(copy) if r["event"] == "RUN.INTENT"}
        for gateway in shop.gateways.values():
            gateway.did, gateway.script = [], {}
        shop.turn = lambda: None
        shop.restart(copy)
        view = shop.view()
        assert shop.restart().view() == view and not jobs(shop)
        for site in view.get("sites", ()):
            assert site["state"] in ("EMPTY", "TERMINAL", "HELD") and not site["unload_permitted"]
            assert site["state"] != "EMPTY" or site["cycle_id"] not in sent
        # The sockets as the machine finds them; then the order is finished.
        line = Line(shop)
        line.socket = {(s["ppu_alias"], s["site_id"]): "left" for s in view.get("sites", ())
                       if s["state"] != "EMPTY"}
        # What the machine had sent for a socket that is empty now arrives in the next sessions.
        old, turn = [s for s in view.get("sites", ()) if s["state"] == "EMPTY"], line.turn

        def late():
            for site in old:
                assert refusal(shop.send, READY, site) == (409, "handler_event_stale")
            turn()

        shop.turn = late
        final = finish(shop, line)
        assert not {s["cycle_id"] for s in old} & {r["unit"] for r in intents(shop)}
        assert final["counts"]["pass"] == 3 and final["state"] == "COMPLETED"
        assert view["counts"]["pass"] + len([1 for *_, f in jobs(shop) if f == "success"]) == 3
        again = [r["unit"] for r in intents(shop) if r["unit"] in sent]
        assert len(again) <= len(sent) * (retry + 1)
        tested += 1
    assert tested >= 10


def test_a_load_without_a_job_is_durable_before_it_may_leave(shop, monkeypatch):
    """Otherwise a power failure would make its number valid again."""
    shop.order(1)
    synced, append = [], pl.ProductionLog.append

    def spy(log, events, *, barrier=False):
        synced.extend((e["event"], barrier) for e in events)
        return append(log, events, barrier=barrier)

    monkeypatch.setattr(pl.ProductionLog, "append", spy)
    line = Line(shop)
    shop.session()
    withheld = [barrier for event, barrier in synced if event == "WORK_ORDER.WITHHELD"]
    assert withheld and all(withheld)              # two were loaded for one place
    assert line.made("NOT_PROCESSED") == len(withheld) and line.made("PASS") == 1
    assert [b for e, b in synced if e == "WORK_ORDER.PRESENTATION_READY"].count(True) == 0


def test_stop_unloads_everything_and_makes_nothing_more(shop):
    shop.order(50)
    line = Line(shop)
    turn = line.turn

    def stopping():
        if shop.view()["counts"]["pass"] >= 4:
            shop.stop()
        turn()

    shop.turn = stopping
    shop.session()
    view = shop.view()
    assert 4 <= view["counts"]["pass"] <= 7 and not line.socket
    assert [s["state"] for s in view["sites"]] == ["EMPTY", "EMPTY"]
    assert shop.batches.close_work_order("WO-1", CLOSE)["work_order"]["state"] == "CLOSED"


@pytest.mark.parametrize("seed", range(12))
def test_random_life_of_an_order(tmp_path, seed):
    """Two PPUs, noise, UNKNOWN, missing proof, stops and restarts, against the
    PPUs' and the machine's own account."""
    rnd = random.Random(500 + seed)
    shop = Shop(tmp_path, ("a", "b"), (1, 2))
    target, makeup = rnd.randint(4, 16), 40
    shop.order(target, max_makeup=makeup)
    line = Line(shop, noise=rnd, slow=lambda key: rnd.randint(0, 5))
    turn = line.turn
    for _ in range(40):
        for gateway in shop.gateways.values():
            gateway.script = {site: rnd.choices(
                ("success", "failed", "lost", "denied", "unsafe"), (20, 3, 1, 1, 1), k=30)
                for site in shop.sites}
        limit = [rnd.randint(5, 200)]

        def sometimes():
            limit[0] -= 1
            if limit[0] == 0:
                shop.stop()
            turn()

        shop.turn, shop.hold = sometimes, True
        for alias in shop.gateways:
            try:
                shop.session(alias)
            except ProgrammingError as exc:
                assert exc.code in ("work_order_quota_unavailable", "work_order_ended")
        shop.release()
        if rnd.random() < .4:
            shop.restart()
        truth, view = [final for *_, final in jobs(shop)], shop.view()
        assert view["counts"]["pass"] == truth.count("success") <= target
        assert view["counts"]["unknown"] == truth.count("lost")
        assert view["counts"]["fail"] == truth.count("failed") + truth.count("unsafe")
        for batch in list(shop.batches._batches.values()):
            shop.acknowledge(batch)
        for site in shop.view().get("sites", ()):
            if site["state"] == "HELD":
                shop.clear(site)
                line.socket.pop((site["ppu_alias"], site["site_id"]))
        if shop.view()["state"] == "COMPLETED":
            break
    units = [r["unit"] for r in intents(shop)]
    assert len(units) == len(set(units)) and shop.view()["state"] == "COMPLETED"
    assert line.made("PASS") == target and not line.socket


# ------------------------------------------- a new session and the numbers of its Sites
def record(shop, number=1, alias="z2"):
    return dict(shop.batches._orders["WO-1"][f"site:{alias}#{number}"])


def on_disk(shop):
    return pl.read_open_state(shop.path / pl.DIRECTORY_NAME)["work_order"]["WO-1"]


@pytest.mark.parametrize("state", ["LOADED", "TERMINAL", "HELD"])
def test_a_new_session_renames_empty_sockets_only(tmp_path, state):
    shop = Shop(tmp_path, ("a", "b"))
    shop.order(9)
    shop.batches._orders["WO-1"]["site:a#1"].update(
        state=state, load_seq=4, previous="9" * 32, result="PASS", proof="P", alarm="A")
    shop.batches._orders["WO-1"]["site:a#2"].update(load_seq=6, previous="8" * 32)
    shop.hold = True
    shop.session("b")                                      # the other PPU is at work
    sites = [("a", 1), ("a", 2), ("b", 1), ("b", 2)]
    before = [record(shop, number, alias) for alias, number in sites]
    empty = shop.site(2, "a")
    batch = shop.session("a")
    after = [record(shop, number, alias) for alias, number in sites]
    assert after[0] == before[0] and after[2:] == before[2:]
    assert after[1] == {**before[1], "cycle_id": batch["units"][1]["cycle"]["cycle_id"]} != before[1]
    # One durable group: the session and the new number, or neither.
    group = {r["event"]: r["data"].get("group") for r in lines(shop.path)[-4:]}
    assert group["BATCH.ACCEPTED"] == group["WORK_ORDER.LOAD"] is not None
    assert on_disk(shop)["site:a#2"] == after[1]
    assert shop.send(UNLOADED, empty, cycle_id="8" * 32)["duplicate"] is True
    assert refusal(shop.send, READY, empty) == (409, "handler_event_stale")


def test_a_session_that_is_not_accepted_opens_nothing(shop, monkeypatch):
    shop.order(3)
    old, append = shop.site(), pl.ProductionLog.append
    assert refusal(shop.session, revision=2) == (409, "work_order_revision_stale")
    assert shop.site() == old

    def full(log, events, **more):
        if any(e["event"] == "BATCH.ACCEPTED" for e in events):
            raise OSError("no space")
        return append(log, events, **more)

    monkeypatch.setattr(pl.ProductionLog, "append", full)
    with pytest.raises(OSError):
        shop.session()
    monkeypatch.undo()
    for site in (old, shop.site()):
        with pytest.raises(ProgrammingError):
            shop.send(READY, site)
    assert on_disk(shop)["site:z2#1"]["cycle_id"] == old["cycle_id"]
    shop.restart()
    assert refusal(shop.send, READY, shop.site()) == (409, "handler_session_not_open")
    Line(shop)
    shop.session()
    assert shop.view()["counts"]["pass"] == len(jobs(shop)) == 3
    assert old["cycle_id"] not in {r["unit"] for r in intents(shop)}


def test_messages_sessions_and_stops_at_the_same_moment(shop):
    """Real threads. A message is wholly before a session, wholly after it, or wholly before its stop."""
    shop.order(500, targets=[one("z2", 1)])
    line, barrier, taken, old_numbers = Line(shop, supply=0), threading.Barrier(3), 0, set()

    def answer(call, *args, **more):
        barrier.wait()
        try:
            return call(*args, **more)
        except ProgrammingError as exc:
            return exc.code

    with ThreadPoolExecutor(3) as pool:
        for _ in range(200):
            shop.workflow._pending_batch_starts.clear()     # of the session refused last time
            shop.hold, old = True, shop.site()
            old_numbers.add(old["cycle_id"])
            late = pool.submit(answer, shop.send, READY, old)
            two = [pool.submit(answer, shop.session, sites=(1,)) for _ in range(2)]
            assert late.result() in ("handler_session_not_open", "handler_event_stale")
            assert sorted(type(one_.result()) is dict for one_ in two) == [False, True]
            now = shop.site()
            assert (now["state"], now["cycle_id"] != old["cycle_id"]) == ("EMPTY", True)
            fresh = pool.submit(answer, shop.send, READY, now)
            stop, again = pool.submit(answer, shop.stop), pool.submit(answer, shop.send, READY, old)
            assert again.result() == "handler_event_stale" and stop.result() is None
            loaded = type(fresh.result()) is dict
            assert loaded or fresh.result() == "handler_session_not_open"
            assert shop.site()["state"] == ("LOADED" if loaded else "EMPTY")
            shop.mock()
            shop.turn = line.turn
            shop.release()
            taken += loaded
            assert shop.site()["state"] == "EMPTY"
    view = shop.view()
    assert view["counts"]["pass"] == 0 and view["counts"]["blocked"] == taken
    assert not jobs(shop) and not intents(shop)


@pytest.mark.parametrize("final, state", [("success", "EMPTY"), ("lost", "HELD")])
def test_an_ended_session_is_no_permission(shop, final, state):
    """Its Job goes on to its own end: `session` null says nothing about the socket."""
    shop.order(5, targets=[one("z2", 1)])
    shop.gateways["z2"].script = {1: [final]}
    line, seen = Line(shop), []
    client = shop.workflow.gateway_client_factory(
        shop.workflow.registry.record_by_alias("z2").endpoint, 1)
    relay = client.relay

    def stopped(method, path, **kwargs):
        if path == "/api/jobs" and not seen:        # its intent is durable, its answer is not here
            running = shop.site()
            shop.stop()
            seen.append(shop.site())
            assert refusal(shop.send, READY, running, load_seq=9) == (409, "handler_event_stale")
        return relay(method, path, **kwargs)

    client.relay = stopped
    shop.session(sites=(1,))
    assert [(s["state"], s["session"], s["unload_permitted"]) for s in seen] == [("RUNNING", None, False)]
    end, held = shop.site(), record(shop)
    assert (end["state"], len(jobs(shop)), len(intents(shop))) == (state, 1, 1)
    assert shop.gateways["z2"].resource_reservation is None or final == "lost"
    if final == "lost":
        assert (end["session"], end["unload_permitted"]) == (None, False) and line.socket
        shop.restart()
        shop.hold = True
        try:
            shop.session(sites=(1,))
        except ProgrammingError:
            pass
        assert record(shop) == held and len(jobs(shop)) == 1


@pytest.mark.parametrize("context, reason", [
    ({"receipt_storage_timeout": True}, "PPU_STORAGE_NOT_ANSWERING"),
    ({"operation_state": "DEPLOYMENT"}, "PPU_BUSY_NOT_STARTED")])
def test_an_ic_the_ppu_did_not_start_is_no_fail_and_its_site_is_held(
        tmp_path, context, reason):
    """#1918: after one PASS the PPU is busy. The refused Job has no proof of
    SAFE_OFF, so the Site waits for a person and gets no further Job."""
    shop = Shop(tmp_path, sites=(1,))
    shop.order(5)
    line, gateway = Line(shop, supply=3), shop.gateways["z2"]
    step = shop.turn

    def turn():
        if line.made("PASS") == 1:
            gateway.reject_error = {"error_code": "E4010", "error_type": "PPU_BUSY",
                                    "message": "busy", "recoverable": True, "context": context}
            gateway.reject_sites.add(1)
        step()

    shop.turn = turn
    batch = shop.session()
    unit, held, counts = batch["units"][0], shop.site(), shop.view()["counts"]
    assert [result for _, result, _ in line.bins] == ["PASS"]
    assert (held["state"], unit["reason"]) == ("HELD", "SITE_HELD")
    assert unit["attempts"][-1]["reason"] == reason
    assert "NOTHING_SUBMITTED" not in str(batch["reason"])
    assert (counts["pass"], counts["fail"], counts["blocked"]) == (1, 0, 1)
    assert len(intents(shop)) == 2 and len(gateway.posts) == 1  # not sent again
    assert refusal(shop.send, UNLOADED, held) == (409, "handler_unload_not_permitted")
    assert shop.clear(held)["ok"]
