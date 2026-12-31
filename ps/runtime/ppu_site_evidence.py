#!/usr/bin/env python3
"""Copy the raw programmer output of failed Jobs off this PPU, then remove it.

The Site Worker keeps the raw output of every OpenOCD and native programmer run
in ``<state>/openocd-evidence`` and ``<state>/native-evidence``, readable by root
only. Retention removes acknowledged PASS records; everything else stays until an
operator exports and removes it here. Local root CLI: no HTTP, no daemon.

  list     One line of JSON per record. Read-only.
  export   A tar stream of the chosen records on standard output. Its last file,
           SHA256SUMS, is the manifest; a stream without it is not complete.
           Any record can be exported. Read-only.
  remove   Deletes exactly the records of one manifest, else nothing. The hash of
           SHA256SUMS is the operator's confirmation that a checked copy exists:
           the PPU cannot know that. All of this must hold:
             1. a manifest made again from the files here has exactly that hash;
             2. every record is a complete FAIL whose Job the Manager acknowledged
                as FAIL (UNKNOWN, PASS and older records, and a failed attempt of
                a Job that ended as PASS, are export only);
             3. the whole PPU is idle, by the Runtime's own admission gate;
             4. a valid record of operator, time, Jobs and hashes is on the disk.
           Production comes first: a Batch that starts meanwhile is not refused,
           the removal stops. The same command then goes on where it stopped,
           also after a crash.

A choice is a Job ID (all its records) or the name of one record from ``list``.

usage: ppu_site_evidence.py list
       ppu_site_evidence.py export CHOICE... > evidence.tar
       ppu_site_evidence.py remove CHOICE... --manifest-sha256 HASH --operator NAME
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import stat
import sys
import tarfile
import time
from pathlib import Path
from typing import IO, Any, Callable, Iterable, Iterator, Mapping

REMOVAL_SCHEMA = "plasma.ppu.evidence-removal.v1"
MANIFEST = "SHA256SUMS"
#: Folder -> schema of the records that name their Job and result.
STORES = {f"{tool}-evidence": f"plasma.ppu.{tool}-evidence.v2" for tool in ("openocd", "native")}
#: One turn at the admission gate, as for retention (``SiteWorkerCore``).
WINDOW_S = 0.5
BETWEEN_S = 0.02
#: The gate is refused for 5 s after production needed it, and while retention has it.
GATE_WAIT_S = 10.0
_FILE = re.compile(r"(site[0-9]+-[A-Za-z0-9._-]+)\.(json|stdout)")
_JOB_RECORD = re.compile(r"site([1-9][0-9]{0,2})-([A-Za-z0-9][A-Za-z0-9._-]{0,127})-r[1-9][0-9]*")
_PASS_FILE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.log")
FAIL_FILE = "fail.acks"
#: At the end of a line: a power cut may have left a torn one before it.
_ACK_LINE = re.compile(rb"(PASS|FAIL) ([1-9][0-9]{0,2}) ([A-Za-z0-9][A-Za-z0-9._-]{0,127})"
                       rb" ([0-9a-f]{64}) ([0-9]{1,20})\n\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_OPERATOR = re.compile(r"[A-Za-z0-9_.@-]{1,64}")

#: (Site, Job) -> outcome -> time and evidence hash of its last ACK.
Acks = Mapping[tuple[int, str], Mapping[str, tuple[int, str]]]


class Refused(Exception):
    """Nothing (more) is removed."""


def _read(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("NOT_A_REGULAR_FILE")
        return stream.read()


def _sync(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def records(state: Path) -> dict[str, list[str]]:
    """``<folder>/<record>`` -> its files. The ``closed`` folder belongs to retention."""
    found: dict[str, list[str]] = {}
    for folder in STORES:
        try:
            info = (state / folder).lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise Refused(f"EVIDENCE_FOLDER_UNTRUSTED:{folder}")
        for name in os.listdir(state / folder):
            match = _FILE.fullmatch(name)
            if match is not None:
                found.setdefault(f"{folder}/{match[1]}", []).append(f"{folder}/{name}")
    # ``.json`` last: until its raw output is gone, a record still names its Job.
    return {name: sorted(files, reverse=True) for name, files in sorted(found.items())}


def _job(record: str) -> tuple[int, str] | None:
    match = _JOB_RECORD.fullmatch(record.partition("/")[2])
    return None if match is None else (int(match[1]), match[2])


def choose(found: Mapping[str, list[str]], choices: Iterable[str]) -> tuple[dict[str, list[str]], list[str]]:
    """The chosen records, and the choices that match none."""
    chosen: dict[str, list[str]] = {}
    absent = []
    for choice in choices:
        hits = {name: files for name, files in found.items()
                if name == choice or (_job(name) or (0, None))[1] == choice}
        chosen.update(hits)
        if not hits:
            absent.append(choice)
    return dict(sorted(chosen.items())), absent


def acknowledged(folder: Path, jobs: Iterable[tuple[int, str]]) -> dict[tuple[int, str], dict[str, tuple[int, str]]]:
    """What the Runtime told about these Jobs. Each outcome counts only in its own file."""
    wanted: set[tuple[int, str]] = set(jobs)
    out: dict[tuple[int, str], dict[str, tuple[int, str]]] = {}
    with contextlib.suppress(FileNotFoundError):
        for name in sorted(os.listdir(folder)):
            outcome = "FAIL" if name == FAIL_FILE else "PASS" if _PASS_FILE.fullmatch(name) else None
            if outcome is None:
                continue
            fd = os.open(folder / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    continue
                while line := stream.readline(1024):
                    match = _ACK_LINE.search(line)
                    if match is None or match[1].decode("ascii") != outcome:
                        continue
                    key = (int(match[2]), match[3].decode("ascii"))
                    if key in wanted:
                        told = out.setdefault(key, {})
                        told[outcome] = max(told.get(outcome, (0, "")), (int(match[5]), match[4].decode("ascii")))
    return out


def blocker(record: str, files: Mapping[str, bytes], acks: Acks, *, raw: bool = True) -> str | None:
    """Why this record may not be removed; None: it may. ``raw``: also check the output."""
    folder, _, stem = record.partition("/")
    meta, output = f"{record}.json", f"{record}.stdout"
    job = _job(record)
    if job is None:
        return "OLDER_RECORD"
    if set(files) != {meta, output}:
        return "INCOMPLETE"
    try:
        data = json.loads(files[meta])
        if data["schema"] != STORES[folder]:
            return "OLDER_RECORD"
        if data["result"] != "FAIL":
            return "NOT_FAIL"
        captured = data["captured_unix_ns"]
        if ((data["site"], data["job_id"]) != job or type(data["site"]) is not int
                or data["stdout_file"] != f"{stem}.stdout" or data["safe_off_verified"] is not True
                or type(captured) is not int or captured <= 0
                or raw and data["stdout_sha256"] != hashlib.sha256(files[output]).hexdigest()):
            return "DAMAGED"
    except (ValueError, KeyError, TypeError):
        return "DAMAGED"
    told = acks.get(job, {})
    if "PASS" in told:  # an earlier attempt of a good Job, or two answers for one Job
        return "ACK_IS_PASS"
    return None if "FAIL" in told and captured <= told["FAIL"][0] else "NOT_ACKNOWLEDGED"


def listing(state: Path, acks: Path) -> Iterator[dict[str, Any]]:
    found = records(state)
    told = acknowledged(acks, {job for job in map(_job, found) if job is not None})
    for name, files in found.items():
        job, size, result, reason = _job(name), 0, None, None
        try:
            size = sum((state / path).lstat().st_size for path in files)
            meta = {path: _read(state / path) if path.endswith(".json") else b"" for path in files}
            reason = blocker(name, meta, told, raw=False)
            with contextlib.suppress(ValueError, KeyError, TypeError):
                result = str(json.loads(meta[f"{name}.json"])["result"])
        except OSError as exc:
            reason = f"UNREADABLE:{type(exc).__name__}"
        yield {"record": name, "job_id": job and job[1], "site": job and job[0], "result": result,
               "bytes": size, "removable": reason is None, "reason": reason}


def _manifest(hashes: Mapping[str, str]) -> bytes:
    return "".join(f"{hashes[path]}  {path}\n" for path in sorted(hashes)).encode("ascii")


def export(state: Path, choices: Iterable[str], out: IO[bytes]) -> str:
    """Hashes exactly the bytes that it sends. Returns the manifest's own hash."""
    chosen, absent = choose(records(state), choices)
    if absent:
        raise Refused(f"NOT_FOUND:{absent[0]}")
    hashes: dict[str, str] = {}
    with tarfile.open(fileobj=out, mode="w|", format=tarfile.GNU_FORMAT) as archive:
        def add(name: str, data: bytes) -> None:
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o600
            archive.addfile(info, io.BytesIO(data))
        for path in (path for files in chosen.values() for path in files):
            data = _read(state / path)
            add(path, data)
            hashes[path] = hashlib.sha256(data).hexdigest()
        manifest = _manifest(hashes)
        add(MANIFEST, manifest)
    out.flush()
    return hashlib.sha256(manifest).hexdigest()


