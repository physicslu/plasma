"""#1918: one lost answer to a renewal is not a lost Reservation. Host-only fakes."""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from plasma_manager import programming_batch
from plasma_manager.client import PPUHTTPError, PPUTransportError

from .test_programming_batch_lanes import WAIT, Harness
from .test_programming_batch_targets import one

SPEED = 100  # 30 s between renewals become 0.3 s, the PPU's 90 s become 0.9 s


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    names = {name: getattr(time, name) for name in dir(time) if not name.startswith("__")}
    monkeypatch.setattr(programming_batch, "time", SimpleNamespace(
        **{**names, "monotonic": lambda: time.monotonic() * SPEED}))


class Renewals:
    """What one PPU answers to each renewal; its Reservation names the real limit."""

    def __init__(self, h, alias="z2", answer=lambda number: None, ttl_s=90):
        client = h.workflow.gateway_client_factory(h.workflow.registry.record_by_alias(alias).endpoint, 1)
        real, self.asked = client.relay, []

        def relay(method, path, **kwargs):
            if path != "/api/resource-reservations":
                return real(method, path, **kwargs)
            action = json.loads(kwargs["body"])["action"]
            if action == "check":
                self.asked.append(time.monotonic())
                special = answer(len(self.asked))
                if special is not None:
                    return special
            status, headers, raw = real(method, path, **kwargs)
            body = json.loads(raw)
            if ttl_s is not None and action == "acquire" and status == 200:
                body["reservation"]["ttl_s"] = ttl_s
            return status, headers, json.dumps(body).encode()

        client.relay = relay

    def wait(self, count):
        end = time.monotonic() + WAIT
        while len(self.asked) < count:
            assert time.monotonic() < end, f"only {len(self.asked)} renewals"
            time.sleep(.002)


def lost():
    raise PPUTransportError("timed out")


def running(h, *aliases):
    """Site 1 fails its first attempt, so that the Batch must dispatch again."""
    for alias in aliases or ("z2",):
        h.gateways[alias].finals[1] = "failed"
    h.workflow.request_timeout_s = 2.0
    h.start([one(alias, 1, 2) for alias in aliases or ("z2",)], retry_limit=1)
    for alias in aliases or ("z2",):
        assert h.gateways[alias].submitted[1].wait(WAIT) and h.gateways[alias].submitted[2].wait(WAIT)


def blocks_of(h):
    return next(iter(h.batches._reservation_blocks.values()))


def finish(h, *aliases):
    for alias in aliases or ("z2",):
        h.gateways[alias].finals[1] = "success"
    return h.finish()


@pytest.mark.parametrize("count", [1, 3])
def test_lost_answers_inside_the_limit_do_not_stop_the_ppu(tmp_path, count):
    h = Harness(tmp_path, (1, 2))
    renewals = Renewals(h, answer=lambda number: lost() if number <= count else None)
    running(h)
    renewals.wait(count + 2)
    gaps = [(b - a) * SPEED for a, b in zip(renewals.asked, renewals.asked[1:])]
    assert all(4 < gap < 25 for gap in gaps[:count]) and gaps[count] > 25, gaps
    batch = finish(h)
    assert batch["outcome"] == "PASS"
    assert [len(unit["attempts"]) for unit in batch["units"]] == [2, 1]
    assert len(h.gateways["z2"].posts) == 3  # the retry; nothing was sent twice


def test_no_answer_until_the_ppus_limit_stops_it(tmp_path):
    h = Harness(tmp_path, (1, 2))
    renewals = Renewals(h, answer=lambda number: lost())
    begun = time.monotonic()
    running(h)
    end = time.monotonic() + WAIT
    while not blocks_of(h):
        assert time.monotonic() < end
        time.sleep(.002)
    assert 60 < (time.monotonic() - begun) * SPEED
    # The last request still ended inside the 90 s of the PPU.
    assert (renewals.asked[-1] - begun) * SPEED < 90 and len(renewals.asked) > 5
    asked = len(renewals.asked)
    batch = finish(h)
    assert len(renewals.asked) == asked
    assert (batch["units"][0]["outcome"], batch["units"][0]["reason"]) == (
        "FAIL", "RESOURCE_RESERVATION_LOST")
    assert len(h.gateways["z2"].posts) == 2


def other_identity():
    return 200, {}, json.dumps({"reservation": {"state": "ACTIVE", "token": "other"}}).encode()


def malformed():
    raise PPUHTTPError("not a valid answer")


@pytest.mark.parametrize("answer", [
    lambda: (409, {}, b'{"ok": false}'), other_identity, lambda: (200, {}, b"{"), malformed,
], ids=["refused", "other_identity", "untrusted", "malformed_http"])
def test_every_real_answer_but_the_right_one_stops_it_at_once(tmp_path, answer):
    h = Harness(tmp_path, (1, 2))
    renewals = Renewals(h, answer=lambda number: answer())
    running(h)
    renewals.wait(1)
    time.sleep(.15)  # 15 s: time for two more requests
    assert len(renewals.asked) == 1
    assert blocks_of(h) == {"z2": ("TARGET_NOT_READY", "RESOURCE_RESERVATION_LOST")}
    assert finish(h)["units"][0]["reason"] == "RESOURCE_RESERVATION_LOST"


def test_a_ppu_that_names_no_limit_is_stopped_as_before(tmp_path):
    h = Harness(tmp_path, (1, 2))
    renewals = Renewals(h, answer=lambda number: lost(), ttl_s=None)
    running(h)
    renewals.wait(1)
    time.sleep(.15)
    assert len(renewals.asked) == 1
    assert finish(h)["units"][0]["reason"] == "RESOURCE_RESERVATION_LOST"


def test_a_silent_ppu_delays_no_other_ppu(tmp_path):
    h = Harness(tmp_path, (1, 2), aliases=("silent", "fine"))
    hang = threading.Event()

    def silent(number):
        hang.wait(WAIT)
        lost()

    stuck, renewals = Renewals(h, "silent", silent), Renewals(h, "fine")
    running(h, "silent", "fine")
    stuck.wait(1)
    renewals.wait(4)
    assert len(stuck.asked) == 1  # one request at a time
    gaps = [(b - a) * SPEED for a, b in zip(renewals.asked, renewals.asked[1:])]
    assert max(gaps) < 60, gaps
    # Its lanes go on too: the retry of Site 1 runs while the other PPU hangs.
    h.gateways["fine"].submitted[1].clear()
    h.gateways["fine"].finals[1] = "success"
    h.gateways["fine"].release[1].set()
    assert h.gateways["fine"].submitted[1].wait(WAIT)
    hang.set()
    batch = finish(h, "silent", "fine")
    assert {u["outcome"] for u in batch["units"] if u["ppu_alias"] == "fine"} == {"PASS"}
