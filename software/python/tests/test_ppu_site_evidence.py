"""#1870 Part B: export, confirmation and removal of FAIL evidence. Host-only:
fake programmer edge; real records, Runtime, control socket and admission gate."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import threading
import time

import pytest

from plasma_core.errors import ErrorCode, PlasmaError
from plasma_server import site_manager

from .test_ppu_log_retention import Store, change, day, enough_space, ppu  # noqa: F401
from .test_receipt_end_of_life import started

import ppu_site_evidence as tool  # noqa: E402  (path set by the Worker tests)

SHA = "b" * 64


@contextlib.contextmanager
def idle():
    yield lambda: True


@contextlib.contextmanager
def busy():
    yield None


class Ppu(Store):
    """The state folder of a Worker with both programmers."""
    def __init__(self, tmp_path, tool_name="openocd"):
        self.state = tmp_path / "state"
        self.state.mkdir()
        super().__init__(tmp_path, tool_name, evidence_dir=self.state / f"{tool_name}-evidence")
        self.root = self.state / f"{tool_name}-evidence"

    def fail(self, *jobs, ack=True):
        for job in jobs:
            self.job(job, "FAIL")
            if ack:
                self.ack_fail(job)

    def ack_fail(self, job, site=2, moment=None):
        with (self.acks / "fail.acks").open("a") as stream:
            stream.write(f"FAIL {site} {job} {SHA} {moment or time.time_ns()}\n")

    def export(self, *choices):
        out = io.BytesIO()
        digest = tool.export(self.state, choices, out)
        out.seek(0)
        with tarfile.open(fileobj=out) as archive:
            files = {item.name: archive.extractfile(item).read() for item in archive}
        assert list(files)[-1] == "SHA256SUMS"
        assert hashlib.sha256(files["SHA256SUMS"]).hexdigest() == digest
        return digest, files

    def remove(self, *choices, digest, operator="gordon", gate=idle, wait_s=0.0):
        return tool.remove(self.state, self.acks, choices, manifest_sha256=digest,
                           operator=operator, gate=gate, wait_s=wait_s)

    def files(self):
        return {path.relative_to(self.state).as_posix(): path.read_bytes()
                for path in self.state.glob("*-evidence/**/*") if path.is_file()}

    def recorded(self):
        return sorted((self.state / "evidence-removals").glob("*.json"))

    def refused(self, *choices, match, **options):
        before = self.files()
        with pytest.raises(tool.Refused, match=match):
            self.remove(*choices, **options)
        assert self.files() == before and self.recorded() == []


def test_export_changes_nothing_and_a_checked_copy_can_be_removed(tmp_path):
    unit = Ppu(tmp_path)
    unit.fail("job-1", "job-2", "job-3")
    before = unit.files()
    digest, copy = unit.export("job-1", "job-2")
    assert unit.files() == before
    manifest = copy.pop("SHA256SUMS").decode()
    assert copy == {name: data for name, data in before.items() if "job-3" not in name}
    assert manifest == "".join(f"{hashlib.sha256(copy[name]).hexdigest()}  {name}\n" for name in sorted(copy))
    assert unit.export("job-2", "job-1")[0] == digest          # the order does not matter
    answer = unit.remove("job-1", "job-2", digest=digest)
    assert (answer["result"], answer["removed_files"], answer["left_files"]) == ("REMOVED", 4, 0)
    assert unit.files() == {name: data for name, data in before.items() if "job-3" in name}
    [path] = unit.recorded()
    record = json.loads(path.read_text())
    assert str(path) == answer["record"] and path.stat().st_mode & 0o777 == 0o600
    assert record["operator"] == "gordon" and record["manifest"] == manifest
    assert abs(record["time_unix_s"] - time.time()) < 60
    assert [(job["site"], job["job_id"], job["ack_evidence_sha256"]) for job in record["jobs"]] == [
        (2, "job-1", SHA), (2, "job-2", SHA)]
    # Asked again: nothing is left, and that is not an error.
    assert unit.remove("job-1", "job-2", digest=digest)["result"] == "REMOVED"


def test_the_manifest_is_a_normal_sha256sum_file(tmp_path):
    unit = Ppu(tmp_path)
    unit.fail("job-1")
    _digest, copy = unit.export("job-1")
    for name, data in copy.items():
        path = tmp_path / "copy" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    checked = subprocess.run(["sha256sum", "-c", "--strict", "SHA256SUMS"], cwd=tmp_path / "copy")
    assert checked.returncode == 0


def test_all_attempts_of_a_job_and_both_programmers_belong_together(tmp_path):
    (tmp_path / "n").mkdir()
    unit = Ppu(tmp_path)
    unit.fail("job-1", "job-1")
    native = Store(tmp_path / "n", "native", evidence_dir=unit.state / "native-evidence")
    native.root = unit.state / "native-evidence"
    native.job("job-1", "FAIL")
    unit.ack_fail("job-1")
    digest, copy = unit.export("job-1")
    assert len(copy) == 7 and {name.split("/")[0] for name in copy} == {
        "openocd-evidence", "native-evidence", "SHA256SUMS"}
    one = next(name for name in copy if name.endswith("-r2.json"))[:-5]
    assert len(unit.export(one)[1]) == 3                       # one record by its name
    assert unit.remove("job-1", digest=digest)["removed_files"] == 6
    assert unit.files() == {}


def test_an_added_changed_or_missing_file_or_a_wrong_hash_removes_nothing(tmp_path):
    unit = Ppu(tmp_path)
    unit.fail("job-1", "job-2")
    digest, _copy = unit.export("job-1")
    unit.refused("job-1", digest="0" * 64, match="MANIFEST_DIFFERS")
    unit.refused("job-1", "job-2", digest=digest, match="MANIFEST_DIFFERS")
    unit.refused("job-2", digest=digest, match="MANIFEST_DIFFERS")
    unit.refused("job-1", "job-9", digest=digest, match="NOT_FOUND:job-9")
    for bad in ("", "x", digest.upper(), digest + "0"):
        unit.refused("job-1", digest=bad, match="MANIFEST_SHA256_REQUIRED")
    for bad in ("", "a b", "../x", "x" * 65):
        unit.refused("job-1", digest=digest, operator=bad, match="OPERATOR_NAME_REQUIRED")
    unit.fail("job-1")                                         # one more attempt since the export
    unit.refused("job-1", digest=digest, match="MANIFEST_DIFFERS")
    digest, _copy = unit.export("job-1")
    [raw] = unit.root.glob("site2-job-1-r2.stdout")
    whole = raw.read_bytes()
    raw.write_bytes(whole + b"x")
    unit.refused("job-1", digest=digest, match="DAMAGED")
    raw.unlink()
    unit.refused("job-1", digest=digest, match="INCOMPLETE")
    raw.write_bytes(whole)
    assert unit.remove("job-1", digest=digest)["result"] == "REMOVED"


@pytest.mark.parametrize("spoil,reason", [
    (lambda s, p: change(p, result="UNKNOWN"), "NOT_FAIL"),
    (lambda s, p: change(p, result="PASS"), "NOT_FAIL"),
    (lambda s, p: change(p, schema="plasma.ppu.openocd-evidence.v1"), "OLDER_RECORD"),
    (lambda s, p: change(p, schema="plasma.ppu.native-evidence.v2"), "OLDER_RECORD"),
    (lambda s, p: change(p, safe_off_verified=False), "DAMAGED"),
    (lambda s, p: change(p, job_id="job-2"), "DAMAGED"),
    (lambda s, p: change(p, site=1), "DAMAGED"),
    (lambda s, p: change(p, stdout_sha256="0" * 64), "DAMAGED"),
    (lambda s, p: change(p, stdout_file="other.stdout"), "DAMAGED"),
    (lambda s, p: p.write_text("{"), "DAMAGED"),
    (lambda s, p: p.write_text("[]"), "DAMAGED"),
    (lambda s, p: p.write_bytes(b"\xff"), "DAMAGED"),
    (lambda s, p: p.unlink(), "INCOMPLETE"),
    (lambda s, p: change(p, captured_unix_ns=time.time_ns() + 10**12), "NOT_ACKNOWLEDGED"),
    (lambda s, p: (s.acks / "fail.acks").unlink(), "NOT_ACKNOWLEDGED"),
    (lambda s, p: (s.acks / "fail.acks").write_text(f"FAIL 1 job-1 {SHA} {time.time_ns()}\n"), "NOT_ACKNOWLEDGED"),
    (lambda s, p: (s.acks / "fail.acks").write_text(f"FAIL 2 job-1 {SHA}"), "NOT_ACKNOWLEDGED"),
    (lambda s, p: (s.acks / "fail.acks").write_text(f"PASS 2 job-1 {SHA} {time.time_ns()}\n"), "NOT_ACKNOWLEDGED"),
    (lambda s, p: ((s.acks / "fail.acks").unlink(), s.ack(text=f"FAIL 2 job-1 {SHA} {time.time_ns()}\n")),
     "NOT_ACKNOWLEDGED"),
    (lambda s, p: (s.acks / "fail.acks").write_text(f"FAIL 2 job-10 {SHA} {time.time_ns()}\n"), "NOT_ACKNOWLEDGED"),
    (lambda s, p: (s.acks / "fail.acks").write_text(f"FAIL 2 job-1 {SHA[1:]} {time.time_ns()}\n"), "NOT_ACKNOWLEDGED"),
    (lambda s, p: ((s.acks / "fail.acks").unlink(), s.ack("job-1")), "ACK_IS_PASS"),
    (lambda s, p: s.ack("job-1"), "ACK_IS_PASS"),
    (lambda s, p: s.ack("job-1", moment=1), "ACK_IS_PASS"),
    (lambda s, p: (s.acks / "fail.acks").write_text(f"BLOCKED 2 job-1 {SHA} {time.time_ns()}\n"), "NOT_ACKNOWLEDGED"),
], ids=["unknown", "pass", "v1", "other-tool", "no-safe-off", "other-job", "other-site", "other-hash",
        "other-file", "torn", "not-a-record", "not-text", "no-metadata", "ack-is-older", "no-ack",
        "ack-of-other-site", "torn-ack", "pass-in-fail-file", "fail-in-pass-file", "ack-of-other-job",
        "malformed-ack", "pass-ack-only", "both-acks", "older-pass-ack", "blocked-ack"])
def test_everything_else_is_export_only(tmp_path, spoil, reason):
    unit = Ppu(tmp_path)
    unit.fail("job-1", "job-2")
    [path] = unit.root.glob("site2-job-1-*.json")
    spoil(unit, path)
    unit.ack_fail("job-2")
    digest, copy = unit.export("job-1", "job-2")               # with the hash of exactly these files
    assert copy
    unit.refused("job-1", "job-2", digest=digest, match=f"{reason}:openocd-evidence/site2-job-1-r1")
    shown = {item["job_id"]: item for item in tool.listing(unit.state, unit.acks)}
    assert shown["job-2"]["removable"] is True and shown["job-2"]["reason"] is None
    # ``list`` does not read the output itself: another hash is found by ``remove``.
    if not (path.exists() and b"0" * 64 in path.read_bytes()):
        assert (shown["job-1"]["removable"], shown["job-1"]["reason"]) == (False, reason)


def test_links_foreign_files_older_records_and_closed_ones_are_never_taken(tmp_path):
    unit = Ppu(tmp_path)
    unit.fail("job-1")
    outside = tmp_path / "outside"
    outside.write_text("keep")
    (unit.root / "site2-job-5-r1.json").symlink_to(outside)
    (unit.root / "site2-job-5-r1.stdout").symlink_to(outside)
    (unit.root / "retention.json").write_text("{}")
    (unit.root / "notes.txt").write_text("x")
    for suffix in ("json", "stdout"):
        (unit.root / f"site2-abcd_f12.{suffix}").write_text("{}")
    (unit.root / "closed/2026-01-01").mkdir(parents=True)
    (unit.root / "closed/2026-01-01/site2-job-7-r1.json").write_text("{}")
    unit.ack_fail("job-5")
    assert [item["record"].split("/")[1] for item in tool.listing(unit.state, unit.acks)] == [
        "site2-abcd_f12", "site2-job-1-r1", "site2-job-5-r1"]
    for choice in ("job-5",):
        with pytest.raises(OSError):
            unit.export(choice)
        with pytest.raises(OSError):
            unit.remove(choice, digest="0" * 64)
    for choice in ("job-7", "retention", "../outside", "closed/2026-01-01/site2-job-7-r1", ""):
        with pytest.raises(tool.Refused, match="NOT_FOUND"):
            unit.export(choice)
    old = "openocd-evidence/site2-abcd_f12"
    unit.refused(old, digest=unit.export(old)[0], match="OLDER_RECORD")
    assert outside.read_text() == "keep"
    unit.root.chmod(0o755)
    with pytest.raises(tool.Refused, match="UNTRUSTED"):
        unit.export("job-1")
    unit.root.chmod(0o700)
    unit.root.rename(tmp_path / "moved")
    unit.root.symlink_to(tmp_path / "moved")
    with pytest.raises(tool.Refused, match="UNTRUSTED"):
        unit.export("job-1")


def test_a_busy_ppu_removes_and_records_nothing(tmp_path):
    unit = Ppu(tmp_path)
    unit.fail("job-1")
    digest, _copy = unit.export("job-1")
    unit.refused("job-1", digest=digest, gate=busy, match="PPU_BUSY")


def test_a_second_removal_waits_its_turn(tmp_path):
    unit = Ppu(tmp_path)
    unit.fail("job-1")
    digest, _copy = unit.export("job-1")

    @contextlib.contextmanager
    def second():
        with pytest.raises(tool.Refused, match="REMOVAL_IN_PROGRESS"):
            unit.remove("job-1", digest=digest)
        yield lambda: True
    assert unit.remove("job-1", digest=digest, gate=second)["result"] == "REMOVED"


def test_a_file_that_changes_at_the_last_moment_stays(tmp_path):
    unit = Ppu(tmp_path)
    unit.fail("job-1")
    digest, _copy = unit.export("job-1")
    [raw] = unit.root.glob("*.stdout")
    turns = []

    @contextlib.contextmanager
    def gate():
        turns.append(1)
        if len(turns) == 2:                                    # the first turn only looks
            raw.write_bytes(b"changed")
        yield lambda: True
    with pytest.raises(tool.Refused, match="FILE_CHANGED"):
        unit.remove("job-1", digest=digest, gate=gate)
    assert len(unit.files()) == 2


class Crash(BaseException):
    pass


def test_a_crash_at_every_step_leaves_the_files_or_the_record_and_can_go_on(tmp_path, monkeypatch):
    """Every call that changes the disk is the last one once."""
    calls = ("replace", "unlink", "fsync", "open")
    crashed = 0
    for step in range(1, 60):
        root = tmp_path / str(step)
        root.mkdir()
        unit = Ppu(root)
        unit.fail("job-1", "job-2")
        digest, copy = unit.export("job-1", "job-2")
        done = []
        with monkeypatch.context() as patch:
            for name in calls:
                def die(*args, _real=getattr(os, name), **kwargs):
                    done.append(1)
                    if len(done) == step:
                        raise Crash
                    return _real(*args, **kwargs)
                patch.setattr(tool.os, name, die)
            try:
                unit.remove("job-1", "job-2", digest=digest)
            except Crash:
                crashed += 1
            else:
                break
        left = unit.files()
        assert all(copy[name] == data for name, data in left.items())
        if len(left) < 4:                                      # something left: it was recorded first
            [path] = unit.recorded()
            assert json.loads(path.read_text())["manifest_sha256"] == digest
        answer = unit.remove("job-1", "job-2", digest=digest)
        assert answer["result"] == "REMOVED" and unit.files() == {}
        assert len(unit.recorded()) == 1
    assert crashed > 20


def test_after_an_interruption_only_what_was_confirmed_leaves(tmp_path):
    unit = Ppu(tmp_path)
    unit.fail("job-1", "job-2")
    digest, _copy = unit.export("job-1", "job-2")
    confirmed = set(unit.files())
    asked = []

    @contextlib.contextmanager
    def one_file():
        asked.clear()
        yield lambda: asked.append(1) or len(asked) <= 1
    answer = unit.remove("job-1", "job-2", digest=digest, gate=one_file)
    assert (answer["result"], answer["removed_files"], answer["left_files"]) == ("INTERRUPTED", 1, 3)
    (unit.acks / "fail.acks").unlink()                         # proven before; nothing asks for it again
    unit.job("job-1", "FAIL")                                  # but a new record was never confirmed
    before = unit.files()
    with pytest.raises(tool.Refused, match="MANIFEST_DIFFERS"):
        unit.remove("job-1", "job-2", digest=digest)
    assert unit.files() == before
    for name in set(before) - confirmed:
        (unit.state / name).unlink()
    assert unit.remove("job-1", "job-2", digest=digest, operator="second")["result"] == "REMOVED"
    assert [json.loads(path.read_text())["operator"] for path in unit.recorded()] == ["gordon", "second"]


def journal(unit, digest, operator="gordon"):
    folder = unit.state / "evidence-removals"
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder / f"{digest}-{operator}.json"


@pytest.mark.parametrize("damage", [
    lambda d: "", lambda d: "{", lambda d: "[]", lambda d: json.dumps({**d, "manifest": "other"}),
    lambda d: json.dumps({**d, "schema": "x"}), lambda d: json.dumps({**d, "operator": "other"}),
    lambda d: json.dumps({**d, "manifest_sha256": "0" * 64}), lambda d: json.dumps({**d, "jobs": []}),
    lambda d: json.dumps({key: value for key, value in d.items() if key != "time_unix_s"}),
], ids=["empty", "torn", "list", "manifest", "schema", "operator", "digest", "no-jobs", "no-time"])
def test_a_damaged_record_of_the_same_name_stops_everything_while_all_files_are_there(tmp_path, damage):
    unit = Ppu(tmp_path)
    unit.fail("job-1")
    digest, _copy = unit.export("job-1")
    asked = []

    @contextlib.contextmanager
    def one_look():                                            # leaves a valid record and all files
        asked.append(1)
        yield (lambda: True) if len(asked) == 1 else None
    assert unit.remove("job-1", digest=digest, gate=one_look)["removed_files"] == 0
    path = journal(unit, digest)
    path.write_text(damage(json.loads(path.read_text())))
    found, before = path.read_bytes(), unit.files()
    for _ in range(2):
        with pytest.raises(tool.Refused, match="REMOVAL_RECORD_DAMAGED"):
            unit.remove("job-1", digest=digest)
    assert unit.files() == before and path.read_bytes() == found
    # Another operator does not get past it either.
    with pytest.raises(tool.Refused, match="REMOVAL_RECORD_DAMAGED"):
        unit.remove("job-1", digest=digest, operator="second")
    assert unit.files() == before and unit.recorded() == [path]


def without(data, key):
    return {name: value for name, value in data.items() if name != key}


def with_job(data, **change):
    return {**data, "jobs": [{**data["jobs"][0], **change}, *data["jobs"][1:]]}


SPOILED = {
    "the-reviewed-case": lambda d: {**d, "time_unix_s": -1, "jobs": [{}]},
    "time-zero": lambda d: {**d, "time_unix_s": 0},
    "time-negative": lambda d: {**d, "time_unix_s": -1},
    "time-bool": lambda d: {**d, "time_unix_s": True},
    "time-float": lambda d: {**d, "time_unix_s": 1.5},
    "time-text": lambda d: {**d, "time_unix_s": "1"},
    "extra-field": lambda d: {**d, "more": 1},
    "jobs-null": lambda d: {**d, "jobs": None},
    "jobs-dict": lambda d: {**d, "jobs": {}},
    "job-empty": lambda d: {**d, "jobs": [{}, d["jobs"][1]]},
    "job-text": lambda d: {**d, "jobs": ["job-1", d["jobs"][1]]},
    "job-missing": lambda d: {**d, "jobs": d["jobs"][:1]},
    "job-added": lambda d: {**d, "jobs": [*d["jobs"], {**d["jobs"][0], "job_id": "job-3"}]},
    "job-twice": lambda d: {**d, "jobs": [*d["jobs"], d["jobs"][0]]},
    "job-twice-one-missing": lambda d: {**d, "jobs": [d["jobs"][0]] * 2},
    "job-id-other": lambda d: with_job(d, job_id="job-9"),
    "job-id-malformed": lambda d: with_job(d, job_id="../job-1"),
    "job-id-number": lambda d: with_job(d, job_id=1),
    "site-other": lambda d: with_job(d, site=3),
    "site-zero": lambda d: with_job(d, site=0),
    "site-text": lambda d: with_job(d, site="2"),
    "site-float": lambda d: with_job(d, site=2.0),
    "ack-time-zero": lambda d: with_job(d, ack_unix_ns=0),
    "ack-time-negative": lambda d: with_job(d, ack_unix_ns=-5),
    "ack-time-bool": lambda d: with_job(d, ack_unix_ns=True),
    "ack-time-float": lambda d: with_job(d, ack_unix_ns=1e18),
    "ack-time-null": lambda d: with_job(d, ack_unix_ns=None),
    "ack-hash-short": lambda d: with_job(d, ack_evidence_sha256=SHA[1:]),
    "ack-hash-long": lambda d: with_job(d, ack_evidence_sha256=SHA + "b"),
    "ack-hash-newline": lambda d: with_job(d, ack_evidence_sha256=SHA + "\n"),
    "ack-hash-upper": lambda d: with_job(d, ack_evidence_sha256=SHA.upper()),
    "ack-hash-null": lambda d: with_job(d, ack_evidence_sha256=None),
    "job-extra-field": lambda d: with_job(d, more=1),
    **{f"no-{key}": lambda d, key=key: {**d, "jobs": [without(d["jobs"][0], key), *d["jobs"][1:]]}
       for key in ("site", "job_id", "ack_unix_ns", "ack_evidence_sha256")},
    "duplicate-key": lambda d: json.dumps(d).replace('"time_unix_s":', '"time_unix_s": 1, "time_unix_s":'),
}


@pytest.mark.parametrize("resume", [False, True], ids=["all-files", "resume"])
@pytest.mark.parametrize("spoil", SPOILED.values(), ids=SPOILED)
def test_a_record_that_does_not_prove_exactly_its_jobs_stops_every_operator(tmp_path, spoil, resume):
    unit = Ppu(tmp_path)
    unit.fail("job-1", "job-2")
    digest, _copy = unit.export("job-1", "job-2")
    asked = []

    @contextlib.contextmanager
    def gate():                                                # idle for the record, then for 0 or 1 file
        yield lambda: asked.append(1) or len(asked) <= resume
    assert unit.remove("job-1", "job-2", digest=digest, gate=gate)["removed_files"] == resume
    path = journal(unit, digest)
    good, before = path.read_bytes(), unit.files()
    bad = spoil(json.loads(good))
    path.write_text(bad if isinstance(bad, str) else json.dumps(bad))
    found = path.read_bytes()
    for operator in ("gordon", "second"):
        with pytest.raises(tool.Refused, match="REMOVAL_RECORD_DAMAGED"):
            unit.remove("job-1", "job-2", digest=digest, operator=operator)
    assert unit.files() == before and path.read_bytes() == found and unit.recorded() == [path]
    path.write_bytes(good)                                     # only the damage was in the way
    assert unit.remove("job-1", "job-2", digest=digest)["result"] == "REMOVED"
    assert unit.files() == {}


@pytest.mark.parametrize("text", [
    "", "x\n", f"{SHA}  openocd-evidence/site2-job-1-r1.json\n",
    f"{SHA}  other/site2-job-1-r1.json\n{SHA}  other/site2-job-1-r1.stdout\n",
    f"{SHA}  openocd-evidence/site2-old.json\n{SHA}  openocd-evidence/site2-old.stdout\n",
    f"{SHA[1:]}  openocd-evidence/site2-job-1-r1.json\n{SHA}  openocd-evidence/site2-job-1-r1.stdout\n",
    f"{SHA}  openocd-evidence/site2-job-1-r1.json\n" * 2 + f"{SHA}  openocd-evidence/site2-job-1-r1.stdout\n",
    f"{SHA}  openocd-evidence/site2-job-1-r1.json\n{SHA}  openocd-evidence/site2-job-1-r1.stdout",
], ids=["empty", "torn", "half-record", "foreign-folder", "older-name", "hash", "line-twice", "no-last-newline"])
def test_a_manifest_that_is_not_one_of_this_tool_names_no_jobs(text):
    with pytest.raises(ValueError):
        tool._manifest_jobs(text.encode())


def test_a_link_in_place_of_the_record_is_refused(tmp_path):
    unit = Ppu(tmp_path)
    unit.fail("job-1")
    digest, _copy = unit.export("job-1")
    journal(unit, digest).symlink_to(tmp_path / "nothing")
    with pytest.raises(tool.Refused, match="REMOVAL_RECORD_DAMAGED"):
        unit.remove("job-1", digest=digest)
    assert len(unit.files()) == 2


def test_the_record_is_synced_before_any_file_leaves_on_every_run(tmp_path, monkeypatch):
    """A power cut keeps only what was synced: the record, its name in its folder
    and the folder's own name. Also after a crash between rename and sync, on
    every later run, and for every operator."""
    unit = Ppu(tmp_path)
    unit.fail("job-1", "job-2")
    digest, _copy = unit.export("job-1", "job-2")
    folder, synced, crash = unit.state / "evidence-removals", [], []
    real_fsync, real_unlink, real_replace = os.fsync, os.unlink, os.replace

    def fsync(fd):
        real_fsync(fd)
        info = os.fstat(fd)
        synced.append((info.st_dev, info.st_ino))

    def replace(source, target):
        real_replace(source, target)
        if crash:
            raise Crash

    def unlink(path, *args, **kwargs):
        if "site2-" in str(path):
            for needed in (journal(unit, digest, operator), folder, unit.state):
                info = needed.stat()
                assert (info.st_dev, info.st_ino) in synced, needed
        return real_unlink(path, *args, **kwargs)
    monkeypatch.setattr(tool.os, "fsync", fsync)
    monkeypatch.setattr(tool.os, "replace", replace)
    monkeypatch.setattr(tool.os, "unlink", unlink)

    @contextlib.contextmanager
    def one_file():
        asked = []
        yield lambda: asked.append(1) or len(asked) <= 1
    operator = "gordon"
    crash.append(1)
    with pytest.raises(Crash):
        unit.remove("job-1", "job-2", digest=digest)
    crash.clear()
    assert len(unit.files()) == 4 and journal(unit, digest).exists()
    for operator in ("gordon", "gordon", "second"):
        synced.clear()                                         # as after a restart
        assert unit.remove("job-1", "job-2", digest=digest, operator=operator,
                           gate=one_file)["removed_files"] == 1
    first, second = (tool._valid_record(journal(unit, digest, name), digest) for name in ("gordon", "second"))
    assert first["manifest"] == second["manifest"] and first["jobs"] == second["jobs"]


def test_a_record_that_cannot_be_synced_removes_nothing(tmp_path, monkeypatch):
    unit = Ppu(tmp_path)
    unit.fail("job-1")
    digest, _copy = unit.export("job-1")
    real = os.fsync
    for bad in (1, 2, 3, 4):                                   # new record, record again, folder, state
        calls = []

        def fsync(fd):
            calls.append(1)
            if len(calls) == bad:
                raise OSError(5, "Input/output error")
            return real(fd)
        with monkeypatch.context() as patch:
            patch.setattr(tool.os, "fsync", fsync)
            with pytest.raises(OSError):
                unit.remove("job-1", digest=digest)
        assert len(unit.files()) == 2
        for path in unit.recorded():
            path.unlink()


def test_a_damaged_record_of_a_removal_confirms_nothing(tmp_path):
    unit = Ppu(tmp_path)
    unit.fail("job-1")
    digest, _copy = unit.export("job-1")
    folder = unit.state / "evidence-removals"
    folder.mkdir(mode=0o700)
    (folder / f"{digest}-x.json").write_text(json.dumps(
        {"schema": tool.REMOVAL_SCHEMA, "manifest": "something else"}))
    [raw] = unit.root.glob("*.stdout")
    raw.unlink()
    with pytest.raises(tool.Refused, match="REMOVAL_RECORD_DAMAGED"):
        unit.remove("job-1", digest=digest)
    (folder / f"{digest}-x.json").unlink()
    with pytest.raises(tool.Refused, match="INCOMPLETE"):
        unit.remove("job-1", digest=digest)


# --- with the real Runtime -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_runtime_tells_a_verified_fail_ack_for_good(tmp_path):
    async with started(tmp_path) as batch:
        output = batch.manager.output
        output.evidence_acks = tmp_path / "acks"
        failed, blocked, passed = batch.job(), batch.job(), batch.job()
        await batch.run(failed, ack=None)
        with pytest.raises(ValueError):
            await batch.ack(failed, "FAIL", debug_evidence_sha256="bad")
        assert not output.evidence_acks.exists()
        assert await batch.ack(failed, "FAIL") == "ACKNOWLEDGED"
        assert await batch.ack(failed, "FAIL") == "EXPIRED"
        await batch.run(blocked, ack="BLOCKED")
        await batch.run(passed, ack="PASS")
        told = tool.acknowledged(output.evidence_acks, {(1, job.job_id) for job in (failed, blocked, passed)})
        assert {key: set(value) for key, value in told.items()} == {
            (1, failed.job_id): {"FAIL"}, (1, passed.job_id): {"PASS"}}
        assert (output.evidence_acks / "fail.acks").read_text().count("\n") == 1
        # Neither the age limit nor the Worker's retention looks at this file.
        assert output.expired_evidence_acks(time.time() + 400 * 86400) == [
            output.evidence_acks / f"{day(time.time())}.log"]


def failed_jobs(unit, count):
    """FAIL records in the store of the Worker of this real Runtime."""
    state = unit.store.root.parent
    folder = state / "openocd-evidence"
    unit.store.root.rename(folder)
    unit.store.adapter.evidence_dir = unit.store.root = folder
    jobs = [f"failed-{number}" for number in range(count)]
    for job in jobs:
        unit.store.job(job, "FAIL")
    with (unit.store.acks / "fail.acks").open("a") as stream:
        for job in jobs:
            stream.write(f"FAIL 2 {job} {SHA} {time.time_ns()}\n")
    return state, jobs, tool.export(state, jobs, io.BytesIO())


@pytest.mark.asyncio
async def test_only_an_idle_ppu_and_not_beside_a_batch(tmp_path):
    async with ppu(tmp_path) as unit:
        state, jobs, digest = failed_jobs(unit, 3)

        def remove(wait_s):
            return tool.remove(state, unit.store.acks, jobs, manifest_sha256=digest,
                               operator="gordon", gate=unit.gate, wait_s=wait_s)
        with pytest.raises(tool.Refused, match="PPU_BUSY"):    # the Batch holds its Reservation
            await asyncio.to_thread(remove, 0.0)
        assert len(list(unit.store.root.glob("site2-failed-*"))) == 6
        unit.batch.release()                                   # retention pauses for 5 s now
        answer = await asyncio.to_thread(remove, tool.GATE_WAIT_S)
        assert (answer["result"], answer["removed_files"]) == ("REMOVED", 6)
        assert list(unit.store.root.glob("site2-done-*"))      # the PASS record is not ours
        assert await unit.clean() is True and unit.store.closed()


@pytest.mark.asyncio
async def test_a_batch_that_starts_meanwhile_is_not_refused_and_the_rest_leaves_later(tmp_path, monkeypatch):
    async with ppu(tmp_path) as unit:
        state, jobs, digest = failed_jobs(unit, 30)
        unit.batch.release()
        unit.manager._retention_not_before = 0
        began, loop = asyncio.Event(), asyncio.get_running_loop()
        real = os.unlink

        def slow(path, *args, **kwargs):
            if "site2-failed" in str(path):
                loop.call_soon_threadsafe(began.set)
                time.sleep(0.02)
            return real(path, *args, **kwargs)
        monkeypatch.setattr(tool.os, "unlink", slow)

        def remove():
            return tool.remove(state, unit.store.acks, jobs, manifest_sha256=digest,
                               operator="gordon", gate=unit.gate, wait_s=0.6)
        work = asyncio.create_task(asyncio.to_thread(remove))
        await asyncio.wait_for(began.wait(), 10)
        asked = time.monotonic()
        await asyncio.to_thread(unit.batch.acquire)            # raises if it is refused
        assert time.monotonic() - asked < 2
        answer = await work
        assert answer["result"] == "INTERRUPTED" and 0 < answer["left_files"] < 60
        left = len(list(unit.store.root.glob("site2-failed-*")))
        assert left == answer["left_files"]
        assert await unit.batch.run(unit.batch.job(1)) == "success"
        assert len(list(unit.store.root.glob("site2-failed-*"))) == left
        with pytest.raises(PlasmaError):                       # and the gate is still the Batch's
            unit.manager.hold_for_retention(lambda: None)
        unit.batch.release()
        unit.manager._retention_not_before = 0
        monkeypatch.setattr(tool.os, "unlink", real)
        answer = await asyncio.to_thread(remove)
        assert (answer["result"], answer["removed_files"]) == ("REMOVED", left)


@pytest.mark.asyncio
@pytest.mark.parametrize("size,read_s,unlink_s", [(64 * 1024 ** 2, 0.0, 0.0), (4096, 4.0, 0.0), (4096, 0.0, 1.0)],
                         ids=["large-output", "slow-read", "slow-delete"])
async def test_a_batch_waits_for_one_deletion_only_never_for_a_read(tmp_path, monkeypatch, size, read_s, unlink_s):
    async with ppu(tmp_path) as unit:
        state, jobs, digest = failed_jobs(unit, 3)
        for job in jobs:                                       # the same records with a real, large output
            [meta] = unit.store.root.glob(f"site2-{job}-r1.json")
            data = os.urandom(1024) * (size // 1024)
            meta.with_suffix(".stdout").write_bytes(data)
            change(meta, stdout_sha256=hashlib.sha256(data).hexdigest(), stdout_bytes=size)
        digest = tool.export(state, jobs, open(os.devnull, "wb"))
        unit.batch.release()
        unit.manager._retention_not_before = 0
        held, began, loop = [], asyncio.Event(), asyncio.get_running_loop()
        real_read, real_unlink = tool._read, os.unlink

        @contextlib.contextmanager
        def gate():
            with unit.gate() as inside:
                held.append(inside is not None)
                try:
                    yield inside
                finally:
                    held.append(False)

        def read(path):
            assert not (held and held[-1])                     # no evidence is read inside the gate
            if ".stdout" in path.name and "failed-0" in path.name:
                time.sleep(read_s)
            return real_read(path)

        def unlink(path, *args, **kwargs):
            if "site2-failed" in str(path):
                loop.call_soon_threadsafe(began.set)
                time.sleep(unlink_s)
            return real_unlink(path, *args, **kwargs)
        monkeypatch.setattr(tool, "_read", read)
        monkeypatch.setattr(tool.os, "unlink", unlink)
        work = asyncio.create_task(asyncio.to_thread(
            lambda: tool.remove(state, unit.store.acks, jobs, manifest_sha256=digest,
                                operator="gordon", gate=gate, wait_s=0.6)))
        if read_s:
            await asyncio.sleep(0.5)                           # while it still reads
        else:
            await asyncio.wait_for(began.wait(), 20)
        asked = time.monotonic()
        await asyncio.to_thread(unit.batch.acquire)            # raises if it is refused
        waited = time.monotonic() - asked
        assert waited < unlink_s + 1
        assert await unit.batch.run(unit.batch.job(1)) == "success"
        with contextlib.suppress(tool.Refused):                # PPU_BUSY: it had not begun to remove
            assert (await work)["result"] in ("INTERRUPTED", "REMOVED")


@pytest.mark.asyncio
async def test_the_known_limit_a_deletion_that_hangs_longer_than_the_runtime_waits(tmp_path, monkeypatch):
    """Nothing can stop a system call that hangs in the disk. After 3 s the
    Reservation is refused, as for retention: that Batch does not start, no Job
    has run, and the next Reservation works."""
    async with ppu(tmp_path) as unit:
        state, jobs, digest = failed_jobs(unit, 2)
        unit.batch.release()
        unit.manager._retention_not_before = 0
        began, loop, real = asyncio.Event(), asyncio.get_running_loop(), os.unlink
        limit = site_manager.RETENTION_WAIT_S

        def hang(path, *args, **kwargs):
            if "site2-failed" in str(path):
                loop.call_soon_threadsafe(began.set)
                time.sleep(limit + 1.5)
            return real(path, *args, **kwargs)
        monkeypatch.setattr(tool.os, "unlink", hang)
        work = asyncio.create_task(asyncio.to_thread(
            lambda: tool.remove(state, unit.store.acks, jobs, manifest_sha256=digest,
                                operator="gordon", gate=unit.gate, wait_s=0.6)))
        await asyncio.wait_for(began.wait(), 10)
        with pytest.raises(PlasmaError) as refused:
            await asyncio.to_thread(unit.batch.acquire)
        assert refused.value.code is ErrorCode.PPU_BUSY
        answer = await work
        assert (answer["result"], answer["removed_files"]) == ("INTERRUPTED", 1)
        await asyncio.to_thread(unit.batch.acquire)
        assert await unit.batch.run(unit.batch.job(1)) == "success"


# --- the command ----------------------------------------------------------------------------

def test_the_command_line(tmp_path, capsys, monkeypatch):
    unit = Ppu(tmp_path)
    unit.fail("job-1")
    options = {"state": unit.state, "acks": unit.acks, "gate": idle}
    assert tool.main(["list"], **options) == 0
    [line] = capsys.readouterr().out.splitlines()
    assert json.loads(line) == {
        "record": "openocd-evidence/site2-job-1-r1", "job_id": "job-1", "site": 2, "result": "FAIL",
        "bytes": sum(map(len, unit.files().values())), "removable": True, "reason": None}
    out = tmp_path / "evidence.tar"
    with out.open("wb") as stream, monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", io.TextIOWrapper(stream))
        assert tool.main(["export", "job-1"], **options) == 0
        sys.stdout.flush()
    digest = capsys.readouterr().err.strip().partition("=")[2]
    with tarfile.open(out) as archive:
        assert hashlib.sha256(archive.extractfile("SHA256SUMS").read()).hexdigest() == digest
    command = ["remove", "job-1", "--operator", "gordon", "--manifest-sha256"]
    assert tool.main([*command, "0" * 64], **options) == 1
    assert "MANIFEST_DIFFERS" in capsys.readouterr().err and unit.files()
    monkeypatch.setattr(tool, "GATE_WAIT_S", 0.3)
    assert tool.main([*command, digest], **{**options, "gate": busy}) == 1
    capsys.readouterr()
    for missing in (["remove", "job-1", "--operator", "x"], ["remove", "job-1", "--manifest-sha256", digest],
                    ["remove"], ["export"], []):
        with pytest.raises(SystemExit):
            tool.main(missing, **options)
    capsys.readouterr()
    assert tool.main([*command, digest], **options) == 0
    assert json.loads(capsys.readouterr().out)["result"] == "REMOVED" and unit.files() == {}


@pytest.mark.skipif(os.geteuid() == 0, reason="checks the refusal without root")
def test_without_root_the_command_does_nothing(tmp_path, capsys):
    assert tool.main(["list"]) == 77
    assert "REQUIRES_ROOT" in capsys.readouterr().err


def test_a_stream_that_is_cut_has_no_manifest(tmp_path):
    unit = Ppu(tmp_path)
    unit.fail("job-1")

    class Cut(io.BytesIO):
        def write(self, data):
            raise BrokenPipeError
    with pytest.raises(OSError):
        tool.export(unit.state, ["job-1"], Cut())


def test_reading_beside_the_worker_does_not_disturb_it(tmp_path):
    unit = Ppu(tmp_path)
    unit.fail("job-1")
    stop = threading.Event()

    def look():
        while not stop.is_set():
            list(tool.listing(unit.state, unit.acks))
    reader = threading.Thread(target=look)
    reader.start()
    for number in range(40):
        unit.job(f"busy-{number}", "PASS")
    stop.set()
    reader.join(10)
    assert len(unit.files()) == 82
