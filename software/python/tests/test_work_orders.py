"""Host-only: Work Orders on the Manager's Batch coordinator (AF-02).

Real workflow, coordinator and production log; only the PPUs are fakes, so
nothing here is a device result. The expected numbers come from what the fake
PPUs were sent and answered, never from the Manager's own counters.
"""
from __future__ import annotations

import base64
import hashlib
import json
import random
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from plasma_manager import production_log as pl
from plasma_manager import work_orders
from plasma_manager.programming import BundleProgrammingWorkflow, ProgrammingError
from plasma_manager.programming_batch import AWAITING_CONTINUE, ProgrammingBatchCoordinator

from .event_log_fixture import crash_after, crash_history, event, lines, log_dir
from .test_acknowledged_unknown_batches import ACK
from .test_bundle_programming_workflow import ALIAS, CLOCK, ICPN, image
from .test_machine_auth import Rig, code
from .test_programming_batch_repeat import ScriptedGateway
from .test_programming_batch_targets import FULL, one, rig, with_start

SHA = hashlib.sha256(image()).hexdigest()
CLOSE = {"close": "CLOSE_WORK_ORDER"}
STOP = {"stop": "STOP_QUEUING"}


class Gateway(ScriptedGateway):
    """Remembers what each Job really did: (batch, site) -> finals."""

    def __init__(self, script, **kwargs):
        super().__init__(script, **kwargs)
        self.did, self.default = [], {}

    def relay(self, method, path, **kwargs):
        if method == "POST" and path == "/api/jobs":
            with self.job_lock:
                jobs = json.loads(kwargs["body"])["jobs"]
                finals = [self.script.setdefault(job["site_id"], ["success"])[0] for job in jobs]
                if "lost" in finals:            # one lost answer loses the whole command
                    finals = ["lost"] * len(jobs)
                self.did += [(job["execution_owner_id"], job["site_id"], final)
                             for job, final in zip(jobs, finals)]
                return super().relay(method, path, **kwargs)
        return super().relay(method, path, **kwargs)


class Shop:
    """One Manager over fake PPUs. A Batch runs inside ``run`` unless held."""

    def __init__(self, path, aliases=("z2",), sites=(1, 2)):
        self.path, self.sites, self.held, self.hold = path, sites, [], False
        self.batches, self.workflow, gateways, _ = rig(
            path, aliases=aliases, sites=sites, spawn_batch=self.spawn)
        self.gateways = {}
        for alias, base in gateways.items():
            gateway = Gateway({}, image=base.image, coordinator=base.coordinator,
                              resource_for=base.resource_for)
            base.relay = gateway.relay
            self.gateways[alias] = gateway
        self.seq, self.unused = 0, None
        self.on_pause = "stop"
        self.batches.sleep = self.operator

    def operator(self, _seconds):
        """A Site whose Job was refused untouched waits for the operator."""
        for batch in list(self.batches._batches.values()):
            for unit in batch["units"] if batch["outcome"] is None else ():
                if unit["cycle"]["state"] != AWAITING_CONTINUE:
                    continue
                if self.on_pause == "stop":
                    self.batches.request_stop_batch(batch["batch_id"], STOP)
                else:
                    self.batches.continue_site(batch["batch_id"], {
                        "ppu_alias": unit["ppu_alias"], "site_id": unit["site_id"],
                        "continue_seq": unit["cycle"]["continue_seq"]})

    def spawn(self, target):
        self.held.append(target) if self.hold else target()

    def release(self):
        held, self.held = self.held, []
        with ThreadPoolExecutor(max(1, len(held))) as pool:
            list(pool.map(lambda target: target(), held))

    def restart(self, path=None):
        """A new Manager process on the same log (or on a copy of it)."""
        w = self.workflow
        if path is None:
            self.batches.production_log = None
            w.production_log.close()
        self.path, self.held, self.unused = path or self.path, [], None
        self.workflow = BundleProgrammingWorkflow(
            coordinator=w.coordinator, registry=w.registry,
            gateway_client_factory=w.gateway_client_factory, gate=type(w.gate)(),
            request_timeout_s=w.request_timeout_s, routes_root=w.routes_root,
            journal_path=self.path / "runs.json", sleep=lambda _s: None,
            spawn=lambda target: target(), poll_interval_s=0.0, monotonic=CLOCK)
        self.batches = ProgrammingBatchCoordinator(
            self.workflow, journal_path=self.path / "batches.json",
            sleep=self.operator, spawn=self.spawn, poll_interval_s=0.0)
        for gateway in self.gateways.values():
            gateway.resource_reservation = None        # its TTL ended
        return self

    def order(self, target, *, order_id="WO-1", revision=1, caller=None, **changes):
        body = {"work_order_id": order_id, "revision": revision, "lot": "L1", "icpn": ICPN,
                "operations": FULL, "source_sha256": SHA, "target_quantity": target,
                "targets": [one(alias, *self.sites) for alias in self.gateways], **changes}
        return self.batches.submit_work_order(body, caller)["work_order"]

    def view(self, order_id="WO-1"):
        return self.batches.work_orders(order_id)["work_order"]

    def request(self, targets=None, *, order_id="WO-1", revision=1, seq=None, **extra):
        if seq is None:
            self.seq = seq = self.seq + 1
        return with_start(
            self.workflow, targets or [one(alias, *self.sites) for alias in self.gateways],
            work_order={"work_order_id": order_id, "revision": revision, "load_seq": seq}, **extra)

    def run(self, targets=None, **extra):
        if self.unused:                 # a refused Batch leaves its start unused
            extra["start_id"] = self.unused
        request = self.request(targets, **extra)
        self.unused = request["start_id"]
        batch_id = self.batches.start_batch(request)["batch"]["batch_id"]
        self.unused = None
        return self.batches.status_batch(batch_id)["batch"]

    def acknowledge(self, batch):
        for unit in batch["units"]:
            if unit["outcome"] == "OUTCOME_UNKNOWN" and not unit["attempts"][-1].get(
                    "acknowledged"):
                self.batches.acknowledge(unit["ppu_alias"], unit["attempts"][-1]["run_id"], ACK)

    def truth(self):
        """Per IC placement, from the PPUs: good, bad, lost."""
        units = {}
        for alias, gateway in self.gateways.items():
            for batch_id, site, final in gateway.did:
                if final != "denied":
                    units[batch_id, alias, site] = final
        finals = list(units.values())
        return {"pass": finals.count("success"), "unknown": finals.count("lost"),
                "fail": sum(final in ("failed", "failed_safe") for final in finals)}