@contextlib.contextmanager
def _idle(gate: Callable[[], Any], wait_s: float) -> Iterator[Callable[[], bool] | None]:
    """The admission gate of the Runtime; None: the PPU did not become idle in time."""
    until = time.monotonic() + wait_s
    while True:
        with gate() as held:
            if held is not None or time.monotonic() >= until:
                yield held
                return
        time.sleep(0.25)


def _manifest_jobs(manifest: bytes) -> list[tuple[int, str]]:
    """The Jobs of a manifest of complete records, each once; else ValueError."""
    hashes: dict[str, str] = {}
    for line in manifest.decode("ascii").splitlines():
        digest, _, path = line.partition("  ")
        hashes[path] = digest
    names = {path.rpartition(".")[0] for path in hashes}
    jobs = {_job(name) for name in names}
    if (not names or None in jobs or _manifest(hashes) != manifest
            or not all(map(_SHA256.fullmatch, hashes.values()))
            or any(name.partition("/")[0] not in STORES for name in names)
            or set(hashes) != {f"{name}.{kind}" for name in names for kind in ("json", "stdout")}):
        raise ValueError("MANIFEST_DAMAGED")
    return sorted(job for job in jobs if job is not None)


def _once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len(dict(pairs)) != len(pairs):
        raise ValueError("DUPLICATE_KEY")
    return dict(pairs)


