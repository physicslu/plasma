"""Event-controlled Host-only lane acceptance; no services or devices.

Timeouts are watchdogs. Overlap is proven by all submission events occurring
before any terminal release, which cannot pass with the old sequential walk.
"""
from __future__ import annotations
import json
import threading
import time
import pytest
from plasma_manager.programming import ProgrammingError
from plasma_manager.programming_batch import ProgrammingBatchCoordinator
from .test_bundle_programming_workflow import FakeGateway, image
from .test_programming_batch_targets import MultiplexGateway, rig, one, with_start
from .event_log_fixture import lines, stored_journal

WAIT = 10


def test_queued_batch_reader_is_not_overtaken_by_later_writers():
    from plasma_manager.programming_batch import _BatchLock

    lock = _BatchLock()
    observed = []

    def enter(label):
        with (lock.observe() if label == "reader" else lock):
            observed.append(label)

    with lock:
        with lock:
            pass  # settlement and persistence may reenter on the same thread
        reader = threading.Thread(target=enter, args=("reader",))
        reader.start()
        deadline = time.monotonic() + WAIT
        while True:
            with lock._mutex:
                if lock._waiters:
                    break
            assert time.monotonic() < deadline, "reader never queued"
            time.sleep(0.001)
        writers = [threading.Thread(target=enter, args=(index,)) for index in range(64)]
        for writer in writers:
            writer.start()
    for thread in [reader, *writers]:
        thread.join(WAIT)
        assert not thread.is_alive()
    assert observed[0] == "reader"
    assert len(observed) == 65


def test_observation_flood_still_allows_queued_batch_writers():
    from plasma_manager.programming_batch import _BatchLock

    lock = _BatchLock()
    observed, threads = [], []

    def enter(role, index):
        with (lock.observe() if role == "read" else lock):
            observed.append((role, index))

    with lock:
        for role in ("write", "read"):
            for index in range(8):
                thread = threading.Thread(target=enter, args=(role, index), daemon=True)
                threads.append(thread)
                thread.start()
                deadline = time.monotonic() + WAIT
                while True:
                    with lock._mutex:
                        if len(lock._waiters) == len(threads):
                            break
                    assert time.monotonic() < deadline, "waiter never queued"
                    time.sleep(0.001)
    for thread in threads:
        thread.join(WAIT)
        assert not thread.is_alive()
    assert observed == [(role, index) for index in range(8) for role in ("read", "write")]


@pytest.mark.parametrize("cancelled_observer", [False, True])
def test_interrupted_batch_waiter_does_not_strand_next_owner(monkeypatch, cancelled_observer):
    from types import SimpleNamespace
    from plasma_manager import programming_batch as module

    lock = module._BatchLock()
    observed = []
    native_event = threading.Event

    class InterruptedEvent(native_event):
        def wait(self, timeout=None):
            super().wait(timeout)
            raise InterruptedError("injected waiter interruption")

    created = []

    def event():
        interrupt = len(created) == (1 if cancelled_observer else 0)
        value = InterruptedEvent() if interrupt else native_event()
        created.append(value)
        return value

    def enter(label):
        try:
            with (lock.observe() if cancelled_observer and label == "second" else lock):
                observed.append(label)
        except InterruptedError:
            observed.append("interrupted")

    threads = [threading.Thread(target=enter, args=(label,)) for label in ("first", "second")]
    with lock, monkeypatch.context() as patch:
        patch.setattr(module, "threading", SimpleNamespace(get_ident=threading.get_ident, Event=event))
        for count, thread in enumerate(threads, 1):
            thread.start()
            deadline = time.monotonic() + WAIT
            while True:
                with lock._mutex:
                    if len(lock._waiters) == count:
                        break
                assert time.monotonic() < deadline, "waiter never queued"
                time.sleep(0.001)
    for thread in threads:
        thread.join(WAIT)
        assert not thread.is_alive()
    assert observed == ["interrupted", "first" if cancelled_observer else "second"]
    with lock:
        assert not lock._waiters


def test_plan_lookup_does_not_project_unrelated_runs():
    from types import SimpleNamespace

    projections = []

    def selected_projection():
        projections.append("selected")
        return {"run_id": "selected"}

    def unrelated_projection():
        raise AssertionError("an unrelated Run was projected")

    batches = object.__new__(ProgrammingBatchCoordinator)
    batches.workflow = SimpleNamespace(_lock=threading.RLock(), _runs={
        "unrelated": SimpleNamespace(alias="ppu", plan={"plan_id": "other"},
                                     as_dict=unrelated_projection),
        "selected": SimpleNamespace(alias="ppu", site=1, run_id="selected",
                                    plan={"plan_id": "wanted"}, job={"job_id": "job"},
                                    as_dict=selected_projection),
    })
    assert batches._run_of("ppu", {"plan_id": "wanted"}) == {"run_id": "selected"}
    assert batches._run_of("other-ppu", {"plan_id": "wanted"}) is None
    assert batches._unit_progress({"ppu_alias": "ppu", "site_id": 1,
                                   "attempts": [{"attempt": 1, "plan_id": "wanted"}]})["job_id"] == "job"
    assert projections == ["selected"], "progress must not copy a full Run"


class EventGateway(MultiplexGateway):
    """Multiplex Job IDs and model the existing PPU REST execution owner."""
    def __init__(self, base, sites):
        super().__init__(image=image(), coordinator=base.coordinator, resource_for=base.resource_for)
        self.lock = threading.RLock()
        self.submitted = {s: threading.Event() for s in sites}
        self.release = {s: threading.Event() for s in sites}
        self.observed = {s: threading.Event() for s in sites}
        self.jobs, self.active, self.finals = {}, {}, {}
        self.commands = []
        self.unknown = set()
        self.max_active = 0
        self.before_post = None
        self.terminal_barrier = None
        self.sealed = set()
        self.safe_off_by_site = {}
        self.worker_failure_by_site = {}
        self.progress_by_site = {}
        self._status_jobs_managed = True

    def relay(self, method, path, **kw):
        if method == "POST" and path == "/api/jobs":
            command = json.loads(kw["body"])
            self.commands.append(command)
            admissions = []
            for job in command["jobs"]:
                post = {**job,
                        **{key: command[key] for key in ("image_asset", "asset_base64")
                           if key in command}}
                site = post["site_id"]
                if self.before_post:
                    self.before_post(post)
                with self.lock:
                    assert site not in self.active, "same Site overlapped"
                    owner = post["execution_owner_id"]
                    assert all(o == owner for o in self.active.values()), "foreign lease owner"
                    child = FakeGateway(image=image(), coordinator=self.coordinator,
                                        resource_for=self.resource_for,
                                        job_final=self.finals.get(site, "success"),
                                        safe_off=self.safe_off_by_site.get(site, True))
                    child.worker_failure = self.worker_failure_by_site.get(site, False)
                    job_id = post["job_id"]
                    child._job_id = lambda job_id=job_id: job_id
                    single = {**command, "jobs": [job]}
                    child.relay(method, path, **{**kw, "body": json.dumps(single).encode()})
                    child.never_found = site in self.unknown
                    self.jobs[job_id] = child
                    self.posts.append(post)
                    self.active[site] = owner
                    self.max_active = max(self.max_active, len(self.active))
                    self.submitted[site].set()
                admissions.append({"site_id": site, "job_id": job_id,
                    "accepted": True, "job": {"job_id": job_id, "site_id": site, "state": "queued"}})
            if any(job["site_id"] in self.unknown for job in command["jobs"]):
                raise TimeoutError("lost POST answer; never resend")
            return self._resp(202, {"ok": True, "admissions": admissions})
        if method == "GET" and path.startswith("/api/status?job="):
            child = self.jobs[path.split("=", 1)[1]]
            site = child.posts[0]["site_id"]
            assert self.release[site].wait(WAIT), "test did not release terminal observation"
            if self.terminal_barrier is not None:
                self.terminal_barrier.wait(WAIT)
            child.polls = 1
            result = child.relay(method, path, **kw)
            with self.lock:
                self.active.pop(site, None)
                self.observed[site].set()
            return result
        result = super().relay(method, path, **kw)
        if method == "GET" and path == "/api/status":
            status, headers, payload = result
            data = json.loads(payload)
            with self.lock:
                if self.active:
                    data["ppu"]["execution"] = {
                        "busy": True, "active_job_count": len(self.active),
                        "owner_kind": "rest_client", "owner_id": next(iter(self.active.values()))}
                    for row in data["sites"]:
                        if row["site_id"] in self.active:
                            row.update(state="busy", current_job_id="active")
            for row in data["sites"]:
                if row["site_id"] in self.sealed:
                    row["state"] = "sealed"
            for job_id, child in list(self.jobs.items())[-32:]:
                site = child.posts[0]["site_id"]
                if child.never_found:
                    if self.release[site].is_set():
                        with self.lock:
                            self.active.pop(site, None)
                            self.observed[site].set()
                    continue
                child.polls = 1 if self.release[site].is_set() else 0
                _, _, raw = child.relay("GET", "/api/status?job=" + job_id, **kw)
                job = json.loads(raw)["job"]
                if job["state"] in ("queued", "running"):
                    job.update(self.progress_by_site.get(site, {}))
                    next(row for row in data["sites"] if row["site_id"] == site)["latest_job"] = job
                else:
                    data["terminal_evidence"].append(job)
                    with self.lock:
                        self.active.pop(site, None)
                        self.observed[site].set()
            return status, headers, json.dumps(data).encode()
        return result