def counts(view):
    return {name: view["counts"][name] for name in ("pass", "fail", "unknown")}


def refusal(call, *args, **kwargs):
    with pytest.raises(ProgrammingError) as caught:
        call(*args, **kwargs)
    return caught.value.status, caught.value.code


def outcomes(batch):
    return [(unit["outcome"], unit["reason"]) for unit in batch["units"]]


@pytest.fixture
def shop(tmp_path):
    return Shop(tmp_path)


# --------------------------------------------------------------------- the order
def test_an_order_runs_to_its_target_and_no_further(shop):
    created = shop.order(3)
    assert (created["status"], created["missing"], created["ppu_class"]) == (
        "OPEN", 3, shop.view()["ppu_class"])
    first = shop.run()
    assert [o for o, _ in outcomes(first)] == ["PASS", "PASS"]
    assert first["work_order"] == {"work_order_id": "WO-1", "revision": 1, "load_seq": 1,
                                   "lot": "L1"}
    last = shop.run()
    assert sorted(outcomes(last), key=str) == [
        ("BLOCKED", "WORK_ORDER_QUOTA_RESERVED"), ("PASS", None)]
    done = shop.view()
    assert (done["state"], counts(done), done["missing"]) == (
        "COMPLETED", {"pass": 3, "fail": 0, "unknown": 0}, 0)
    assert done["counts"]["blocked"] == 1 and done["resource_set_sha256"]
    assert shop.truth()["pass"] == 3
    assert refusal(shop.run) == (409, "work_order_ended")


def test_firmware_that_does_not_fit_uses_nothing_of_the_order(shop):
    """#2009: the order takes only a hash, so its first Batch finds the misfit."""
    broken = b"not a zip archive"
    before = shop.order(2, source_sha256=hashlib.sha256(broken).hexdigest())
    request = shop.request()
    del request["image_base64"], request["image_filename"]
    request["bundle_base64"] = base64.b64encode(broken).decode()
    for _ in range(2):                              # the very same load again
        assert refusal(shop.batches.start_batch, request) == (422, "bundle_incompatible")
    assert shop.view() == before and shop.truth()["pass"] == 0
    shop.batches.close_work_order("WO-1", CLOSE)
    shop.order(2, order_id="WO-2")
    assert shop.run(order_id="WO-2")["outcome"] == "PASS"


def test_the_same_statement_again_never_produces_again(shop):
    shop.order(1)
    assert shop.batches.submit_work_order(statement(shop, 1))["duplicate"] is True
    shop.run([one("z2", 1)])
    done = shop.view()
    for _ in range(2):
        assert shop.order(1) == done
        assert refusal(shop.order, 2) == (409, "work_order_ended")
        shop.restart()
    assert shop.truth()["pass"] == 1


def statement(shop, target, **changes):
    return {"work_order_id": "WO-1", "revision": 1, "lot": "L1", "icpn": ICPN,
            "operations": FULL, "source_sha256": SHA, "target_quantity": target,
            "targets": [one(alias, *shop.sites) for alias in shop.gateways], **changes}


@pytest.mark.parametrize("changes", [
    {"work_order_id": "../x"}, {"work_order_id": "a b"}, {"work_order_id": 7},
    {"revision": 0}, {"revision": True}, {"lot": ""}, {"lot": "a\nb"}, {"lot": " a"},
    {"target_quantity": 0}, {"target_quantity": 1.0}, {"target_quantity": 10_000_001},
    {"max_makeup": -1}, {"operations": ["program"]}, {"operations": ["verify"]},
    {"operations": ["verify", "program"]}, {"operations": None}, {"source_sha256": "A" * 64},
    {"source_sha256": None}, {"targets": []}, {"targets": [one("z2", 1, 1)]},
    {"profile": {}}, {"profile": "x"}, {"extra": 1}])
def test_a_malformed_order_is_refused_and_writes_nothing(shop, changes):
    before = len(lines(shop.path))
    assert refusal(shop.batches.submit_work_order, statement(shop, 5, **changes))[0] == 400
    assert len(lines(shop.path)) == before
    assert shop.batches.work_orders()["work_orders"] == []


def test_a_missing_field_or_body_is_refused(shop):
    for name in work_orders.REQUIRED:
        body = statement(shop, 5)
        del body[name]
        assert refusal(shop.batches.submit_work_order, body)[0] == 400
    for body in (None, [], "x"):
        assert refusal(shop.batches.submit_work_order, body)[0] == 400


def test_an_order_needs_a_known_ppu_ic_and_first_revision(shop):
    assert refusal(shop.order, 5, targets=[one("nobody", 1)])[0] in (404, 409)
    assert refusal(shop.order, 5, icpn="NOT-AN-IC") == (422, "programming_route_not_found")
    assert refusal(shop.order, 5, revision=2) == (404, "work_order_not_found")