def _valid_record(path: Path, digest: str) -> dict[str, Any] | None:
    """The record of a confirmed removal; None: this file proves none.

    It must name the operator, the time and, for exactly the Jobs of its
    manifest, one FAIL ACK each: nothing missing, added, repeated or malformed."""
    try:
        data = json.loads(_read(path), object_pairs_hook=_once)
        manifest, jobs = data["manifest"].encode("ascii"), data["jobs"]
        if (set(data) == {"schema", "operator", "time_unix_s", "manifest_sha256", "manifest", "jobs"}
                and data["schema"] == REMOVAL_SCHEMA and data["manifest_sha256"] == digest
                and hashlib.sha256(manifest).hexdigest() == digest
                and _OPERATOR.fullmatch(data["operator"]) and path.name == f"{digest}-{data['operator']}.json"
                and type(data["time_unix_s"]) is int and data["time_unix_s"] > 0
                and type(jobs) is list
                and all(set(job) == {"site", "job_id", "ack_unix_ns", "ack_evidence_sha256"}
                        and type(job["site"]) is int and type(job["job_id"]) is str
                        and type(job["ack_unix_ns"]) is int and job["ack_unix_ns"] > 0
                        and _SHA256.fullmatch(job["ack_evidence_sha256"]) for job in jobs)
                and sorted((job["site"], job["job_id"]) for job in jobs) == _manifest_jobs(manifest)):
            return data
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def _make_durable(path: Path, digest: str) -> None:
    """Before every removal, not only the first: a record that can be seen may
    still be lost by a power cut, if an earlier call ended before its last sync."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    _sync(path.parent)
    _sync(path.parent.parent)
    if _valid_record(path, digest) is None:
        raise Refused(f"REMOVAL_RECORD_DAMAGED:{path.name}")


def _write_record(path: Path, record: Mapping[str, Any]) -> None:
    staged = path.with_name("removal.tmp")
    staged.unlink(missing_ok=True)
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        json.dump(record, output, sort_keys=True, indent=1)
        output.write("\n")
        output.flush()
        os.fsync(output.fileno())
    os.replace(staged, path)


def _identity(path: Path) -> tuple[int, ...]:
    """Any write, rename or replacement of the file changes this."""
    info = path.lstat()
    return info.st_mode, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def remove(state: Path, acks: Path, choices: Iterable[str], *, manifest_sha256: str, operator: str,
           gate: Callable[[], Any], wait_s: float = GATE_WAIT_S) -> dict[str, Any]:
    if not _OPERATOR.fullmatch(operator or ""):
        raise Refused("OPERATOR_NAME_REQUIRED")
    if not _SHA256.fullmatch(manifest_sha256 or ""):
        raise Refused("MANIFEST_SHA256_REQUIRED")
    folder = state / "evidence-removals"
    folder.mkdir(mode=0o700, exist_ok=True)
    lock = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Refused("REMOVAL_IN_PROGRESS") from None
        return _remove(state, acks, choices, manifest_sha256, operator, gate, wait_s, folder)
    finally:
        os.close(lock)


def _remove(state: Path, acks: Path, choices: Iterable[str], digest: str, operator: str,
            gate: Callable[[], Any], wait_s: float, folder: Path) -> dict[str, Any]:
    chosen, absent = choose(records(state), choices)
    told = acknowledged(acks, {job for job in map(_job, chosen) if job is not None})
    path = folder / f"{digest}-{operator}.json"
    earlier = None
    for name in sorted(os.listdir(folder)):  # of every operator
        if name.startswith(f"{digest}-") and name.endswith(".json"):
            record = _valid_record(folder / name, digest)
            if record is None:
                raise Refused(f"REMOVAL_RECORD_DAMAGED:{name}")  # kept as it is, for a person
            earlier = earlier or record
    before = None if earlier is None else earlier["manifest"].encode("ascii")
    hashes: dict[str, str] = {}
    known: dict[str, tuple[int, ...]] = {}
    for name, files in chosen.items():
        # The slow part, before the gate: the files stay the same ones after it.
        known.update({item: _identity(state / item) for item in files})
        data = {item: _read(state / item) for item in files}
        # What was recorded was a complete FAIL then; a crash may have left a part of it.
        reason = blocker(name, data, told) if before is None else None
        if reason is not None:
            raise Refused(f"{reason}:{name}")
        hashes.update({item: hashlib.sha256(content).hexdigest() for item, content in data.items()})
    manifest = _manifest(hashes)
    if before is None:
        if absent:
            raise Refused(f"NOT_FOUND:{absent[0]}")
        if hashlib.sha256(manifest).hexdigest() != digest:
            raise Refused("MANIFEST_DIFFERS")
    elif not set(manifest.splitlines()) <= set(before.splitlines()):
        raise Refused("MANIFEST_DIFFERS")
    left = [item for files in chosen.values() for item in files]
    if left and not os.path.lexists(path):
        with _idle(gate, wait_s) as held:  # a busy PPU: not even a record
            if held is None:
                raise Refused("PPU_BUSY")
        _write_record(path, {
            "schema": REMOVAL_SCHEMA, "operator": operator, "time_unix_s": int(time.time()),
            "manifest_sha256": digest, "manifest": (before or manifest).decode("ascii"),
            "jobs": earlier["jobs"] if earlier is not None else [
                {"site": site, "job_id": job, "ack_unix_ns": told[site, job]["FAIL"][0],
                 "ack_evidence_sha256": told[site, job]["FAIL"][1]} for site, job in sorted(told)]})
    if left:
        _make_durable(path, digest)
    done = 0
    try:
        asked = False
        while left and not asked:
            with _idle(gate, wait_s) as held:
                until = time.monotonic() + WINDOW_S
                while left:
                    if held is None or not held():
                        asked = True  # somebody needs the PPU: stop, do not come back
                        break
                    if time.monotonic() >= until:
                        break
                    # Only the file whose bytes were confirmed leaves. No reading here:
                    # whoever needs the PPU waits for one step, not for a slow disk read.
                    if _identity(state / left[0]) != known[left[0]]:
                        raise Refused(f"FILE_CHANGED:{left[0]}:removed={done}")
                    os.unlink(state / left.pop(0))
                    done += 1
            time.sleep(BETWEEN_S)
    finally:
        for name in sorted({name.partition("/")[0] for name in hashes}):
            _sync(state / name)
    return {"result": "INTERRUPTED" if left else "REMOVED", "removed_files": done,
            "left_files": len(left), "record": str(path)}


def main(argv: list[str], *, state: Path = Path("/var/lib/plasma-site-worker"),
         acks: Path | None = None, gate: Callable[[], Any] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ppu_site_evidence.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    for name in ("export", "remove"):
        command = commands.add_parser(name)
        command.add_argument("choices", nargs="+", metavar="CHOICE")
    command.add_argument("--manifest-sha256", required=True)
    command.add_argument("--operator", required=True)
    args = parser.parse_args(argv)
    if gate is None:
        if os.geteuid() != 0:
            print("SITE_EVIDENCE_REQUIRES_ROOT", file=sys.stderr)
            return 77
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import ppu_site_worker as worker
        import ppu_site_worker_service as service
        acks = service.EVIDENCE_ACKS

        def gate() -> Any:
            return worker.runtime_idle_gate(service.RUNTIME_CONTROL)
    assert acks is not None
    try:
        if args.command == "list":
            for item in listing(state, acks):
                print(json.dumps(item, sort_keys=True))
            return 0
        if args.command == "export":
            if sys.stdout.isatty():
                print("EXPORT_NEEDS_A_FILE_OR_PIPE", file=sys.stderr)
                return 64
            digest = export(state, args.choices, sys.stdout.buffer)
            print(f"manifest_sha256={digest}", file=sys.stderr)
            return 0
        out = remove(state, acks, args.choices, manifest_sha256=args.manifest_sha256,
                     operator=args.operator, gate=gate, wait_s=GATE_WAIT_S)
    except (Refused, OSError) as exc:
        print(json.dumps({"result": "REFUSED", "error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(out, sort_keys=True))
    return 0 if out["result"] == "REMOVED" else 75


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