class Harness:
    def __init__(self, tmp_path, sites, aliases=("z2",), **kwargs):
        self.done = threading.Event()
        self.errors = []
        self.batches, self.workflow, gateways, _ = rig(
            tmp_path, aliases=aliases, sites=sites, spawn_batch=self.spawn, **kwargs)
        self.gateways = {}
        for alias, base in gateways.items():
            gateway = EventGateway(base, sites)
            base.relay = gateway.relay
            self.gateways[alias] = gateway
        self.workflow.spawn = lambda target: threading.Thread(target=target, daemon=True).start()
        self.workflow.sleep = self.batches.sleep = time.sleep
        self.workflow.poll_interval_s = self.batches.poll_interval_s = 0.001

    def spawn(self, target):
        def run():
            try:
                target()
            except BaseException as exc:
                self.errors.append(exc)
            finally:
                self.done.set()
        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def start(self, targets=None, **kwargs):
        self.request = with_start(self.workflow, targets or [one("z2", *self.gateways["z2"].submitted)], **kwargs)
        self.started = self.batches.start_batch(self.request)
        return self.started

    def finish(self):
        for gateway in self.gateways.values():
            for event in gateway.release.values():
                event.set()
        assert self.done.wait(WAIT)
        self.thread.join(WAIT)
        assert not self.errors
        return self.batches.status_batch(self.started["batch"]["batch_id"])["batch"]


def _start_all_and_hold(h, tmp_path, count):
    """Every Site has a Job and no result is released yet. Proves the order
    RUN.INTENT, POST, then ATTEMPT.STARTED before any result."""
    gateway, wrong = h.gateways["z2"], []

    def journal_before_post(post):
        # R3: the durable RUN.INTENT names the Job and its attempt before the POST.
        runs = stored_journal((tmp_path / "runs.json"))["runs"]
        [run] = [r for r in runs if r["site_id"] == post["site_id"]]
        key = run["plan"]["job_key"]
        if not (run["job_submission_count"] == 1
                and (run["job"] or {}).get("job_id") == post["job_id"]
                and (key["batch_id"], key["site_id"], key["cycle"], key["attempt"]) == (
                    post["execution_owner_id"], post["site_id"], 1, 1)):
            wrong.append(post["site_id"])

    def attempts_in_journal():
        # The Batch's own line about the attempt has no barrier: it follows.
        [batch] = stored_journal((tmp_path / "batches.json"))["batches"]
        return [[a["state"] for a in u["attempts"]] for u in batch["units"]]

    gateway.before_post = journal_before_post
    # All Sites join, so ``ready`` ends the wait at once. A Site that never
    # joins still fails this test; one that a loaded host delays does not.
    h.workflow.submission_gather_window_s = WAIT
    h.start()
    submitted = all(e.wait(WAIT) for e in gateway.submitted.values())
    assert not wrong, f"POST without a durable RUN.INTENT: Sites {wrong}"
    assert submitted, "serial walk cannot reach held peers"
    assert gateway.max_active == count
    deadline = time.monotonic() + WAIT
    while attempts_in_journal() != [["running"]] * count and time.monotonic() < deadline:
        time.sleep(0.005)
    assert attempts_in_journal() == [["running"]] * count, "ATTEMPT.STARTED missing before results"


@pytest.mark.parametrize("break_it, message", [
    ("intent omitted", "without a durable RUN.INTENT"),
    ("intent after the POST", "without a durable RUN.INTENT"),
    ("attempt omitted", "ATTEMPT.STARTED missing"),
    ("attempt after the results", "ATTEMPT.STARTED missing"),
    ("one Site omitted", "serial walk"),
    ("one Site after the watchdog", "serial walk")])
def test_the_overlap_check_fails_when_the_order_is_broken(tmp_path, monkeypatch, break_it, message):
    """Reverse check: the test below cannot pass over any of these faults."""
    monkeypatch.setattr("%s.WAIT" % __name__, 1.0)
    h, count = Harness(tmp_path, (1, 2)), 2
    gateway, held = h.gateways["z2"], []
    let_go = threading.Event()
    what, _, how = break_it.partition(" ")
    if what in ("intent", "attempt"):
        owner = h.workflow if what == "intent" else h.batches
        name = "RUN.INTENT" if what == "intent" else "ATTEMPT.STARTED"
        real = owner._emit_locked

        def emit(events, **options):
            events = list(events)
            late = [event for event in events if event["event"] == name]
            held.extend(late)
            return real([event for event in events if event not in late], **options)

        owner._emit_locked = emit
    else:
        submit = h.workflow._submit_once

        def late_site(run, plan, client):
            if run.site == 2:
                held.append(run.site)
                let_go.wait(30)
                if how == "Site omitted":
                    raise RuntimeError("this Site never submits")
            return submit(run, plan, client)

        h.workflow._submit_once = late_site
    try:
        with pytest.raises(AssertionError, match=message):
            _start_all_and_hold(h, tmp_path, count)
        assert held, "the fault was never injected"
    finally:
        gateway.before_post = None
        let_go.set()
        if how.startswith("after") and what in ("intent", "attempt"):
            with owner._lock:
                real(held)
        for event in gateway.release.values():
            event.set()
        assert h.done.wait(30)
        h.thread.join(30)