# --------------------------------------------------------------- quota and makeup
@pytest.mark.parametrize("makeup, status, good", [(0, "SHORTAGE", 2), (1, "SHORTAGE", 3),
                                                  (2, "COMPLETED", 4), (5, "COMPLETED", 4)])
def test_a_failed_unit_uses_makeup(shop, makeup, status, good):
    shop.order(4, max_makeup=makeup)
    shop.gateways["z2"].script = {1: ["failed", "failed", "success"], 2: ["success"]}
    for _ in range(6):
        if shop.view()["status"] != "OPEN":
            break
        shop.run()
    view = shop.view()
    assert (view["status"], view["counts"]["pass"]) == (status, good)
    assert counts(view) == shop.truth()
    if status == "SHORTAGE":
        assert refusal(shop.run) == (409, "work_order_quota_unavailable")


def test_a_retry_is_the_same_unit_and_uses_no_makeup(shop):
    shop.order(1)
    shop.gateways["z2"].script = {1: ["failed", "success"]}
    batch = shop.run([one("z2", 1)], retry_limit=1)
    assert outcomes(batch)[0][0] == "PASS"
    view = shop.view()
    assert (view["state"], counts(view), view["counts"]["attempts"]) == (
        "COMPLETED", {"pass": 1, "fail": 0, "unknown": 0}, 2)
    intents = [r["data"]["reservation"] for r in lines(shop.path) if r["event"] == "RUN.INTENT"]
    assert len(intents) == 2 and intents[0] == intents[1]


