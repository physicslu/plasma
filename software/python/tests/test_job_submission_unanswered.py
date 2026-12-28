"""#1918: the Job POST got no answer. The Manager never sends it again; it looks
up the same Job ID, read-only, until the Job deadline counted from that POST."""
from __future__ import annotations

import json
import shutil
from http.client import HTTPConnection
from types import SimpleNamespace

import pytest

from plasma_manager.bootstrap import BootstrapManagerError
from plasma_manager.client import PPUHTTPError, PPUTransportError
from plasma_manager.programming import ACK_TOKEN, CONFIRM_TOKEN, ProgrammingError

from .event_log_fixture import crash_after, event, lines
from .test_bundle_programming_workflow import (
    ALIAS, OPS_RESOURCE_SHA, FakeCoordinator, FakeGateway, image, make, plan_body, run_once,
)
from .test_programming_batch_lanes import Harness, one

UNKNOWN = "JOB_SUBMISSION_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT"
POST_S, DEADLINE_S = 18.0, 300.0


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class LostAnswer(FakeGateway):
    """The PPU accepts the Job, its answer is lost and the Job shows up at
    ``visible_at`` seconds after the POST began (None: never)."""

    def __init__(self, clock, *, visible_at=0.0, error=None, receipt=None, stuck=False, **kwargs):
        super().__init__(image=image(), coordinator=FakeCoordinator(active_sha="e" * 64),
                         resource_for=lambda _a: OPS_RESOURCE_SHA, **kwargs)
        self.clock, self.visible_at, self.stuck = clock, visible_at, stuck
        self.error = error or PPUTransportError("timed out")
        self.receipt = receipt
        self.posted_at, self.calls = None, []

    def relay(self, method, path, **kwargs):
        if self.posted_at is not None:
            self.calls.append((method, path))
        if method == "POST" and path == "/api/jobs":
            super().relay(method, path, **kwargs)
            self.posted_at = self.clock.now
            self.clock.now += POST_S
            raise self.error
        shown = (self.posted_at is not None and self.visible_at is not None
                 and self.clock.now - self.posted_at >= self.visible_at)
        if method == "GET" and path.endswith("/receipt"):
            if not shown:
                return self._resp(404, {"ok": False})
            if self.receipt is not None:
                return self.receipt(self)
            if self.stuck:
                return self._resp(200, {"job": {"job_id": self._job_id(), "state": "running"}})
            self.polls = 1  # the Job is over
        return super().relay(method, path, **kwargs)

    @property
    def writes(self):
        """Every request after the Job POST that is not a read or an evidence ACK."""
        return [c for c in self.calls if c[0] != "GET" and not c[1].endswith("/evidence-ack")]


def lost(tmp_path, **kwargs):
    clock = Clock()
    gateway = LostAnswer(clock, **kwargs)
    workflow, _c, _g = make(tmp_path, coordinator=gateway.coordinator, gateway=gateway)
    workflow.monotonic, workflow.sleep = clock, clock.sleep
    return workflow, gateway, clock


def submit_steps(run):
    return [s["result"] for s in run["steps"] if s["step"] == "PROGRAMMING_SUBMIT"]