@pytest.mark.parametrize("count", [1, 2, 4, 8])
def test_independent_sites_overlap_and_persist_terminal_updates(tmp_path, count):
    h = Harness(tmp_path, range(1, count + 1))
    gateway = h.gateways["z2"]
    gateway.terminal_barrier = threading.Barrier(count)
    try:
        _start_all_and_hold(h, tmp_path, count)
        assert not any(e.is_set() for e in gateway.observed.values())
        assert len({p["execution_owner_id"] for p in gateway.posts}) == 1
        with pytest.raises(ProgrammingError) as duplicate:
            h.batches.start_batch(h.request)
        assert duplicate.value.code == "programming_start_not_startable"
        with pytest.raises(ProgrammingError) as busy:
            h.batches.start_batch(with_start(h.workflow, [one("z2", 1)]))
        assert busy.value.code == "programming_batch_in_progress"
    finally:
        batch = h.finish()
    assert batch["counts"]["pass"] == count
    assert len(gateway.commands) == 1
    assert len(gateway.commands[0]["jobs"]) == count
    assert "image_asset" in gateway.commands[0]
    assert "asset_base64" in gateway.commands[0]
    assert all("asset_base64" not in job for job in gateway.commands[0]["jobs"])
    assert batch["counts"]["attempts"] == count
    stored = stored_journal((tmp_path / "batches.json"))["batches"][0]
    assert [u["outcome"] for u in stored["units"]] == ["PASS"] * count
    reloaded = ProgrammingBatchCoordinator(h.workflow, journal_path=tmp_path / "batches.json")
    assert reloaded.status_batch(batch["batch_id"])["batch"]["outcome"] == "PASS"
    assert len(gateway.posts) == count


def test_eight_ppus_eight_ready_sites_each_send_one_shared_image(tmp_path):
    aliases = tuple(f"ppu{i}" for i in range(8))
    h = Harness(tmp_path, range(1, 9), aliases=aliases)
    # This fixture proves the conditional all-ready command contract. The
    # unsynchronised path is measured separately; planning can stagger lanes.
    barriers = {alias: threading.Barrier(8) for alias in aliases}
    # All eight join, so ``ready`` ends the wait at once; a long window only
    # keeps a CPU-starved peer from missing it under full-suite load.
    h.workflow.submission_gather_window_s = WAIT
    submit = h.workflow._submit_once

    def all_ready(run, plan, client):
        barriers[run.alias].wait(WAIT)
        return submit(run, plan, client)

    h.workflow._submit_once = all_ready
    targets = [one(alias, *range(1, 9)) for alias in aliases]
    h.start(targets)
    try:
        assert all(event.wait(WAIT) for gateway in h.gateways.values()
                   for event in gateway.submitted.values())
        command_sizes = {alias: [len(command["jobs"]) for command in gateway.commands]
                         for alias, gateway in h.gateways.items()}
        assert all(sizes == [8] for sizes in command_sizes.values()), command_sizes
    finally:
        batch = h.finish()
    assert batch["counts"]["pass"] == 64
    assert sum(len(gateway.commands) for gateway in h.gateways.values()) == 8
    assert sum("asset_base64" in command for gateway in h.gateways.values()
               for command in gateway.commands) == 8


@pytest.mark.parametrize("count", [2, 8])
def test_every_running_site_reports_its_own_progress(tmp_path, count):
    """A Batch has one current_run; all Site stages remain independent."""
    h = Harness(tmp_path, tuple(range(1, count + 1)))
    gateway = h.gateways["z2"]
    h.start()
    try:
        assert all(gateway.submitted[site].wait(WAIT) for site in range(1, count + 1))
        deadline = time.monotonic() + WAIT
        while not all((r.job or {}).get("job_id") for r in list(h.workflow._runs.values())):
            assert time.monotonic() < deadline, "runs never recorded their Job"
            time.sleep(0.001)
        for run in list(h.workflow._runs.values()):
            events = [{"job_id": run.job["job_id"], "site_id": run.site,
                       "session_id": f"session-site-{run.site}", "attempt": 1,
                       "sequence": sequence, "stage": stage, "state": state}
                      for sequence, (stage, state) in enumerate(
                          (("erase", "started"), ("erase", "completed"),
                           ("program", "started")), 1)]
            gateway.progress_by_site[run.site] = {
                "state": "running", "stage": "program", "progress_percent": 30 + run.site,
                "stage_states": {"erase": "completed", "program": "started"},
                "stage_events": events, "attempt": 1}
        deadline = time.monotonic() + WAIT
        while not all((run.job or {}).get("stage") == "program"
                      for run in list(h.workflow._runs.values())):
            assert time.monotonic() < deadline, "Site progress was not observed"
            time.sleep(0.001)
        live = h.batches.status_batch(h.started["batch"]["batch_id"])["batch"]
        assert live["current_run"]["site_id"] in range(1, count + 1)
        for unit in live["units"]:
            attempt = unit["attempts"][-1]
            run = h.workflow._runs[attempt["run_id"]]
            assert run.site == unit["site_id"]
            assert unit["progress"] == {
                "attempt": 1, "run_id": attempt["run_id"], "job_id": run.job["job_id"],
                "job_state": "running", "stage": "program", "progress_percent": 30 + unit["site_id"],
                "stage_states": {"erase": "completed", "program": "started"},
                "job_attempt": 1, "stage_events": run.job["stage_events"]}
        assert len({u["progress"]["job_id"] for u in live["units"]}) == count
        stored = stored_journal((tmp_path / "batches.json"))["batches"][0]
        assert all("progress" not in u for u in stored["units"]), "display projection is never journaled"
    finally:
        batch = h.finish()
        assert [u["outcome"] for u in batch["units"]] == ["PASS"] * count


def test_observation_keeps_counters_and_identity_without_mutating_receipts(tmp_path):
    h = Harness(tmp_path, tuple(range(1, 9)))
    h.start()
    full = h.finish()
    batch_id = full["batch_id"]
    before = json.dumps(h.batches._batches[batch_id], sort_keys=True)
    observed = h.batches.status_batch(batch_id, observation=True)["batch"]
    assert observed["view"] == "observation"
    assert observed["counts"] == full["counts"] and observed["cycles"] == full["cycles"]
    for detail, unit in zip(full["units"], observed["units"]):
        for key in ("ppu_alias", "site_id", "status", "outcome"):
            assert unit[key] == detail[key]
        if detail["progress"] is not None:
            assert unit["progress"] == {k: v for k, v in detail["progress"].items()
                                        if k != "stage_events" and v is not None}
        else:
            assert unit.get("progress") is None
        assert detail["attempts"] and detail["cycle"]["last"]["receipt"]
        assert "attempts" not in unit and "last" not in unit["cycle"]
    assert len(json.dumps(observed)) < len(json.dumps(full)) / 2
    assert json.dumps(h.batches._batches[batch_id], sort_keys=True) == before
    assert h.batches.status_batch(batch_id)["batch"] == full