def test_a_failed_unit_whose_retry_could_not_start_still_counts(shop, monkeypatch):
    shop.order(5, max_makeup=1)
    shop.gateways["z2"].script = {1: ["failed"]}
    start, calls = shop.workflow.start, []

    def second_refused(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            raise ProgrammingError(503, "manager_shared_control_failure", "injected")
        return start(*args, **kwargs)

    monkeypatch.setattr(shop.workflow, "start", second_refused)
    shop.run([one("z2", 1)], retry_limit=1)
    assert len(calls) == 2 and counts(shop.view()) == shop.truth() == {
        "pass": 0, "fail": 1, "unknown": 0}


@pytest.mark.parametrize("answer, passes", [("stop", 0), ("continue", 1)])
def test_a_job_refused_before_its_ic_is_touched_uses_no_quota(shop, answer, passes):
    shop.order(1)
    shop.on_pause = answer
    shop.gateways["z2"].script = {1: ["denied", "success"]}
    shop.run([one("z2", 1)])
    assert counts(shop.view()) == {"pass": passes, "fail": 0, "unknown": 0}
    if not passes:
        shop.run([one("z2", 1)])
    assert shop.view()["state"] == "COMPLETED" and shop.truth()["pass"] == 1


def test_unknown_stays_unknown_and_uses_makeup_once(shop):
    shop.order(2, max_makeup=1)
    shop.gateways["z2"].script = {1: ["lost", "success"]}
    shop.run([one("z2", 2)])
    batch = shop.run([one("z2", 1)])
    view = shop.view()
    assert counts(view) == {"pass": 1, "fail": 0, "unknown": 1}
    assert (view["status"], view["unknown_unresolved"]) == ("UNKNOWN_UNRESOLVED", 1)
    assert refusal(shop.run, [one("z2", 2)]) == (409, "work_order_quota_unavailable")
    assert refusal(shop.batches.close_work_order, "WO-1", CLOSE) == (409, "work_order_in_use")
    shop.acknowledge(batch)
    shop.acknowledge(batch)
    after = shop.view()
    assert after["counts"] == view["counts"] and after["unknown_unresolved"] == 0
    assert shop.batches.status_batch(batch["batch_id"])["batch"]["units"][0][
        "outcome"] == "OUTCOME_UNKNOWN"
    shop.restart()
    assert shop.view()["counts"] == view["counts"]
    shop.run([one("z2", 2)])
    done = shop.view()
    assert (done["state"], counts(done)) == (
        "COMPLETED", {"pass": 2, "fail": 0, "unknown": 1})


def test_an_acknowledged_unknown_without_makeup_is_a_shortage(shop):
    shop.order(1)
    shop.gateways["z2"].script = {1: ["lost"]}
    shop.acknowledge(shop.run([one("z2", 1)]))
    assert shop.view()["status"] == "SHORTAGE"
    assert refusal(shop.run) == (409, "work_order_quota_unavailable")
    assert shop.order(1, revision=2, max_makeup=1)["status"] == "OPEN"
    shop.gateways["z2"].script = {}
    shop.run([one("z2", 2)], revision=2)
    assert shop.view()["state"] == "COMPLETED"


# ----------------------------------------------------------- concurrent admission
@pytest.mark.parametrize("ppus, sites, target, makeup", [
    (8, (1,), 1, 0), (2, (1,), 1, 0), (1, tuple(range(1, 9)), 5, 0),
    (8, tuple(range(1, 9)), 9, 0), (8, tuple(range(1, 9)), 63, 1), (8, tuple(range(1, 9)), 64, 0)])
def test_concurrent_batches_never_share_the_last_unit(tmp_path, ppus, sites, target, makeup):
    shop = Shop(tmp_path, tuple(f"p{i}" for i in range(ppus)), sites)
    shop.order(target, max_makeup=makeup)
    shop.hold = True                 # all are accepted before any reserves
    for alias in shop.gateways:
        shop.run([one(alias, *sites)], seq=1)
    shop.release()
    assert shop.truth() == {"pass": target, "fail": 0, "unknown": 0}
    view = shop.view()
    assert (view["state"], counts(view)) == ("COMPLETED", shop.truth())
    assert view["counts"]["blocked"] == ppus * len(sites) - target


def test_an_order_does_not_complete_while_another_batch_runs(tmp_path):
    shop = Shop(tmp_path, ("a", "b"), (1,))
    shop.order(1)
    shop.hold = True
    shop.run([one("a", 1)])
    shop.run([one("b", 1)])
    shop.held.pop(0)()
    assert (shop.view()["state"], shop.view()["counts"]["pass"]) == ("OPEN", 1)
    shop.release()
    assert shop.view()["state"] == "COMPLETED"


@pytest.mark.parametrize("seed", range(24))
def test_random_production_never_breaks_the_quota(tmp_path, seed):
    """Random results, loads, restarts and acknowledgements against the PPUs' own account."""
    rnd = random.Random(seed)
    ppus, sites = rnd.choice(((1, 2), (2, 4), (4, 8)))
    shop = Shop(tmp_path, tuple(f"p{i}" for i in range(ppus)), tuple(range(1, sites + 1)))
    target, makeup = rnd.randint(1, 20), rnd.choice((0, 2, 8))
    shop.order(target, max_makeup=makeup)
    unknown = []
    for _ in range(40):
        for gateway in shop.gateways.values():
            gateway.script = {site: [rnd.choices(
                ("success", "failed", "lost", "denied", "failed_safe"),
                (12, 2, 1, 1, 1))[0]] for site in shop.sites}
        shop.hold = True
        for alias in shop.gateways:
            try:
                unknown.append(shop.run([one(alias, *shop.sites)],
                                        retry_limit=rnd.choice((0, 1)))["batch_id"])
            except ProgrammingError as exc:
                assert exc.code in ("work_order_quota_unavailable", "work_order_ended")
        shop.release()
        truth, view = shop.truth(), shop.view()
        assert counts(view) == truth
        assert truth["pass"] + view["unknown_unresolved"] <= target
        assert sum(truth.values()) <= target + makeup
        if rnd.random() < .3:
            shop.restart()
            assert shop.view() == view
        for batch_id in unknown:
            if rnd.random() < .5:
                shop.acknowledge(shop.batches.status_batch(batch_id)["batch"])
        if shop.view()["status"] in ("COMPLETED", "SHORTAGE"):
            break
    view = shop.view()
    assert (view["state"] == "COMPLETED") == (shop.truth()["pass"] == target)


# --------------------------------------------------------- binding and revision
@pytest.mark.parametrize("changes", [
    {"lot": "L2"}, {"source_sha256": "0" * 64}, {"operations": ["program", "verify"]},
    {"targets": [one("z2", 1)]}, {"target_finalization": "RUN_TARGET"}, {"icpn": "OTHER"},
    {"profile": {"profile_id": "p", "revision": 1}}])
def test_no_revision_changes_the_binding(shop, changes):
    shop.order(5)
    for revision in (1, 2):
        assert refusal(shop.order, 5, revision=revision, **changes) == (
            409, "work_order_conflict")
    assert shop.view()["revision"] == 1


def test_a_revision_changes_quantity_only_in_order(shop):
    shop.order(5)
    shop.run()
    assert refusal(shop.order, 6) == (409, "work_order_revision_stale")
    assert refusal(shop.order, 6, revision=3) == (409, "work_order_revision_stale")
    assert refusal(shop.order, 1, revision=2) == (409, "work_order_target_too_low")
    assert shop.order(6, revision=2, max_makeup=3)["target_quantity"] == 6
    assert refusal(shop.run) == (409, "work_order_revision_stale")
    assert shop.order(2, revision=3)["state"] == "COMPLETED"
    assert refusal(shop.order, 9, revision=4) == (409, "work_order_ended")


@pytest.mark.parametrize("changes", [
    {"image_base64": "AAAA"}, {"operations": ["program", "verify"]},
    {"target_finalization": "RUN_TARGET"}])
def test_a_batch_with_another_binding_is_refused_before_its_start(shop, changes):
    shop.order(5)
    request = shop.request(**changes)
    status, code = refusal(shop.batches.start_batch, request)
    assert status in (400, 409, 422) and not shop.gateways["z2"].did
    if status == 409:
        assert code == "work_order_binding_mismatch"
    # The start is still unused.
    good = shop.request()
    assert shop.batches.start_batch({**good, "start_id": request["start_id"]})["ok"]


def test_changed_assets_block_the_order_for_good(shop):
    shop.order(5)
    shop.run([one("z2", 1)])
    shop.batches._orders["WO-1"]["resource_set_sha256"] = "0" * 64      # another asset set
    assert outcomes(shop.run([one("z2", 2)])) == [("BLOCKED", "WORK_ORDER_ASSET_CHANGED")]
    shop.order(6, revision=2)
    assert outcomes(shop.run([one("z2", 2)], revision=2)) == [
        ("BLOCKED", "WORK_ORDER_ASSET_CHANGED")]
    assert shop.truth()["pass"] == 1


# ------------------------------------------------------------ loads and ownership
def test_a_load_is_used_once_for_each_ppu(tmp_path):
    shop = Shop(tmp_path, ("a", "b"), (1,))
    shop.order(9)
    shop.run([one("a", 1)], seq=5)
    for seq in (5, 4):
        assert refusal(shop.run, [one("a", 1)], seq=seq) == (409, "work_order_load_repeated")
    shop.run([one("b", 1)], seq=1)
    shop.restart()
    assert refusal(shop.run, [one("a", 1)], seq=5) == (409, "work_order_load_repeated")
    shop.run([one("a", 1)], seq=6)
    assert shop.truth()["pass"] == 3


@pytest.mark.parametrize("reference", [
    None, {}, "WO-1", {"work_order_id": "WO-1", "revision": 1},
    {"work_order_id": "WO-1", "revision": 1, "load_seq": 0},
    {"work_order_id": "WO-1", "revision": 1, "load_seq": True},
    {"work_order_id": ["WO-1"], "revision": 1, "load_seq": 1},
    {"work_order_id": "WO-1", "revision": 1, "load_seq": 1, "x": 1}])
def test_a_malformed_reference_never_becomes_a_standalone_batch(shop, reference):
    shop.order(5)
    assert refusal(shop.batches.start_batch, with_start(
        shop.workflow, [one("z2", 1)], work_order=reference)) == (400, "invalid_request")


@pytest.mark.parametrize("policy", [{"repeat": 2}, {"repeat": 1},
                                    {"replace_ic_before_next_cycle": True}])
def test_one_unit_per_site_per_batch(shop, policy):
    shop.order(5)
    assert refusal(shop.run, **policy) == (400, "invalid_request")


def test_a_standalone_batch_cannot_use_a_site_of_an_open_order(shop):
    shop.order(5, targets=[one("z2", 1)])
    for sites in ((1,), (1, 2)):
        assert refusal(shop.batches.start_batch, with_start(
            shop.workflow, [one("z2", *sites)])) == (409, "work_order_owns_site")
    assert refusal(shop.run, [one("z2", 2)]) == (409, "work_order_site_mismatch")
    # Another Site is free, and all are again after the end of the order.
    assert shop.batches.start_batch(with_start(shop.workflow, [one("z2", 2)]))["ok"]
    assert refusal(shop.order, 5, order_id="WO-2") == (409, "work_order_owns_site")
    assert shop.batches.close_work_order("WO-1", CLOSE)["work_order"]["state"] == "CLOSED"
    assert shop.batches.start_batch(with_start(shop.workflow, [one("z2", 1)]))["ok"]
    assert shop.order(5, order_id="WO-2")["status"] == "OPEN"


def test_no_order_takes_a_site_a_batch_still_uses(shop):
    shop.hold = True
    shop.batches.start_batch(with_start(shop.workflow, [one("z2", 1)]))
    assert refusal(shop.order, 5) == (409, "programming_batch_in_progress")
    assert shop.order(5, targets=[one("z2", 2)])["status"] == "OPEN"
    shop.release()


def test_close_needs_its_words_and_no_running_batch(shop):
    shop.order(5)
    assert refusal(shop.batches.close_work_order, "WO-1", {}) == (400, "invalid_request")
    assert refusal(shop.batches.close_work_order, "WO-9", CLOSE) == (404, "work_order_not_found")
    shop.hold = True
    shop.run()
    assert refusal(shop.batches.close_work_order, "WO-1", CLOSE) == (409, "work_order_in_use")
    shop.release()
    closed = shop.batches.close_work_order("WO-1", CLOSE)["work_order"]
    assert shop.batches.close_work_order("WO-1", CLOSE)["work_order"] == closed
    assert shop.restart().view() == closed


# ------------------------------------------------------- crash, replay, rotation
def test_the_intent_reserves_the_unit_before_the_job(shop):
    shop.order(2)
    seen = []
    relay = Gateway.relay

    def spy(gateway, method, path, **kwargs):
        if method == "POST" and path == "/api/jobs":
            log = shop.batches.production_log
            durable = (log.directory / log._file).read_bytes()[:log._durable_size]
            seen.append([json.loads(line.split(b"\t")[1])["reservation"]["unit"]
                         for line in durable.splitlines() if b" RUN.INTENT " in line])
        return relay(gateway, method, path, **kwargs)

    gateway = shop.gateways["z2"]
    shop.workflow.gateway_client_factory(  # the base client the workflow holds
        shop.workflow.registry.record_by_alias("z2").endpoint, 1).relay = (
            lambda method, path, **kwargs: spy(gateway, method, path, **kwargs))
    batch = shop.run()
    units = {unit["attempts"][0]["cycle_id"] for unit in batch["units"]}
    assert seen and set().union(*seen) == units
    kept = [r for r in lines_of_history(shop.path) if r["event"] == "RUN.INTENT"]
    assert {r["data"]["reservation"]["unit"] for r in kept} == units


def lines_of_history(path):
    directory = log_dir(path).with_name(pl.HISTORY_DIRECTORY_NAME)
    return [record for name in sorted(directory.iterdir()) if name.suffix == ".log"
            for _, _, record in pl.iter_lines(name)]


@pytest.mark.parametrize("script, retry", [
    ({1: ["success"], 2: ["success"]}, 0), ({1: ["failed"], 2: ["success"]}, 0),
    ({1: ["failed", "success"], 2: ["denied"]}, 1), ({1: ["lost"], 2: ["success"]}, 0)])
def test_a_crash_after_any_line_keeps_the_account(tmp_path, script, retry):
    """Every durable prefix of the log is restarted once."""
    shop = Shop(tmp_path / "live")
    shop.path.mkdir(exist_ok=True)
    shop.order(2, max_makeup=2)
    shop.gateways["z2"].script = {site: list(finals) for site, finals in script.items()}
    batch = shop.run(retry_limit=retry)
    live = shop.path                    # ``restart`` moves the shop to the copy
    truth, all_lines = shop.truth(), lines(live)
    start = next(i for i, r in enumerate(all_lines) if r["event"] == "WORK_ORDER.ACCEPTED")
    order_of = {u["site_id"]: u["cycle"]["last"] for u in batch["units"]}
    assert order_of
    tested = 0
    for cut in all_lines[start:]:
        copy = tmp_path / f"cut-{cut['seq']}"
        shutil.copytree(live, copy, ignore=shutil.ignore_patterns("*.lock"))
        crash_after(copy, lambda r: r["seq"] == cut["seq"])
        known = [r for r in lines(copy) if r["event"] == "RUN.INTENT"]
        sent = {r["data"]["reservation"]["unit"] for r in known}
        shop.restart(copy)
        view = shop.view()
        used = sum(counts(view).values())
        assert view["running"] == 0
        assert counts(view)["pass"] <= truth["pass"]
        # A torn end may hide an intent: such a unit is UNKNOWN, never free.
        assert used <= len(sent) or (shop.batches.production_log.tail_uncertain
                                     and used == counts(view)["unknown"])
        # Each unit whose Job may have been sent is counted or proven untouched.
        assert used >= len(sent) - sum(f[0] == "denied" for f in script.values())
        assert view["unknown_unresolved"] == counts(view)["unknown"]
        assert shop.restart().view() == view               # counted once
        tested += 1
    assert tested >= 15


@pytest.mark.parametrize("missing", [1, 30])
def test_a_torn_end_drops_result_and_count_together(shop, missing):
    shop.order(2)
    shop.run([one("z2", 1)])
    crash_after(shop.path, event("BATCH.FINISHED"))
    file = max(log_dir(shop.path).glob("*.log"))
    with open(file, "r+b") as stream:
        stream.truncate(stream.seek(0, 2) - missing)
    crash_history(log_dir(shop.path))
    shop.restart()
    assert counts(shop.view()) == {"pass": 1, "fail": 0, "unknown": 0}
    assert [r["event"] for r in lines(shop.path)].count("BATCH.FINISHED") == 1


def test_rotation_and_reclamation_keep_the_account_and_the_result(shop):
    shop.order(1, order_id="DONE", targets=[one("z2", 1)])
    shop.run([one("z2", 1)], order_id="DONE", seq=1)
    result = shop.view("DONE")
    for _ in range(4):
        shop.batches.production_log.rotate("manual")
    assert not any(r["event"] == "WORK_ORDER.COMPLETED" for r in lines(shop.path))
    shop.order(3, max_makeup=1)
    shop.gateways["z2"].script = {1: ["lost"]}
    batch = shop.run()
    view = shop.view()
    for _ in range(4):
        shop.batches.production_log.rotate("manual")
    shop.restart()
    assert shop.view() == view and shop.view("DONE") == result
    assert "DONE" not in [o["work_order_id"] for o in shop.batches.work_orders()["work_orders"]]
    # The finished order still answers, and its ID starts nothing.
    shop.batches._orders.pop("DONE", None)
    assert shop.order(1, order_id="DONE", targets=[one("z2", 1)]) == result
    shop.batches._orders.pop("DONE", None)
    assert refusal(shop.order, 9, order_id="DONE", targets=[one("z2", 1)]) == (
        409, "work_order_ended")
    shop.acknowledge(batch)
    assert shop.view()["counts"] == view["counts"]


def test_ended_orders_stay_bounded_in_memory(shop, monkeypatch):
    monkeypatch.setattr("plasma_manager.programming_batch.MAX_ENDED_ORDERS_RETAINED", 2)
    for index in range(5):
        shop.order(1, order_id=f"N{index}")
        shop.batches.close_work_order(f"N{index}", CLOSE)
    assert list(shop.batches._orders) == ["N3", "N4"]
    assert shop.view("N0")["state"] == "CLOSED" and len(shop.batches._orders) == 2


def test_a_failed_log_write_starts_no_job_and_keeps_the_doubt(shop, monkeypatch):
    shop.order(2, max_makeup=2)
    append = pl.ProductionLog.append

    def broken(log, events, **kwargs):
        if any(item["event"] == "RUN.INTENT" for item in events):
            raise OSError(28, "no space")
        return append(log, events, **kwargs)

    monkeypatch.setattr(pl.ProductionLog, "append", broken)
    shop.run()
    assert shop.gateways["z2"].did == []
    assert refusal(shop.run)[0] == 503
    monkeypatch.undo()
    shop.restart()
    # The log did not end cleanly, so the units stay UNKNOWN until acknowledged.
    batch = shop.batches.status_batch(next(iter(shop.batches._batches)))["batch"]
    assert counts(shop.view()) == {"pass": 0, "fail": 0, "unknown": 2}
    shop.acknowledge(batch)
    shop.run()
    assert shop.view()["state"] == "COMPLETED"


def test_no_order_and_no_batch_start_on_low_storage(shop, monkeypatch):
    shop.order(2)
    monkeypatch.setattr(type(shop.workflow), "storage_refusal", lambda self: "LOW")
    assert refusal(shop.order, 2, order_id="WO-2")[0] == 507
    assert refusal(shop.run)[0] == 507
    assert shop.order(2)["status"] == "OPEN"          # a repeated statement is only read


def test_an_open_order_refuses_a_new_log(shop):
    shop.order(2)
    assert "Work Order WO-1: open" in pl.open_items(log_dir(shop.path))
    shop.batches.close_work_order("WO-1", CLOSE)
    assert not any("Work Order" in item for item in pl.open_items(log_dir(shop.path)))


# ------------------------------------------------------------------ HTTP, machines
ORDERS = "/api/programming/work-orders"


def http_order(rig, headers=None, **changes):
    return rig.client.post(ORDERS, headers=headers, json={
        "work_order_id": "WO-1", "revision": 1, "lot": "L1", "icpn": ICPN, "operations": FULL,
        "source_sha256": SHA, "targets": [one(ALIAS, 2)], "target_quantity": 1, **changes})


def test_the_routes_run_one_order(tmp_path):
    rig = Rig(tmp_path)
    assert http_order(rig).json()["work_order"]["status"] == "OPEN"
    assert [o["work_order_id"] for o in rig.client.get(ORDERS).json()["work_orders"]] == ["WO-1"]
    reference = {"work_order_id": "WO-1", "revision": 1, "load_seq": 1}
    assert code(rig.submit()) == (409, "work_order_owns_site")
    assert rig.submit(work_order=reference).status_code == 202
    done = rig.client.get(f"{ORDERS}/WO-1").json()["work_order"]
    assert (done["state"], done["counts"]["pass"]) == ("COMPLETED", 1)
    assert http_order(rig).json() == {"ok": True, "duplicate": True, "work_order": done}
    assert rig.client.get(ORDERS).json()["work_orders"] == []
    assert code(rig.client.get(f"{ORDERS}/WO-2")) == (404, "work_order_not_found")
    assert code(rig.client.post(f"{ORDERS}/WO-1/close", json={})) == (400, "invalid_request")
    assert rig.client.post(f"{ORDERS}/WO-1/close", json=CLOSE).json()["work_order"] == done
    assert len(rig.gateway.posts) == 1


def test_a_machine_owns_its_order_within_its_scope(tmp_path):
    rig = Rig(tmp_path)
    a, b, reader = rig.issue("mes-a"), rig.issue("mes-b"), rig.issue("eye", actions=["observe"])
    assert code(http_order(rig, reader)) == (403, "machine_action_denied")
    assert code(http_order(rig, rig.issue("small", sites={ALIAS: [1]}))) == (
        403, "machine_scope_denied")
    assert code(http_order(rig, rig.issue("ro", operations=["verify"]))) == (
        403, "machine_scope_denied")
    assert http_order(rig, a).json()["work_order"]["submitted_by"] == "machine:mes-a"
    # Another machine learns only that the ID is taken.
    assert code(http_order(rig, b)) == (409, "work_order_conflict")
    reference = {"work_order_id": "WO-1", "revision": 1, "load_seq": 1}
    assert code(rig.submit(b, work_order=reference)) == (404, "work_order_not_found")
    assert code(rig.client.get(f"{ORDERS}/WO-1", headers=b)) == (404, "work_order_not_found")
    assert code(rig.client.post(f"{ORDERS}/WO-1/close", json=CLOSE, headers=b)) == (
        404, "work_order_not_found")
    assert rig.client.get(ORDERS, headers=b).json()["work_orders"] == []
    assert rig.client.get(f"{ORDERS}/WO-1", headers=reader).status_code == 404
    assert rig.submit(a, work_order=reference).status_code == 202
    assert rig.client.get(f"{ORDERS}/WO-1", headers=a).json()["work_order"]["state"] == "COMPLETED"
    assert rig.client.get(f"{ORDERS}/WO-1").json()["work_order"]["state"] == "COMPLETED"


# ------------------------------------------------ counting per Cycle (AF-03 PR 1)
def sessions(shop, monkeypatch):
    """Lets a test run several Cycles for an order. The product refuses that
    (``test_one_unit_per_site_per_batch``) until the Handler handshake exists.
    The operator continues a Site until its order gives no more units."""
    check = shop.batches._order_of_batch
    monkeypatch.setattr(shop.batches, "_order_of_batch", lambda body, *args: check(
        {k: v for k, v in body.items()
         if k not in ("repeat", "replace_ic_before_next_cycle")}, *args))
    seen = []

    def operator(_seconds):
        view = shop.view()
        seen.append(view)
        for batch in list(shop.batches._batches.values()):
            for unit in batch["units"] if batch["outcome"] is None else ():
                cycle = unit["cycle"]
                if cycle["state"] != AWAITING_CONTINUE or batch["stop_requested"]:
                    continue
                if "WORK_ORDER" in cycle["wait_reason"]:
                    if not view["running"]:
                        shop.batches.request_stop_batch(batch["batch_id"], STOP)
                elif cycle["continued_seq"] != cycle["continue_seq"]:
                    shop.batches.continue_site(batch["batch_id"], {
                        "ppu_alias": unit["ppu_alias"], "site_id": unit["site_id"],
                        "continue_seq": cycle["continue_seq"]})

    shop.batches.sleep = operator
    return seen


def cycle_truth(shop, retries=0):
    """Per Cycle, from the PPUs: a unit ends with its last allowed Job."""
    total = {"pass": 0, "fail": 0, "unknown": 0}
    for gateway in shop.gateways.values():
        failed = {}
        for batch_id, site, final in gateway.did:
            key = batch_id, site
            if final in ("failed", "failed_safe"):
                failed[key] = failed.get(key, 0) + 1
                if failed[key] <= retries:
                    continue
            elif final == "denied" and not failed.get(key):
                continue
            total[{"success": "pass", "lost": "unknown"}.get(final, "fail")] += 1
            failed[key] = 0
        total["fail"] += sum(map(bool, failed.values()))    # its Retry never started
    return total


def test_a_settled_unit_counts_while_its_batch_still_runs(tmp_path):
    shop = Shop(tmp_path, ("a", "b"), (1,))
    shop.order(5)
    relay, seen = shop.gateways["b"].relay, []

    def late(method, path, **kwargs):
        if method == "POST" and path == "/api/jobs":
            for _ in range(500):            # Site b starts after Site a has settled
                if shop.view()["counts"]["pass"]:
                    break
                threading.Event().wait(.01)
            seen.append(shop.view())
        return relay(method, path, **kwargs)

    shop.workflow.gateway_client_factory(
        shop.workflow.registry.record_by_alias("b").endpoint, 1).relay = late
    shop.run()
    assert [(v["counts"]["pass"], v["counts"]["attempts"], v["running"], v["state"])
            for v in seen] == [(1, 1, 1, "OPEN")]
    assert counts(shop.view()) == shop.truth() == {"pass": 2, "fail": 0, "unknown": 0}


@pytest.mark.parametrize("sites, target, repeat", [((1,), 3, 10), ((1, 2), 5, 10),
                                                   ((1, 2, 3, 4), 6, 3), ((1, 2), 6, 3)])
def test_several_cycles_never_exceed_the_target(tmp_path, monkeypatch, sites, target, repeat):
    shop = Shop(tmp_path, ("z2",), sites)
    seen = sessions(shop, monkeypatch)
    shop.order(target)
    shop.run(repeat=repeat)
    view = shop.view()
    assert counts(view) == cycle_truth(shop) == {"pass": target, "fail": 0, "unknown": 0}
    assert (view["state"], view["counts"]["attempts"]) == ("COMPLETED", target)
    assert all(v["counts"]["pass"] + v["running"] <= target for v in seen)
    assert shop.restart().view() == view


@pytest.mark.parametrize("seed", range(24))
def test_random_cycles_are_counted_once(tmp_path, monkeypatch, seed):
    rnd = random.Random(1000 + seed)
    ppus, sites = rnd.choice(((1, 2), (2, 2), (2, 4)))
    shop = Shop(tmp_path, tuple(f"p{i}" for i in range(ppus)), tuple(range(1, sites + 1)))
    target, makeup, retries = rnd.randint(3, 20), rnd.choice((0, 2, 8)), rnd.choice((0, 1))
    shop.order(target, max_makeup=makeup)
    for _ in range(12):
        seen = sessions(shop, monkeypatch)
        for gateway in shop.gateways.values():
            gateway.script = {site: rnd.choices(("success", "failed", "lost", "denied"),
                                                (20, 4, 1, 1), k=30) for site in shop.sites}
        shop.hold = True
        batches = []
        for alias in shop.gateways:
            try:
                batches.append(shop.run([one(alias, *shop.sites)], repeat=rnd.randint(1, 6),
                                        retry_limit=retries)["batch_id"])
            except ProgrammingError as exc:
                assert exc.code in ("work_order_quota_unavailable", "work_order_ended")
        shop.release()
        view, truth = shop.view(), cycle_truth(shop, retries)
        assert counts(view) == truth
        for v in seen + [view]:
            assert v["counts"]["pass"] + v["running"] + v["unknown_unresolved"] <= target
            assert sum(counts(v).values()) + v["running"] <= target + makeup
        for batch_id in batches:
            shop.acknowledge(shop.batches.status_batch(batch_id)["batch"])
        view = shop.view()
        assert shop.restart().view() == view
        if view["status"] in ("COMPLETED", "SHORTAGE"):
            break


@pytest.mark.parametrize("script", [
    {1: ["success"], 2: ["success"]}, {1: ["failed", "success"], 2: ["success"]},
    {1: ["success", "denied", "success"], 2: ["success", "lost"]}])
def test_a_crash_after_any_line_keeps_the_account_of_every_cycle(tmp_path, monkeypatch, script):
    shop = Shop(tmp_path / "live")
    shop.path.mkdir(exist_ok=True)
    sessions(shop, monkeypatch)
    shop.order(4, max_makeup=2)
    shop.gateways["z2"].script = {site: list(finals) for site, finals in script.items()}
    shop.run(repeat=3)
    live = shop.path                    # ``restart`` moves the shop to the copy
    truth, all_lines, denied = cycle_truth(shop), lines(live), sum(
        finals.count("denied") for finals in script.values())
    start = next(i for i, r in enumerate(all_lines) if r["event"] == "WORK_ORDER.ACCEPTED")
    results = {}
    for cut in all_lines[start:]:
        copy = tmp_path / f"cut-{cut['seq']}"
        shutil.copytree(live, copy, ignore=shutil.ignore_patterns("*.lock"))
        crash_after(copy, lambda r: r["seq"] == cut["seq"])
        left = lines(copy)
        sent = {r["data"]["reservation"]["unit"] for r in left if r["event"] == "RUN.INTENT"}
        view = shop.restart(copy).view()
        used = sum(counts(view).values())
        assert view["running"] == 0 and counts(view)["pass"] <= truth["pass"]
        assert len(sent) - denied <= used
        assert used <= len(sent) or shop.batches.production_log.tail_uncertain
        assert used - counts(view)["unknown"] <= len(sent)
        assert shop.restart().view() == view
        results[cut["event"]] = results.get(cut["event"], 0) + 1
    assert results["CYCLE.SETTLED"] >= 2 and results["WORK_ORDER.COUNTED"] >= 3


def test_a_cycle_whose_count_could_not_be_written_is_counted_after_the_restart(shop, monkeypatch):
    sessions(shop, monkeypatch)
    shop.order(3)
    append, settled = pl.ProductionLog.append, []

    def broken(log, events, **kwargs):
        settled.extend(e for e in events if e["event"] == "CYCLE.SETTLED")
        if len(settled) >= 2:               # the second Cycle and everything after it
            raise OSError(28, "no space")
        return append(log, events, **kwargs)

    monkeypatch.setattr(pl.ProductionLog, "append", broken)
    shop.run([one("z2", 1)], repeat=3)
    assert len(shop.gateways["z2"].did) == 2
    monkeypatch.undo()
    view = shop.restart().view()
    assert counts(view) == {"pass": 2, "fail": 0, "unknown": 0}
    assert view["counts"]["attempts"] == 2
    assert shop.restart().view() == view


def test_a_cycle_waiting_to_be_counted_holds_its_place(shop):
    """Between a recovery's settlement and the group that counts it, nobody
    else may take the last unit."""
    shop.order(1)
    shop.hold = True
    batch = shop.run([one("z2", 1)])
    unit = shop.batches._batches[batch["batch_id"]]["units"][0]
    unit["attempts"] = [{"attempt": 1, "outcome": "PASS"}]
    with shop.batches._lock:
        shop.batches._settle_cycle(
            shop.batches._batches[batch["batch_id"]], unit, "PASS", None, None, persist=False)
    assert (shop.view()["running"], shop.view()["counts"]["pass"]) == (1, 0)