@pytest.mark.parametrize("error", [
    PPUTransportError("timed out"), TimeoutError("timed out"), ConnectionResetError("reset"),
    PPUHTTPError("malformed answer")], ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("visible_at", [0.0, 45.0, 290.0])
def test_a_late_accepted_job_is_found_and_judged_by_its_own_evidence(tmp_path, visible_at, error):
    workflow, gateway, clock = lost(tmp_path, visible_at=visible_at, error=error)
    _plan, run = run_once(workflow)
    assert (run["outcome"], run["job_submission_count"]) == ("PASS", 1), run
    assert run["receipt"]["safe_off"] is True
    assert run["receipt"]["job_id"] == gateway.posts[0]["job_id"]
    assert len(gateway.posts) == 1 and gateway.writes == []
    # The lost answer stays on the Run and in the log, although it ended PASS.
    assert submit_steps(run) == ["UNANSWERED", "FOUND"]
    step = next(s for s in run["steps"] if s["result"] == "UNANSWERED")
    assert step["error"] == type(error).__name__ and step["elapsed_ms"] == POST_S * 1000
    [logged] = [r for r in lines(tmp_path) if r["event"] == "RUN.SUBMIT_UNANSWERED"]
    assert logged["severity"] == "WARN" and " 18000 ms" in logged["summary"]
    assert gateway.posts[0]["job_id"] in logged["summary"]
    # Nothing is latched: the next Job is accepted.
    assert workflow._unknown_latched(ALIAS) is None


def test_a_job_that_never_shows_up_is_unknown_at_the_deadline_of_its_post(tmp_path):
    workflow, gateway, clock = lost(tmp_path, visible_at=None)
    _plan, run = run_once(workflow)
    assert (run["outcome"], run["reason"]) == ("OUTCOME_UNKNOWN", UNKNOWN)
    # Counted from the POST, not from the lost answer.
    assert DEADLINE_S <= clock.now - gateway.posted_at < DEADLINE_S + POST_S
    assert len(gateway.posts) == 1 and gateway.writes == []
    assert submit_steps(run) == ["UNANSWERED"]
    # "Not found" is never "did not run": the PPU stays closed until a person decides.
    planned = workflow.plan(ALIAS, plan_body())["plan"]
    with pytest.raises(ProgrammingError) as caught:
        workflow.start(ALIAS, {"plan_id": planned["plan_id"], "confirm": CONFIRM_TOKEN})
    assert caught.value.code == "programming_outcome_unknown_unresolved"
    workflow.acknowledge(ALIAS, run["run_id"], {"acknowledge": ACK_TOKEN})
    assert workflow._unknown_latched(ALIAS) is None and len(gateway.posts) == 1


def test_a_found_job_that_does_not_end_is_unknown_at_the_same_deadline(tmp_path):
    workflow, gateway, clock = lost(tmp_path, visible_at=100.0, stuck=True)
    _plan, run = run_once(workflow)
    assert (run["outcome"], run["reason"]) == (
        "OUTCOME_UNKNOWN", "JOB_RESULT_UNKNOWN_DO_NOT_RESUBMIT")
    assert DEADLINE_S <= clock.now - gateway.posted_at < DEADLINE_S + POST_S
    assert submit_steps(run) == ["UNANSWERED", "FOUND"]
    assert len(gateway.posts) == 1 and gateway.writes == []


def test_another_job_under_the_same_id_request_is_an_identity_failure(tmp_path):
    workflow, gateway, _clock = lost(tmp_path, receipt=lambda g: g._resp(
        200, {"job": {"job_id": "another-job", "state": "success"}}))
    _plan, run = run_once(workflow)
    assert (run["outcome"], run["reason"]) == ("OUTCOME_UNKNOWN", "JOB_STATUS_IDENTITY_UNKNOWN")
    assert submit_steps(run) == ["UNANSWERED"] and len(gateway.posts) == 1


@pytest.mark.parametrize("kwargs", [
    {"echo": False}, {"echo": {"job_binding_sha256": "0" * 64}}, {"echo": {"site_id": 5}},
    {"echo": {"execution_plan_sha256": "0" * 64}}, {"safe_off": False}, {"readback_ok": False},
    {"job_final": "failed"}, {"job_final": "timeout"}])
def test_a_found_job_passes_the_same_checks_as_an_answered_one(tmp_path, kwargs):
    workflow, gateway, _clock = lost(tmp_path / "lost", **kwargs)
    _plan, run = run_once(workflow)
    answered, _c, _g = make(tmp_path / "answered", gateway=FakeGateway(
        image=image(), resource_for=lambda _a: OPS_RESOURCE_SHA, **kwargs),
        coordinator=FakeCoordinator(active_sha="e" * 64))
    _plan, expected = run_once(answered)
    assert run["outcome"] != "PASS"
    assert (run["outcome"], run["reason"]) == (expected["outcome"], expected["reason"])
    assert len(gateway.posts) == 1


BAD_RECEIPTS = {
    "http_500": lambda g: g._resp(500, {"ok": False}),
    "not_json": lambda g: (200, {}, b"{torn"),
    "not_an_object": lambda g: g._resp(200, []),
}


@pytest.mark.parametrize("bad", BAD_RECEIPTS)
@pytest.mark.parametrize("recovers", [True, False])
def test_an_unreadable_receipt_proves_nothing(tmp_path, bad, recovers):
    def receipt(gateway):
        if recovers and gateway.clock.now - gateway.posted_at > 60:
            gateway.receipt = None
        return BAD_RECEIPTS[bad](gateway)
    workflow, gateway, clock = lost(tmp_path, receipt=receipt)
    _plan, run = run_once(workflow)
    assert (run["outcome"], run["reason"]) == (
        ("PASS", None) if recovers else ("OUTCOME_UNKNOWN", UNKNOWN))
    assert len(gateway.posts) == 1 and gateway.writes == []


def test_a_receipt_without_a_job_is_an_identity_failure(tmp_path):
    workflow, gateway, _clock = lost(tmp_path, receipt=lambda g: g._resp(200, {"ok": True}))
    _plan, run = run_once(workflow)
    assert (run["outcome"], run["reason"]) == ("OUTCOME_UNKNOWN", "JOB_STATUS_IDENTITY_UNKNOWN")


@pytest.mark.parametrize("found", [{1, 2}, {1}, set()], ids=["both", "one", "none"])
def test_each_site_of_one_lost_command_is_judged_alone(tmp_path, found):
    h = Harness(tmp_path, (1, 2))
    gateway, relay, released = h.gateways["z2"], h.gateways["z2"].relay, []

    def lose_answer(method, path, **kw):
        if method == "POST" and path == "/api/resource-reservations":
            if json.loads(kw["body"])["action"] == "release":
                released.append({r.site: r.outcome for r in h.workflow._runs.values()})
        answer = relay(method, path, **kw)
        if method == "POST" and path == "/api/jobs":
            for child in gateway.jobs.values():
                child.never_found = child.posts[0]["site_id"] not in found
            raise PPUTransportError("timed out")
        return answer
    h.workflow.gateway_client_factory = lambda _e, _t: SimpleNamespace(relay=lose_answer)
    h.workflow.job_poll_interval_s = 0.001
    h.start([one("z2", 1, 2)], retry_limit=3)
    batch = h.finish()
    assert {u["site_id"]: u["outcome"] for u in batch["units"]} == {
        site: "PASS" if site in found else "OUTCOME_UNKNOWN" for site in (1, 2)}
    assert len(gateway.commands) == 1 and len(gateway.posts) == 2  # sent once, never again
    # The Reservation outlives every lookup.
    assert all(None not in outcomes.values() for outcomes in released)
    assert (h.workflow._unknown_latched("z2") is None) is (found == {1, 2})


def test_an_answered_error_is_not_looked_up(tmp_path):
    workflow, _c, gateway = make(tmp_path, gateway=FakeGateway(image=image(), post_status=503))
    _plan, run = run_once(workflow)
    assert (run["outcome"], run["reason"]) == (
        "OUTCOME_UNKNOWN", "JOB_SUBMISSION_HTTP_503_DO_NOT_RESUBMIT")
    assert submit_steps(run) == [] and gateway.polls == 0


def test_a_restart_during_the_lookup_is_unknown_and_resends_nothing(tmp_path):
    workflow, gateway, _clock = lost(tmp_path, visible_at=45.0)
    run_once(workflow)
    crash_after(tmp_path, event("RUN.SUBMIT_UNANSWERED"))
    restarted, _c, _g = make(tmp_path, coordinator=gateway.coordinator, gateway=gateway)
    [run] = restarted._runs.values()
    assert run.outcome == "OUTCOME_UNKNOWN" and run.job["job_id"] == gateway.posts[0]["job_id"]
    assert submit_steps(run.as_dict()) == ["UNANSWERED"] and len(gateway.posts) == 1


def test_the_lookup_reads_no_full_status_while_the_job_is_not_visible(tmp_path):
    """The shared observation shows an idle Site; only the exact Receipt is asked."""
    workflow, gateway, clock = lost(tmp_path, visible_at=45.0)
    run_once(workflow)
    [run] = workflow._runs.values()
    node = {"node_role": "ppu", "sites": [{"site_id": run.site, "latest_job": None}]}
    workflow.status_observer = SimpleNamespace(
        latest_status=lambda _e, after: (1, node),
        wait_status=lambda _e, _v, timeout: clock.sleep(timeout))
    client = SimpleNamespace(endpoint="http://ppu", relay=gateway.relay)
    clock.now, gateway.calls = gateway.posted_at + POST_S, []
    from plasma_manager.programming import _SubmissionUnanswered
    job = workflow._poll_job(run, client, gateway.posts[0]["job_id"], _SubmissionUnanswered(
        gateway.posted_at, POST_S, TimeoutError()))
    assert job["state"] == "success"
    assert {path.split("?")[0].rsplit("/", 1)[-1] for _m, path in gateway.calls
            if path != "/api/status?job=" + job["job_id"]} == {"receipt"}


@pytest.mark.parametrize("text, sent", [
    ("PPU request-authentication challenge is unavailable", False),
    ("PPU Gateway response is not authenticated by the enrolled PPU", True)])
def test_a_failure_of_the_signed_post_is_unknown_and_names_its_error(tmp_path, text, sent):
    """#2014: one error type covers a Job never sent and an unproven answer.
    Both stay unknown, latched and never sent again; the log tells them apart."""
    class SignedPost(FakeGateway):
        fail = True

        def relay(self, method, path, **kwargs):
            if not (self.fail and method == "POST" and path == "/api/jobs"):
                return super().relay(method, path, **kwargs)
            if sent:
                super().relay(method, path, **kwargs)
            raise BootstrapManagerError(text)

    workflow, coordinator, gateway = make(tmp_path, gateway=SignedPost(image=image()))
    _plan, run = run_once(workflow)
    assert (run["outcome"], run["reason"], run["job_submission_count"]) == ("OUTCOME_UNKNOWN", UNKNOWN, 1)
    [step] = [s for s in run["steps"] if s["step"] == "PROGRAMMING_SUBMIT"]
    assert (step["result"], step["error"], step["detail"]) == ("UNKNOWN", "BootstrapManagerError", text)
    assert step["job_id"] == run["job"]["job_id"] and type(step["elapsed_ms"]) is int
    assert len(gateway.posts) == int(sent) and gateway.polls == 0
    [result] = [e for e in lines(tmp_path) if e["event"] == "RUN.RESULT"]
    shutil.copytree(tmp_path, tmp_path / "copy", ignore=shutil.ignore_patterns("copy"))
    assert step in result["data"]["set"]["steps"]

    # The latch and its acknowledgement are unchanged, also after a restart.
    gateway.fail = False
    restarted, _c, _g = make(tmp_path / "copy", coordinator=coordinator, gateway=gateway)
    for manager in (workflow, restarted):
        assert step in manager._runs[run["run_id"]].steps
        plan = manager.plan(ALIAS, plan_body())["plan"]
        with pytest.raises(ProgrammingError) as refused:
            manager.start(ALIAS, {"plan_id": plan["plan_id"], "confirm": CONFIRM_TOKEN})
        assert refused.value.code == "programming_outcome_unknown_unresolved"
        assert len(gateway.posts) == int(sent)
    workflow.acknowledge(ALIAS, run["run_id"], {"acknowledge": ACK_TOKEN})
    plan = workflow.plan(ALIAS, plan_body())["plan"]
    workflow.start(ALIAS, {"plan_id": plan["plan_id"], "confirm": CONFIRM_TOKEN})
    assert len(gateway.posts) == int(sent) + 1


def test_a_foreign_error_is_logged_by_its_type_only(tmp_path):
    """http.client quotes a refused header, so its text can hold a secret."""
    class BadHeader(FakeGateway):
        def relay(self, method, path, **kwargs):
            if method == "POST" and path == "/api/jobs":
                connection = HTTPConnection("127.0.0.1", 9)
                connection.putrequest("POST", path)
                connection.putheader("CF-Access-Client-Secret", "top-secret\nvalue")
            return super().relay(method, path, **kwargs)

    workflow, _c, gateway = make(tmp_path, gateway=BadHeader(image=image()))
    _plan, run = run_once(workflow)
    assert (run["outcome"], run["reason"]) == ("OUTCOME_UNKNOWN", UNKNOWN) and gateway.posts == []
    [step] = [s for s in run["steps"] if s["step"] == "PROGRAMMING_SUBMIT"]
    assert (step["result"], step["error"], step["detail"]) == ("UNKNOWN", "ValueError", None)
    workflow.flush_log()
    stored = b"".join(f.read_bytes() for f in tmp_path.rglob("*") if f.is_file())
    assert b"PROGRAMMING_SUBMIT" in stored and b"top-secret" not in stored