@pytest.mark.parametrize("peer_final", ["success", "failed"])
def test_slow_site_does_not_hold_peer_or_site_local_fail(tmp_path, peer_final):
    h = Harness(tmp_path, (1, 2))
    gateway = h.gateways["z2"]
    gateway.finals[2] = peer_final
    h.start()
    try:
        assert gateway.submitted[1].wait(WAIT) and gateway.submitted[2].wait(WAIT)
        gateway.release[2].set()
        assert gateway.observed[2].wait(WAIT)
        assert not gateway.observed[1].is_set() and not h.done.is_set()
    finally:
        batch = h.finish()
    assert [u["outcome"] for u in batch["units"]] == ["PASS", "PASS" if peer_final == "success" else "FAIL"]


def test_stop_observes_submitted_jobs_without_cancelling(tmp_path):
    h = Harness(tmp_path, (1, 2))
    gateway = h.gateways["z2"]
    gateway.finals[1] = "failed"
    h.start(retry_limit=3)
    try:
        assert all(e.wait(WAIT) for e in gateway.submitted.values())
        result = h.batches.request_stop_batch(h.started["batch"]["batch_id"])["batch"]
        assert result["stop_requested"] and result["outcome"] is None
        assert all(u["outcome"] is None for u in result["units"])
    finally:
        batch = h.finish()
    assert batch["execution_status"] == "STOPPED"
    assert [u["outcome"] for u in batch["units"]] == ["FAIL", "PASS"]
    assert len(gateway.posts) == 2


def test_unknown_latches_only_its_ppu_without_resend(tmp_path):
    h = Harness(tmp_path, (1, 2), aliases=("z2", "peer"))
    bad, good = h.gateways["z2"], h.gateways["peer"]
    bad.unknown.add(1)
    h.workflow.spawn = lambda target: target()
    unknown = threading.Event()
    original_start = h.workflow.start
    def start(alias, body, **kwargs):
        result = original_start(alias, body, **kwargs)
        if alias == 'z2':
            unknown.set()
        return result
    h.workflow.start = start
    original_admission = h.batches._site_block
    def admission(alias, site, **kw):
        if alias == 'z2' and site == 2:
            assert unknown.wait(WAIT)
        return original_admission(alias, site, **kw)
    h.batches._site_block = admission
    good.release[1].set()
    good.release[2].set()
    h.start([one("z2", 1, 2), one("peer", 1, 2)], retry_limit=3)
    batch = h.finish()
    assert len(bad.posts) == 1 and len(good.posts) == 2
    assert batch["units"][0]["outcome"] == "OUTCOME_UNKNOWN"
    assert batch["units"][1]["status"] in ("SKIPPED", "BLOCKED")
    assert all(u["outcome"] == "PASS" for u in batch["units"][2:])
    assert h.workflow.target_block("z2", 2)[1] == "OUTCOME_UNKNOWN_UNRESOLVED"


def test_same_site_start_cannot_overlap_a_live_lane(tmp_path):
    h = Harness(tmp_path, (1,))
    gateway = h.gateways["z2"]
    h.start()
    try:
        assert gateway.submitted[1].wait(WAIT)
        request = {k: v for k, v in {**h.request, "site_id": 1}.items() if k not in ("targets", "start_id")}
        plan = h.workflow.plan("z2", request)["plan"]
        for owner in (None, h.started["batch"]["batch_id"], "foreign"):
            with pytest.raises(ProgrammingError) as caught:
                h.workflow.start("z2", {"plan_id": plan["plan_id"], "confirm": "PROGRAM"}, execution_owner_id=owner)
            assert caught.value.code == "programming_run_in_progress"
        assert len(gateway.posts) == 1
    finally:
        assert h.finish()["outcome"] == "PASS"


def test_retry_serializes_same_site_without_waiting_for_peer(tmp_path):
    h = Harness(tmp_path, (1, 2))
    gateway = h.gateways["z2"]
    retried = threading.Event()
    gateway.finals[1] = "failed"
    def before_post(post):
        if post["site_id"] == 1 and any(p["site_id"] == 1 for p in gateway.posts):
            assert gateway.observed[1].is_set() and not gateway.observed[2].is_set()
            gateway.finals[1] = "success"
            retried.set()
    gateway.before_post = before_post
    h.start(retry_limit=1)
    try:
        assert all(e.wait(WAIT) for e in gateway.submitted.values())
        gateway.release[1].set()
        assert retried.wait(WAIT), "Retry must not wait for unrelated Site 2"
    finally:
        batch = h.finish()
    first, second = batch["units"][0]["attempts"]
    assert first["retry"]["decision"] == "RETRY" and first["safe_off"] is True
    assert first["job_id"] != second["job_id"] and first["plan_id"] != second["plan_id"]
    assert batch["outcome"] == "PASS" and len(gateway.posts) == 3


@pytest.mark.parametrize("mismatch", ["owner", "resource", "image"])
def test_overlapping_run_requires_same_owner_resources_and_image(tmp_path, mismatch):
    h = Harness(tmp_path, (1, 2))
    h.start([one("z2", 1)])
    gateway = h.gateways["z2"]
    try:
        assert gateway.submitted[1].wait(WAIT)
        request = {k: v for k, v in {**h.request, "site_id": 2}.items() if k not in ("targets", "start_id")}
        payload = h.workflow.plan("z2", request)["plan"]
        owner = h.started["batch"]["batch_id"]
        if mismatch == "owner":
            owner = "foreign-batch"
        elif mismatch == "resource":
            payload["resource"] = {**payload["resource"], "resource_set_sha256": "f" * 64}
        else:
            payload["image_asset"] = {**payload["image_asset"], "sha256": "f" * 64}
        with pytest.raises(ProgrammingError) as caught:
            h.workflow.start("z2", {"plan_id": payload["plan_id"], "confirm": "PROGRAM"}, execution_owner_id=owner)
        assert caught.value.code == "programming_run_in_progress" and len(gateway.posts) == 1
    finally:
        assert h.finish()["outcome"] == "PASS"


def test_shared_failure_stops_global_admission_and_observes_accepted_job(tmp_path):
    armed, failed = threading.Event(), threading.Event()
    def gate(alias):
        if armed.is_set() and alias == "peer":
            assert h.gateways["z2"].submitted[1].wait(WAIT)
            return "SHARED_CONTROL_FAILURE", "AUTHORITY_UNAVAILABLE"
    h = Harness(tmp_path, (1,), aliases=("z2", "peer", "third"), platform_gate=gate)
    original_plan = h.workflow.plan
    def plan(alias, body, **kw):
        if alias == 'third':
            assert failed.wait(WAIT)
        return original_plan(alias, body, **kw)
    h.workflow.plan = plan
    original_spawn = h.batches.spawn
    def spawn(target):
        armed.set()
        original_spawn(target)
    h.batches.spawn = spawn
    h.start([one("z2", 1), one("peer", 1), one("third", 1)])
    try:
        # Observe the latch independently of run_status: pool shutdown can
        # wait for third's Plan before accepted-run draining calls run_status.
        deadline = time.monotonic() + WAIT
        while h.batches._control_failure is None:
            assert time.monotonic() < deadline, "shared failure never latched"
            time.sleep(0.001)
        failed.set()
        with pytest.raises(ProgrammingError) as caught:
            h.batches.start_batch(with_start(h.workflow, [one("third", 1)]))
        assert caught.value.code == "manager_shared_control_failure"
        assert not h.gateways["peer"].posts and not h.gateways["third"].posts
        assert not h.done.is_set()
    finally:
        failed.set()
        batch = h.finish()
    assert h.gateways["z2"].observed[1].is_set()
    assert batch["failure_domain"] == "SHARED_CONTROL_FAILURE"
    assert [u["outcome"] for u in batch["units"]] == ["PASS", None, None]
    assert "AUTHORITY_UNAVAILABLE" in batch["reason"]


