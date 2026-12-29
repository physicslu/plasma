"""Host-only: the Virtual Factory against the real Manager entry and coordinator (AF-05).

The PPUs are fakes, so nothing here is a device result. ``jobs(shop)`` is what
those PPUs were really sent; the simulator does not see it.
"""
from __future__ import annotations

import ast
import copy
import json
import sys
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "utilities/plasmactl/src"), str(ROOT / "tools/engineering/virtual-factory")]
from plasma_cli import api  # noqa: E402
from virtual_factory import __main__ as command  # noqa: E402
from virtual_factory import checks, engine, rest, scenario  # noqa: E402
from virtual_factory.handler import Handler, Journal, RuleBroken, Site, read_lines  # noqa: E402

from .test_bundle_programming_workflow import ICPN, image  # noqa: E402
from .test_handler_handshake import jobs  # noqa: E402
from .test_modbus_handler import floor  # noqa: E402,F401
from .test_programming_batch_targets import FULL, one  # noqa: E402

PLAN = {"schema": scenario.SCHEMA, "name": "t", "seed": 7, "orders": [{"target": 5}]}


class Factory:
    """One order of the simulator on the fake shop; the machine moves whenever a lane waits."""

    def __init__(self, shop, folder, target, make_up=0):
        self.shop, self.folder, self.now = shop, folder, 0.0
        folder.mkdir(exist_ok=True)
        self.events = Journal(folder / "events.jsonl")
        self.mes = rest.Mes(shop.url, "WO-1", {"ic": ICPN, "operations": FULL, "target": target, "make_up": make_up},
                            [one(alias, *shop.sites) for alias in shop.names], image(), self.events, self.clock)
        self.machine()
        shop.turn = lambda: self.hands.step()

    def clock(self):
        self.now += 6                       # longer than settle_s: nobody waits in a test
        return self.now

    def machine(self):
        self.book = Journal(self.folder / "ics.jsonl")
        self.hands = Handler(rest.RestTransport(self.shop.url, "WO-1"), self.book, self.events, clock=self.clock)

    def run(self, ticks=30):
        self.mes.submit()
        for _ in range(ticks):
            if not self.mes.tick():
                break
            self.hands.step()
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
def test_an_order_ends_exactly_at_its_target(floor, tmp_path, names, sites, target):  # noqa: F811
    factory = Factory(floor(names, sites), tmp_path / "run", target)
    view = factory.run()
    rules, facts = checks.judge(*factory.judge())
    assert view["state"] == "COMPLETED" and all(rules.values()), (rules, facts)
    assert facts["bins"]["PASS"] == target == len(jobs(factory.shop))


def test_the_ics_of_a_refused_session_come_back_after_the_target(floor, tmp_path):  # noqa: F811
    """R2: without a new session after the target this order would never end."""
    shop = floor(("b", "a"), (1, 2))
    factory = Factory(shop, tmp_path / "run", 4)
    refuse_after_loading(shop, factory.hands.step)
    seen, tick = [], factory.mes.tick

    def watched():
        more = tick()
        view = shop.view()
        if view["counts"]["pass"] == 4 and view["state"] == "OPEN" and not seen:
            seen.append({key[0] for key in factory.hands.sockets})
        return more

    factory.mes.tick = watched
    view = factory.run()
    assert seen == [{"b"}] and view["state"] == "COMPLETED"
    assert all(checks.judge(*factory.judge())[0].values()) and bins(factory)["NOT_PROCESSED"] >= 2


@pytest.mark.parametrize("after", range(1, 10))
def test_a_killed_machine_goes_on_from_its_book(floor, tmp_path, after):  # noqa: F811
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


def test_an_ic_that_plasma_never_took_leaves_after_the_wait(floor, tmp_path):  # noqa: F811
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


@pytest.mark.parametrize("make_up, state, fails", [(0, "CLOSED", 1), (3, "COMPLETED", 2)])
def test_fails_and_the_allowance(floor, tmp_path, make_up, state, fails):  # noqa: F811
    shop = floor(sites=(1,))
    shop.gateways["z2"].script = {1: ["success", "failed", "failed", "success"]}
    factory = Factory(shop, tmp_path / "run", 2, make_up)
    assert factory.run()["state"] == state
    rules, facts = checks.judge(*factory.judge())
    assert facts["bins"]["FAIL"] == fails
    assert [name for name, ok in rules.items() if not ok] == (
        [] if state == "COMPLETED" else ["K7 the order ended and no IC is left inside"])


def test_an_unknown_waits_for_a_person(floor, tmp_path):  # noqa: F811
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


def test_a_whole_run_and_its_report(floor, tmp_path, monkeypatch, capsys):  # noqa: F811
    """The command itself, two orders, and the same folder judged again and gone on with."""
    shop = floor()
    ppu = {"alias": "z2", "ppu_class": "mock", "execution_ready": True, "sites": [{"site_id": 1}, {"site_id": 2}]}
    monkeypatch.setattr(api, "manager_fleet", lambda url: {"contract_version": "1", "ppus": [ppu]})
    monkeypatch.setattr(scenario, "image", lambda plan: image())
    order = {"ppus": 1, "sites": 2, "ic": ICPN, "operations": FULL}
    (tmp_path / "s.json").write_text(json.dumps({
        **PLAN, "controller": shop.url, "orders": [{**order, "target": 3}, {**order, "target": 2}],
        "handler": {"load_s": 0, "unload_s": 0, "poll_s": .05, "settle_s": 0}, "limits": {"max_minutes": 1}}))
    token = str(tmp_path / "0.token")
    run = ["run", str(tmp_path / "s.json"), "--credential-file", token, "--out", str(tmp_path / "out")]
    assert command.main(run) == 3                           # no log of the PPUs: at best NOT VERIFIED
    result = json.loads((tmp_path / "out/report.json").read_text())
    assert result["verdict"] == "NOT VERIFIED" and not result["broken"]
    assert [(o["state"], o["counts"]["pass"]) for o in result["orders"]] == [("COMPLETED", 3), ("COMPLETED", 2)]
    made = len(jobs(shop))
    assert command.main(run) == 3 and command.main(["report", str(tmp_path / "out"), "--credential-file", token]) == 3
    assert len(jobs(shop)) == made == 5
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "server.log").write_text("a PPU that knows nothing of these Jobs\n")
    assert command.main(["report", str(tmp_path / "out"), "--credential-file", token, "--ppu-logs", str(logs)]) == 1
    assert "K3 the PPUs did these Jobs" in capsys.readouterr().out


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


@pytest.mark.parametrize("wrong", [
    {"schema": "x/2"}, {"seed": None}, {"seed": True}, {"orders": []}, {"extra": 1}, {"transport": "modbus"},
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