def test_follower_deadline_is_unknown_and_cannot_trigger_late_send(tmp_path):
    h = Harness(tmp_path, (1, 2))
    entered, release = threading.Event(), threading.Event()
    dispatch = h.workflow._dispatch_job_command
    h.workflow.submission_follower_deadline_s = 0.02

    def hold_leader(entries):
        entered.set()
        assert release.wait(WAIT)
        return dispatch(entries)

    h.workflow._dispatch_job_command = hold_leader
    h.start()
    assert entered.wait(WAIT)
    try:
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            runs = stored_journal((tmp_path / "runs.json"))["runs"]
            if any(run["outcome"] == "OUTCOME_UNKNOWN" for run in runs):
                break
            time.sleep(0.005)
        else:
            raise AssertionError("follower deadline did not latch UNKNOWN")
    finally:
        release.set()
    batch = h.finish()
    assert batch["outcome"] == "OUTCOME_UNKNOWN"
    assert not h.gateways["z2"].posts


def test_leader_exception_wakes_followers_without_sending(tmp_path):
    h = Harness(tmp_path, (1, 2))

    def fail_leader(entries):
        assert len(entries) == 2
        raise RuntimeError("fault before durable submission")

    h.workflow._dispatch_job_command = fail_leader
    h.start()
    batch = h.finish()
    assert batch["execution_status"] == "COMPLETED"
    assert not h.gateways["z2"].posts
    assert not h.workflow._submission_groups


def test_slow_ppu_after_send_keeps_timed_out_follower_unknown(tmp_path):
    h = Harness(tmp_path, (1, 2))
    gateway = h.gateways["z2"]
    relay = gateway.relay
    h.workflow.submission_follower_deadline_s = 0.02
    entered = threading.Event()

    def slow_post(method, path, **kwargs):
        if method == "POST" and path == "/api/jobs":
            entered.set()
            time.sleep(0.1)
        return relay(method, path, **kwargs)

    gateway.relay = slow_post
    client = h.workflow.gateway_client_factory(
        h.workflow.registry.record_by_alias("z2").endpoint, 5)
    client.relay = slow_post
    h.start()
    assert entered.wait(WAIT)
    batch = h.finish()
    assert len(gateway.posts) == 2
    assert batch["outcome"] == "OUTCOME_UNKNOWN"
    assert any(unit["outcome"] == "OUTCOME_UNKNOWN" for unit in batch["units"])


def test_reservation_invalidation_after_gather_blocks_before_send(tmp_path):
    h = Harness(tmp_path, (1, 2))
    dispatch = h.workflow._dispatch_job_command

    def invalidate(entries):
        owner = entries[0][2]["execution_owner_id"]
        h.workflow._batch_resources.pop((owner, "z2"))
        return dispatch(entries)

    h.workflow._dispatch_job_command = invalidate
    h.start()
    batch = h.finish()
    assert not h.gateways["z2"].posts
    assert batch["outcome"] == "BLOCKED"


def test_stop_during_gather_finishes_started_lanes_without_deadlock(tmp_path):
    h = Harness(tmp_path, (1, 2))
    entered, release = threading.Event(), threading.Event()
    dispatch = h.workflow._dispatch_job_command

    def hold(entries):
        entered.set()
        assert release.wait(WAIT)
        return dispatch(entries)

    h.workflow._dispatch_job_command = hold
    h.start()
    assert entered.wait(WAIT)
    h.batches.request_stop_batch(h.started["batch"]["batch_id"])
    release.set()
    batch = h.finish()
    assert batch["stop_requested"] is True
    assert not h.workflow._submission_groups
    assert all(unit["outcome"] != "OUTCOME_UNKNOWN" for unit in batch["units"])


@pytest.mark.parametrize("journal", ["batch", "run"])
def test_journal_failure_never_submits_peer_or_retry(tmp_path, journal):
    h = Harness(tmp_path, (1, 2))
    gateway = h.gateways["z2"]
    armed = threading.Event()
    log = h.workflow.production_log
    original = log.append
    kinds = {"batch": {"batch", "unit"}, "run": {"run"}}[journal]

    def persist(events, **kwargs):
        # After the first POST, every write of the chosen component fails.
        if armed.is_set() and any(item["data"].get("entity") in kinds for item in events):
            failed.set()
            raise OSError("journal unavailable")
        return original(events, **kwargs)

    log.append = persist
    failed = threading.Event()
    original_plan = h.workflow.plan
    def plan(alias, body, **kw):
        if body['site_id'] == 2:
            assert failed.wait(WAIT)
        return original_plan(alias, body, **kw)
    h.workflow.plan = plan
    original_status = h.workflow.run_status
    def status(*args, **kwargs):
        if h.batches._control_failure is not None:
            failed.set()
        return original_status(*args, **kwargs)
    h.workflow.run_status = status
    gateway.before_post = lambda _post: armed.set()
    # Causal fault boundary: the first Start returns only after its POST and
    # subsequent journal failure; peers have not crossed their Start yet.
    h.workflow.spawn = lambda target: target()
    gateway.release[1].set()
    h.start(retry_limit=3)
    try:
        assert gateway.submitted[1].wait(WAIT)
    finally:
        batch = h.finish()
    assert len(gateway.posts) == 1 and batch["failure_domain"] == "SHARED_CONTROL_FAILURE"
    assert not batch["units"][1]["attempts"]
    if journal == "batch":
        assert batch["journal_persisted"] is False
    else:
        assert batch["outcome"] == "OUTCOME_UNKNOWN"


@pytest.mark.parametrize("state", ["planned", "starting"])
def test_crash_boundary_without_run_answer_never_resubmits(tmp_path, state):
    """R3: an attempt that has no Run never had a RUN.INTENT, so no Job was
    sent: a restart concludes BLOCKED (never resubmits, never latches)."""
    pending = []
    batches, workflow, gateways, _ = rig(tmp_path, spawn_batch=pending.append)
    started = batches.start_batch(with_start(workflow, [one("z2", 1, 2)]))
    batch = batches._batches[started["batch"]["batch_id"]]
    unit = batch["units"][0]
    unit["attempts"].append({"attempt": 1, "state": state, "plan_id": "lost-plan", "run_id": None})
    with batches._lock:
        batches._emit_locked([batches._unit_event(batch, unit, "ATTEMPT.STARTED", "test",
                                                  fields=("attempts",))])
    restarted = ProgrammingBatchCoordinator(workflow, journal_path=tmp_path / "batches.json")
    final = restarted.status_batch(batch["batch_id"])["batch"]
    assert [u["outcome"] for u in final["units"]] == ["BLOCKED", "BLOCKED"]
    assert final["units"][0]["reason"] == "MANAGER_RESTARTED_BEFORE_SUBMISSION"
    assert gateways["z2"].posts == []
    assert restarted._site_block("z2", 1) is None


def test_stop_during_plan_prevents_start_and_does_not_fabricate_cancellation(tmp_path):
    h = Harness(tmp_path, (1,))
    planned, resume = threading.Event(), threading.Event()
    original = h.workflow.plan
    def plan(*args, **kwargs):
        result = original(*args, **kwargs)
        planned.set()
        assert resume.wait(WAIT)
        return result
    h.workflow.plan = plan
    h.start()
    try:
        assert planned.wait(WAIT)
        h.batches.request_stop_batch(h.started["batch"]["batch_id"])
    finally:
        resume.set()
        batch = h.finish()
    assert not h.gateways["z2"].posts
    assert batch["execution_status"] == "STOPPED" and batch["outcome"] == "BLOCKED"
    assert batch["units"][0]["status"] == "SKIPPED"


def test_simultaneous_failures_apply_threshold_before_any_retry(tmp_path):
    h = Harness(tmp_path, (1, 2))
    gateway = h.gateways["z2"]
    gateway.finals.update({1: "failed", 2: "failed"})
    gateway.terminal_barrier = threading.Barrier(2)
    h.start(retry_limit=3, stop_policy={"kind": "failed_sites", "threshold": 1})
    try:
        assert all(e.wait(WAIT) for e in gateway.submitted.values())
    finally:
        batch = h.finish()
    assert len(gateway.posts) == 2 and batch["counts"]["fail"] == 2
    assert all(u["attempts"][0]["retry"]["decision"] == "NO_RETRY" for u in batch["units"])



def test_missing_safe_off_blocks_retry_while_healthy_peer_passes(tmp_path):
    h = Harness(tmp_path, (1, 2))
    gateway = h.gateways["z2"]
    gateway.finals[1] = "failed"
    gateway.safe_off_by_site[1] = False
    h.start(retry_limit=3)
    try:
        assert all(e.wait(WAIT) for e in gateway.submitted.values())
    finally:
        batch = h.finish()
    assert [u["outcome"] for u in batch["units"]] == ["FAIL", "PASS"]
    assert batch["units"][0]["reason"] == "RETRY_NOT_ELIGIBLE_SAFE_OFF_NOT_VERIFIED"
    assert len(gateway.posts) == 2


@pytest.mark.parametrize("retry_limit, decision", [(0, "NO_RETRY"), (1, "RETRY")])
def test_definite_site_fail_in_ppu_error_shape_is_safe_off_verified(tmp_path, retry_limit,
                                                                     decision):
    """WP-07 step 6b: a VERIFY_MISMATCH reported as a PPU Job ``error`` keeps
    the Site Worker's SAFE_OFF, so it is a retry-eligible definite FAIL."""
    h = Harness(tmp_path, (1, 2))
    gateway = h.gateways["z2"]
    gateway.finals[1] = "error"
    gateway.worker_failure_by_site[1] = True
    def before_post(post):
        if post["site_id"] == 1 and any(p["site_id"] == 1 for p in gateway.posts):
            gateway.finals[1] = "success"
            gateway.worker_failure_by_site[1] = False
    gateway.before_post = before_post
    h.start(retry_limit=retry_limit)
    try:
        assert all(e.wait(WAIT) for e in gateway.submitted.values())
    finally:
        batch = h.finish()
    first = batch["units"][0]["attempts"][0]
    assert first["outcome"] == "FAIL" and first["safe_off"] is True
    assert first["retry"] == {"eligible": True, "reason": "DEFINITE_FAIL_SAFE_OFF_VERIFIED",
                              "decision": decision}
    assert batch["units"][1]["outcome"] == "PASS"
    if retry_limit:
        assert batch["units"][0]["outcome"] == "PASS" and len(gateway.posts) == 3
    else:
        assert batch["units"][0]["outcome"] == "FAIL" and len(gateway.posts) == 2


@pytest.mark.parametrize("seal_before_start", [True, False])
def test_sealed_site_cannot_start_or_retry_and_peer_passes(tmp_path, seal_before_start):
    h = Harness(tmp_path, (1, 2))
    gateway = h.gateways["z2"]
    gateway.finals[1] = "failed"
    if seal_before_start:
        gateway.sealed.add(1)
    else:
        gateway.before_post = lambda post: gateway.sealed.add(1) if post["site_id"] == 1 else None
    h.start(retry_limit=3)
    try:
        assert gateway.submitted[2].wait(WAIT)
    finally:
        batch = h.finish()
    assert batch["units"][0]["outcome"] == ("BLOCKED" if seal_before_start else "FAIL")
    assert batch["units"][1]["outcome"] == "PASS"
    assert len(gateway.posts) == (1 if seal_before_start else 2)


@pytest.mark.parametrize('stage', ['readiness', 'plan', 'start'])
@pytest.mark.parametrize('shared_ppu', [False, True])
def test_pre_submit_blocked_lane_cannot_delay_healthy_post(tmp_path, stage, shared_ppu):
    h = Harness(tmp_path, (1, 2), aliases=('z2', 'peer'))
    entered, release = threading.Event(), threading.Event()
    method = {'readiness': 'target_block', 'plan': 'plan', 'start': 'start'}[stage]
    original = getattr(h.workflow, method)

    phase = threading.local()
    if stage == 'start':
        # Make Start synchronously drive its real pre-submit HTTP path, as
        # permitted by the workflow's injected spawn contract. Job observation
        # is also held, so B must POST while A's Start is still blocked.
        h.workflow.spawn = lambda target: target()

    def held(alias, body, **kwargs):
        site = body if stage == 'readiness' else (
            body['site_id'] if stage == 'plan' else h.workflow._plans[body['plan_id']].site)
        if (alias, site) != ('z2', 1):
            assert entered.wait(WAIT), 'establish slow HTTP before healthy dispatch'
        phase.current = stage if (alias, site) == ('z2', 1) else None
        if stage == 'plan':
            # Hold the plan's own Site status read: without admission
            # evidence the plan reads it (WO-2 F2 M2 fallback path).
            kwargs = {**kwargs, 'evidence': None}
        try:
            return original(alias, body, **kwargs)
        finally:
            phase.current = None

    setattr(h.workflow, method, held)
    client = h.workflow.gateway_client_factory(h.workflow._record('z2').endpoint, 5)
    relay = client.relay
    def remote(method, path, **kwargs):
        if (method == 'GET' and path == '/api/status'
                and getattr(phase, 'current', None) == stage):
            entered.set()
            assert release.wait(WAIT), 'test must release slow remote HTTP'
        return relay(method, path, **kwargs)
    client.relay = remote
    peer = h.gateways['z2' if shared_ppu else 'peer']
    h.start([one('z2', 1, 2)] if shared_ppu else [one('z2', 1), one('peer', 2)])
    try:
        assert entered.wait(WAIT)
        assert peer.submitted[2].wait(WAIT), 'healthy POST must precede slow lane release'
        assert not release.is_set() and not h.gateways['z2'].submitted[1].is_set()
        runs = h.workflow._runs.values()
        assert any(r.site == 2 and r.alias == ('z2' if shared_ppu else 'peer') for r in runs)
    finally:
        release.set()
        batch = h.finish()
    assert batch['counts']['pass'] == 2


def test_slow_platform_admission_does_not_delay_other_ppu(tmp_path):
    entered, release = threading.Event(), threading.Event()
    def platform(alias):
        if alias == 'z2':
            entered.set()
            assert release.wait(WAIT)
        else:
            assert entered.wait(WAIT)
    h = Harness(tmp_path, (1,), aliases=('z2', 'peer'), platform_gate=platform)
    h.start([one('z2', 1), one('peer', 1)])
    try:
        assert entered.wait(WAIT)
        assert h.gateways['peer'].submitted[1].wait(WAIT)
        assert not release.is_set() and not h.gateways['z2'].posts
    finally:
        release.set()
        batch = h.finish()
    assert batch['outcome'] == 'PASS'


@pytest.mark.parametrize("count", [1, 2, 8])
def test_batch_wall_clock_is_16_seconds_for_overlapping_sites(tmp_path, monkeypatch, count):
    from datetime import datetime, timezone
    import plasma_manager.programming_batch as module

    class Clock(datetime):
        value = datetime(2026, 11, 16, 12, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.value

    monkeypatch.setattr(module, "datetime", Clock)
    h = Harness(tmp_path, range(1, count + 1))
    gateway = h.gateways["z2"]
    h.start()
    try:
        assert all(event.wait(WAIT) for event in gateway.submitted.values())
        assert gateway.max_active == count
        saved = stored_journal((tmp_path / "batches.json"))["batches"][0]
        assert saved["started_at"] == Clock.value.isoformat()
        assert saved["finished_at"] is None
        assert h.started["batch"]["started_at"] == saved["started_at"]
        Clock.value = datetime(2026, 11, 16, 12, 0, 16, tzinfo=timezone.utc)
    finally:
        batch = h.finish()
    assert batch["counts"]["pass"] == count
    assert (datetime.fromisoformat(batch["finished_at"])
            - datetime.fromisoformat(batch["started_at"])).total_seconds() == 16
    for _ in range(2):
        assert h.batches.status_batch(batch["batch_id"])["batch"]["finished_at"] == batch["finished_at"]
    reloaded = ProgrammingBatchCoordinator(h.workflow, journal_path=tmp_path / "batches.json")
    assert reloaded.status_batch(batch["batch_id"])["batch"]["finished_at"] == batch["finished_at"]
    assert len(gateway.posts) == count


def test_first_pass_reads_each_site_verdict_once_and_rereads_after_a_yield(tmp_path):
    """No yield between the lane's initial Site verdict and its first pass:
    that verdict is not read twice. The Platform gate is still re-read, and
    a Site that waited (RUN_IN_PROGRESS) re-reads both before planning."""
    platform_calls = []
    h = Harness(tmp_path, (1, 2), platform_gate=lambda alias: platform_calls.append(alias))
    calls = []
    original = h.workflow.target_block

    def counted(alias, site, **kwargs):
        calls.append(site)
        return original(alias, site, **kwargs)

    h.workflow.target_block = counted
    h.start([one("z2", 1, 2)])
    batch = h.finish()
    assert batch["counts"]["pass"] == 2
    assert sorted(calls) == [1, 2]                  # was [1, 1, 2, 2]
    assert len(platform_calls) == 3                 # leader verdict + one re-read per lane


def test_job_status_and_b3_deployment_use_one_second_defaults(tmp_path):
    from plasma_manager.programming import BundleProgrammingWorkflow
    import inspect
    defaults = inspect.signature(BundleProgrammingWorkflow.__init__).parameters
    assert defaults["poll_interval_s"].default == 1.0
    assert defaults["job_poll_interval_s"].default == 1.0
    assert inspect.signature(ProgrammingBatchCoordinator.__init__).parameters[
        "poll_interval_s"].default == 0.1


@pytest.mark.parametrize("count", [1, 2, 4, 8])
def test_unsynchronized_eight_ppu_dispatch_preserves_every_job(tmp_path, count):
    aliases = tuple(f"ppu{i}" for i in range(8))
    h = Harness(tmp_path, range(1, count + 1), aliases=aliases)
    h.start([one(alias, *range(1, count + 1)) for alias in aliases])
    try:
        assert all(event.wait(WAIT) for gateway in h.gateways.values()
                   for event in gateway.submitted.values())
        trace = {}
        for alias, gateway in h.gateways.items():
            jobs = [job for command in gateway.commands for job in command["jobs"]]
            assert len(jobs) == count
            assert len({job["job_id"] for job in jobs}) == count
            assert sorted(job["site_id"] for job in jobs) == list(range(1, count + 1))
            assert len(gateway.posts) == count
            trace[alias] = [len(command["jobs"]) for command in gateway.commands]
    finally:
        batch = h.finish()
    assert batch["counts"]["pass"] == 8 * count
    assert batch["counts"]["attempts"] == 8 * count
    print(json.dumps({"sites_per_ppu": count, "command_sizes": trace,
                      "pass": batch["counts"]["pass"]}, sort_keys=True))


def _gate_lane_consumption(h, sites):
    """Hold every Batch lane's run poll until each Site's evidence ACK is done.

    This is the B05 race made deterministic: PPU evidence ACK clears the ACK
    protection while the lane has not yet consumed its terminal Run.
    """
    acked, consumed = [], threading.Event()
    original_ack = h.workflow._ack_terminal_evidence_once
    def ack(run, client):
        original_ack(run, client)
        if isinstance(run.receipt, dict) and run.receipt.get("evidence_ack_pending") is False:
            acked.append(run.run_id)
    h.workflow._ack_terminal_evidence_once = ack
    original_status = h.workflow.run_status
    gateway = h.gateways["z2"]
    def status(alias, run_id):
        if all(gateway.submitted[s].is_set() for s in sites):
            assert consumed.wait(WAIT), "test did not open the lane gate"
        return original_status(alias, run_id)
    h.workflow.run_status = status
    return acked, consumed


def _release_once_all_submitted(gateway):
    """The lane gate closes only when every Site has submitted: a Run that ends
    before that is consumed at once, and there is nothing left to hold."""
    assert all(event.wait(WAIT) for event in gateway.submitted.values())
    for event in gateway.release.values():
        event.set()


@pytest.mark.parametrize("stop", [False, True])
def test_acked_terminal_run_is_held_until_its_lane_consumes_it(tmp_path, monkeypatch, stop):
    from plasma_manager import programming
    monkeypatch.setattr(programming, "MAX_RUNS_RETAINED", 1)
    sites = range(1, 9)
    h = Harness(tmp_path, sites)
    acked, consumed = _gate_lane_consumption(h, sites)
    h.start()
    try:
        _release_once_all_submitted(h.gateways["z2"])
        deadline = time.monotonic() + WAIT
        while len(set(acked)) < 8 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(set(acked)) == 8, "every PPU ACK completed before any lane consumed"
        held = stored_journal(tmp_path / "runs.json", open_only=True)["runs"]
        # ACK retired PPU Status evidence only; the Manager Run is still owned.
        assert {r["run_id"] for r in held} >= set(acked)
        if stop:
            # Stop never cancels committed work nor drops its evidence.
            h.batches.request_stop_batch(h.started["batch"]["batch_id"])
    finally:
        consumed.set()
        batch = h.finish()
    assert batch["outcome"] == "PASS" and batch.get("failure_domain") is None
    assert [u["outcome"] for u in batch["units"]] == ["PASS"] * 8
    assert batch["counts"]["attempts"] == 8 and len(h.gateways["z2"].posts) == 8
    assert all(a["job_id"] and a["safe_off"] is True for u in batch["units"] for a in u["attempts"])
    # Protection ends once the Batch consumed and archived every Run.
    assert not any(r.lane_held for r in h.workflow._runs.values())
    assert stored_journal(tmp_path / "runs.json", open_only=True)["runs"] == []
    day = stored_journal((tmp_path / "batches.json"))["batches"][0]["finished_at"][:10]
    history = h.batches.controller_history(day, limit=1000)["records"]
    archived = {a["job_id"] for rec in history for a in rec.get("attempts", [])}
    assert {a["job_id"] for u in batch["units"] for a in u["attempts"]} <= archived


def test_restart_after_ack_before_lane_consumption_settles_from_held_runs(tmp_path, monkeypatch):
    import shutil
    from plasma_manager import programming
    from plasma_manager.programming import BundleProgrammingWorkflow
    monkeypatch.setattr(programming, "MAX_RUNS_RETAINED", 1)
    sites = range(1, 5)
    h = Harness(tmp_path / "live", sites)
    acked, consumed = _gate_lane_consumption(h, sites)
    h.start()
    try:
        _release_once_all_submitted(h.gateways["z2"])
        deadline = time.monotonic() + WAIT
        while len(set(acked)) < 4 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(set(acked)) == 4
        crashed = tmp_path / "crashed"
        shutil.copytree(tmp_path / "live", crashed)
    finally:
        consumed.set()
        h.finish()
    w = h.workflow
    restarted = BundleProgrammingWorkflow(
        coordinator=w.coordinator, registry=w.registry,
        gateway_client_factory=w.gateway_client_factory, gate=w.gate,
        request_timeout_s=w.request_timeout_s, routes_root=w.routes_root,
        journal_path=crashed / "runs.json", sleep=lambda _s: None,
        spawn=lambda target: target(), poll_interval_s=0.0)
    assert sum(r.lane_held for r in restarted._runs.values()) == 4
    posts = len(h.gateways["z2"].posts)
    recovered = ProgrammingBatchCoordinator(restarted, journal_path=crashed / "batches.json")
    batch = next(iter(recovered._batches.values()))
    # Settled from the durable Runs: never OUTCOME_UNKNOWN, never resent.
    assert [u["outcome"] for u in batch["units"]] == ["PASS"] * 4
    assert len(h.gateways["z2"].posts) == posts
    assert not any(r.lane_held for r in restarted._runs.values())
    assert stored_journal(crashed / "runs.json", open_only=True)["runs"] == []


def test_lane_hold_never_retires_unknown_or_unacknowledged_runs(tmp_path, monkeypatch):
    from plasma_manager import programming
    monkeypatch.setattr(programming, "MAX_RUNS_RETAINED", 1)
    h = Harness(tmp_path, (1, 2), aliases=("z2", "peer"))
    h.gateways["peer"].unknown.add(1)
    original = h.workflow._ack_terminal_evidence_once
    h.workflow._ack_terminal_evidence_once = (
        lambda run, client: None if (run.alias, run.site) == ("z2", 2) else original(run, client))
    h.start([one("z2", 1, 2), one("peer", 1)], retry_limit=3)
    # The ACK z2 keeps pending fills the whole capacity: a later peer is refused.
    assert h.gateways["peer"].submitted[1].wait(WAIT)
    batch = h.finish()
    assert [u["outcome"] for u in batch["units"]] == ["PASS", "PASS", "OUTCOME_UNKNOWN"]
    assert batch.get("failure_domain") is None
    assert len(h.gateways["z2"].posts) == 2 and len(h.gateways["peer"].posts) == 1
    runs = {(r["ppu_alias"], r["site_id"]): r
            for r in stored_journal((tmp_path / "runs.json"))["runs"]}
    # Lane release never makes ACK-pending or UNKNOWN evidence prunable.
    assert runs[("z2", 2)]["receipt"]["evidence_ack_pending"] is True
    assert runs[("peer", 1)]["outcome"] == "OUTCOME_UNKNOWN"
    assert not any(r.lane_held for r in h.workflow._runs.values()
                   if r.outcome not in (None, "OUTCOME_UNKNOWN"))


def test_multi_cycle_retention_boundary_keeps_every_transaction(tmp_path, monkeypatch):
    """B05 shape: 8 Sites x repeated Cycles across tight Run and Batch retention."""
    from plasma_manager import programming, programming_batch
    monkeypatch.setattr(programming, "MAX_RUNS_RETAINED", 1)
    monkeypatch.setattr(programming_batch, "MAX_BATCHES_RETAINED", 1)
    h = Harness(tmp_path, range(1, 9))
    for event in h.gateways["z2"].release.values():
        event.set()
    jobs = []
    for _ in range(3):
        h.done.clear()
        h.start(repeat=3, replace_ic_before_next_cycle=False)
        batch = h.finish()
        assert batch["outcome"] == "PASS" and batch.get("failure_domain") is None
        assert batch["counts"]["pass"] == 8 and batch["counts"]["attempts"] == 24
        jobs += [r["job_id"] for r in h.batches.cycle_records(batch["batch_id"], limit=100)["records"]
                 for r in r.get("attempts", [])]
        assert not any(r.lane_held for r in h.workflow._runs.values())
        assert stored_journal(tmp_path / "runs.json", open_only=True)["runs"] == []
    assert len(jobs) == len(set(jobs)) == 72 == len(h.gateways["z2"].posts)


def test_inflight_ack_is_not_backlog_and_is_never_sent_twice(tmp_path, monkeypatch):
    from plasma_manager import programming
    monkeypatch.setattr(programming, "MAX_RUNS_RETAINED", 1)
    h = Harness(tmp_path, (1, 2))
    gateway = h.gateways["z2"]
    for event in gateway.release.values():
        event.set()
    peer_next = threading.Event()
    before = gateway.before_post
    def post(job):
        if job["site_id"] == 2 and sum(p["site_id"] == 2 for p in gateway.posts) == 1:
            peer_next.set()
        if before:
            before(job)
    gateway.before_post = post
    calls = []
    original = h.workflow._ack_terminal_evidence_once
    def ack(run, client):
        calls.append(run.run_id)
        if run.site == 1:
            # Site 1's first ACK stays in flight until Site 2 starts its next Cycle.
            assert peer_next.wait(3), "an in-flight ACK was counted as backlog"
        original(run, client)
    h.workflow._ack_terminal_evidence_once = ack
    h.start(repeat=2, replace_ic_before_next_cycle=False)
    batch = h.finish()
    assert batch["outcome"] == "PASS" and batch["counts"]["attempts"] == 4
    assert len(calls) == len(set(calls)) == 4
    day = batch["finished_at"][:10]
    del day
    # Each Job's PPU evidence is written once (RUN.EVIDENCE), never twice.
    debug = [line["data"]["evidence"]["job_id"] for line in lines(tmp_path / "runs.json")
             if line["event"] == "RUN.EVIDENCE"]
    assert len(debug) == len(set(debug)) == 4


def test_lost_ack_remains_admission_backlog(tmp_path, monkeypatch):
    from plasma_manager import programming
    monkeypatch.setattr(programming, "MAX_RUNS_RETAINED", 1)
    h = Harness(tmp_path, (1, 2))
    gateway = h.gateways["z2"]
    for event in gateway.release.values():
        event.set()
    h.workflow._ack_terminal_evidence_once = lambda run, client: None  # ACK always lost
    h.start([one("z2", 1)])
    assert h.finish()["outcome"] == "PASS"
    h.done.clear()
    h.start([one("z2", 2)])
    batch = h.finish()
    assert batch["units"][0]["reason"] == "terminal_evidence_ack_backlog"
    assert batch["units"][0]["outcome"] == "BLOCKED" and len(gateway.posts) == 1
