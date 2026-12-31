from __future__ import annotations

import asyncio
import errno
import json
import os
import re
import shutil
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .errors import ErrorCode, PlasmaError
from .models import (ErrorDetail, JobResult, iso_now, job_id_timestamp, validate_job_id,
                     validate_site_id)
from .enums import JobState, Operation


def atomic_write_bytes(path: Path, data: bytes, *, sync_parent: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if sync_parent and os.name == "nt":
            from .windows_state import replace

            replace(temporary, path)  # write-through rename of the flushed file
        else:
            temporary.replace(path)
            if sync_parent:
                _fsync_directory(path.parent)
    except OSError as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise PlasmaError(
            ErrorCode.OUTPUT_WRITE_FAILED,
            f"failed to write output file: {path}",
            original_exception=exc,
        ) from exc


def atomic_write_json(path: Path, value: dict[str, Any], *, sync_parent: bool = False) -> None:
    data = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    atomic_write_bytes(path, data, sync_parent=sync_parent)


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


PRUNING_PREFIX = ".pruned-"  # an acknowledged Receipt being deleted
DIAGNOSTICS_PREFIX = ".diag-"  # files kept of an acknowledged FAIL; not a Receipt
CLEANUP_PER_SCAN = 512
#: ACK lines wait this long for a Site Worker; evidence it never saw acknowledged stays.
EVIDENCE_ACK_DAYS = 30
#: Free space of a real PPU: a warning, and no new Job. Provisional.
STORAGE_WARNING_BYTES = 5 * 1024 ** 3
STORAGE_FLOOR_BYTES = 1024 ** 3


#: Lines a log holds in memory while its disk does not answer. An INFO line
#: beyond the first limit is given up and counted; WARNING and ERROR lines have
#: the second one. The decisions they explain are in the Job and Reservation files.
LOG_LINES_HELD = 512
LOG_LINES_HELD_IMPORTANT = 1024


class _LogFile:
    """Appends lines in order. ``add`` never waits for the disk: a thread of the
    event loop's own pool writes, one append at a time, and lines that arrive
    meanwhile go out together. Without an event loop the caller writes."""

    def __init__(self, path: Path, lost_line: Callable[[int], str]) -> None:
        self.path = path
        self._lost_line = lost_line
        self._turn = threading.Condition()  # never held during a write
        self._held: list[str] = []
        self._lost = 0
        self._added = self._ended = 0
        self._writing = self._called = False
        self._failure: OSError | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def add(self, line: str, *, important: bool) -> None:
        with suppress(RuntimeError):
            self._loop = asyncio.get_running_loop()
        with self._turn:
            if len(self._held) >= (LOG_LINES_HELD_IMPORTANT if important else LOG_LINES_HELD):
                self._lost += 1
                return
            self._held.append(line)
            self._added += 1
            if self._called or self._writing:
                return
            self._called = self._loop is not None
        if self._loop is not None:
            try:
                self._loop.call_soon_threadsafe(self._hand_over)
                return
            except RuntimeError:  # that loop has ended
                self._loop = None
        self.flush()

    def _target(self) -> Path:
        """The file of the next append; only the one writing thread asks."""
        return self.path

    def _hand_over(self) -> None:
        try:
            asyncio.get_running_loop().run_in_executor(None, self._write)
        except RuntimeError:  # shutting down: the closing flush writes them
            with self._turn:
                self._called = False

    def _write(self) -> None:
        with self._turn:
            self._called = False
            if self._writing:
                return
            self._writing = True
        while True:
            with self._turn:
                lines, self._held = self._held, []
                lost, self._lost = self._lost, 0
                if not lines and not lost:
                    self._writing = False
                    self._turn.notify_all()
                    return
            text = "".join(lines) + (self._lost_line(lost) if lost else "")
            failure = None
            try:
                with self._target().open("a", encoding="utf-8") as stream:
                    stream.write(text)
            except OSError as exc:
                failure = exc
            with self._turn:
                self._ended += len(lines)
                if failure is not None:
                    self._failure = failure
                    if not lines:  # only the count is left: tell it with the next line
                        self._lost += lost
                        self._writing = False
                        self._turn.notify_all()
                        return
                    self._lost += lost + len(lines)
                self._turn.notify_all()

    def flush(self) -> None:
        """Every line added before this call is on the disk, or this raises."""
        with self._turn:
            wanted = self._added
        self._write()
        with self._turn:
            self._turn.wait_for(lambda: self._ended >= wanted)
            failure, self._failure = self._failure, None
        if failure is not None:
            raise failure


DAY_FOLDER = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
#: The names this logger gives: the file in use and its numbered parts, no copy.
SERVER_LOG_NAME = re.compile(r"server\.log(\.[1-9][0-9]*)?\Z")
#: A longer ``server.log`` goes on in a new file, so that no single file, which
#: is never removed while in use, can hold more than a part of the limit.
SERVER_LOG_PART_BYTES = 64 * 1024 * 1024
#: Files one maintenance pass may remove: a wrong clock cannot empty the store at once.
SERVER_LOG_REMOVALS = 8


def _utc_day(moment: float | None = None) -> str:
    when = datetime.now(timezone.utc) if moment is None else datetime.fromtimestamp(moment, timezone.utc)
    return when.strftime("%Y-%m-%d")


class _DailyLogFile(_LogFile):
    """``<root>/<UTC day>/server.log``: the folder tells the age of its lines."""

    def __init__(self, root: Path, lost_line: Callable[[int], str]) -> None:
        self._root = root
        super().__init__(root / _utc_day() / "server.log", lost_line)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _target(self) -> Path:
        path = self._root / _utc_day() / "server.log"
        if path != self.path:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.path = path
        with suppress(FileNotFoundError):
            if path.stat().st_size >= SERVER_LOG_PART_BYTES:
                part = 1
                while path.with_name(f"server.log.{part}").exists():
                    part += 1
                path.rename(path.with_name(f"server.log.{part}"))
        return path


class ServerEventLogger:
    def __init__(self, root: Path) -> None:
        self._root = root
        self._file = _DailyLogFile(root, lambda lost: (
            f"{iso_now()} WARNING log_lines_lost count={lost}\n"))

    @property
    def path(self) -> Path:
        return self._file.path

    def expired(self, *, max_days: float, max_bytes: int, now: float | None) -> list[Path]:
        """The oldest files past the age or the size limit. Never the file in
        use, nor anything this logger did not name."""
        oldest_day = "" if now is None else _utc_day(now - max_days * 86400)
        files = []
        for folder in self._root.iterdir():
            if DAY_FOLDER.match(folder.name) and folder.is_dir() and not folder.is_symlink():
                for path in folder.iterdir():
                    if SERVER_LOG_NAME.match(path.name) and path.is_file() and not path.is_symlink():
                        info = path.stat()
                        files.append((folder.name, info.st_mtime_ns, path, info.st_size))
        used = sum(size for *_, size in files)
        out: list[Path] = []
        for day, _changed, path, size in sorted(files):
            if len(out) >= SERVER_LOG_REMOVALS or day >= oldest_day and used <= max_bytes:
                break
            if path != self.path:
                out.append(path)
                used -= size
        return out

    def remove(self, path: Path) -> None:
        if path == self.path:
            return
        path.unlink(missing_ok=True)
        # The writer may be about to use the folder of today.
        if DAY_FOLDER.match(path.parent.name) and path.parent != self.path.parent:
            with suppress(OSError):  # other files keep the folder
                path.parent.rmdir()

    def event(self, level: str, event: str, **fields: Any) -> None:
        values = " ".join(f"{key}={value!r}" for key, value in fields.items() if value is not None)
        try:
            self._file.add(f"{iso_now()} {level.upper():<5} {event} {values}".rstrip() + "\n",
                           important=level.upper() != "INFO")
        except OSError as exc:
            raise self._failed(exc) from exc

    def flush(self) -> None:
        """Blocks: only for a thread, or where nothing else is served any more."""
        try:
            self._file.flush()
        except OSError as exc:
            raise self._failed(exc) from exc

    def _failed(self, exc: OSError) -> PlasmaError:
        return PlasmaError(ErrorCode.OUTPUT_WRITE_FAILED, f"failed to write server log: {self.path}",
                           original_exception=exc)


JOB_EVENTS_FILE = "events.jsonl"


class JobEventLogger:
    """One Job's diagnostic trail, kept inside its Receipt directory.

    Living there gives it the Receipt's own retention, capacity limit
    and unacknowledged-evidence protection.
    """

    def __init__(self, directory: Path, site_id: int, job_id: str) -> None:
        validate_job_id(job_id)
        validate_site_id(site_id)
        self.path = directory / JOB_EVENTS_FILE
        self.site_id = site_id
        self.job_id = job_id
        self._file = _LogFile(self.path, lambda lost: self._line(
            "log_lines_lost", "WARNING", {"count": lost}))

    def _line(self, event: str, level: str, fields: dict[str, Any]) -> str:
        record = {
            "timestamp": iso_now(),
            "level": level.upper(),
            "event": event,
            "job_id": self.job_id,
            "site_id": self.site_id,
            **{key: value for key, value in fields.items() if value is not None},
        }
        return json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"

    def event(self, event: str, *, level: str = "INFO", **fields: Any) -> None:
        try:
            self._file.add(self._line(event, level, fields), important=level.upper() != "INFO")
        except OSError as exc:
            raise self._failed(exc) from exc

    async def written(self) -> None:
        """The trail so far is on the disk, or this raises. STATUS goes on."""
        try:
            await asyncio.to_thread(self._file.flush)
        except OSError as exc:
            raise self._failed(exc) from exc

    def _failed(self, exc: OSError) -> PlasmaError:
        return PlasmaError(ErrorCode.OUTPUT_WRITE_FAILED, f"failed to write job log for {self.job_id}",
                           original_exception=exc)


@dataclass(slots=True)
class ReceiptUse:
    """What one look at every open Receipt found; admissions decide on it."""

    names: set[str]  # open Receipts with a Job state
    used: int
    diagnostics: int
    max_receipts: int
    max_storage_bytes: int
    free_bytes: int | None = None  # of the disk; None: not a real PPU

    def disk_full(self, required_bytes: int) -> bool:
        return self.free_bytes is not None and self.free_bytes - required_bytes < STORAGE_FLOOR_BYTES

    def full(self, *, admission: bool, required_bytes: int) -> bool:
        return (len(self.names) + self.diagnostics + int(admission) > self.max_receipts
                or self.used + required_bytes > self.max_storage_bytes)


@dataclass(slots=True)
class OutputManager:
    root: Path
    abnormal_ttl_days: float = 30
    max_receipts: int = 10000
    max_storage_bytes: int = 1024 * 1024 * 1024
    # Receipts the Manager has not acknowledged, and the size and age of kept
    # FAIL diagnostics. The store is scanned at startup and by the periodic
    # maintenance only; admission and Status cost O(live receipts).
    _live: set[str] | None = field(default=None, init=False, repr=False, compare=False)
    _diagnostics: dict[str, tuple[float, int]] = field(
        default_factory=dict, init=False, repr=False, compare=False)
    # Acknowledged by an earlier release, left over by the bound of one scan.
    _unmigrated: list[str] = field(default_factory=list, init=False, repr=False, compare=False)
    # Told once per directory: damaged diagnostics are logged, never isolated.
    on_diagnostics_error: Callable[[str, OSError], None] | None = field(
        default=None, repr=False, compare=False)
    _reported: set[str] = field(default_factory=set, init=False, repr=False, compare=False)
    # Told once per start: a Job state that was left as it is (#2024 F5).
    on_unrecovered: Callable[[str, str], None] | None = field(default=None, repr=False, compare=False)
    # Where a verified PASS ACK is told to the Site Worker (#1870); None: no Worker.
    evidence_acks: Path | None = field(default=None, repr=False, compare=False)
    _controller_time: float | None = field(default=None, init=False, repr=False, compare=False)
    # The Receipt an ACK is ending in its thread; leaves only after _live has.
    _ending: set[str] = field(default_factory=set, init=False, repr=False, compare=False)
    _loose_bytes: int = field(default=0, init=False, repr=False, compare=False)
    unreadable_error: str | None = field(default=None, init=False, repr=False, compare=False)
    # Receipts whose entries could not be read (names; never removed here).
    unreadable: set[str] = field(default_factory=set, init=False, repr=False, compare=False)

    # Receipts begun while a thread lists the store: that list may miss them.
    _begun: set[str] | None = field(default=None, init=False, repr=False, compare=False)

    def job_directory(self, job_id: str) -> Path:
        """Where this Job writes. From here on it holds a Receipt."""
        validate_job_id(job_id)
        for known in (self._live, self._begun):
            if known is not None:
                known.add(job_id)
        return self.root / job_id

    def holds_receipt(self, job_id: str) -> bool:
        """From memory: complete for everything this Runtime wrote or listed."""
        if self._live is None:
            return self.has_record(job_id)
        return job_id in self._live

    def write_state(self, job_id: str, data: dict[str, Any]) -> Path:
        path = self.job_directory(job_id) / "job_state.json"
        atomic_write_json(path, data)
        return path

    def write_result(self, result: JobResult) -> Path:
        path = self.job_directory(result.job_id) / "result.json"
        atomic_write_json(path, result.to_dict())
        return path

    # Identity and state remain in both files for the independently readable
    # checkpoint and torn-write detection. Only equal terminal data is elided.
    _TERMINAL_RESULT_FIELDS = (
        "created_at", "started_at", "image_size", "image_sha256",
        "attempt_history", "retry_exhausted", "error",
    )

    def write_terminal(self, state: dict[str, Any], result: JobResult) -> None:
        payload = result.to_dict()
        for key in self._TERMINAL_RESULT_FIELDS:
            if key in state and key in payload and state[key] == payload[key]:
                del state[key]
        self.write_state(result.job_id, state)
        self.write_result(result)

    # The Runtime answers STATUS on its event loop, so a slow disk must not be
    # waited for there. Each call returns only once its files are durable.
    async def write_state_off_loop(self, job_id: str, data: dict[str, Any]) -> None:
        await asyncio.to_thread(self.write_state, job_id, data)
        self.job_directory(job_id)  # a scan during the write may have missed it

    async def write_terminal_off_loop(self, state: dict[str, Any], result: JobResult) -> None:
        await asyncio.to_thread(self.write_terminal, state, result)

    async def acknowledge_off_loop(self, ppu_id: str, site_id: int, job_id: str,
                                   **ack: Any) -> str:
        return await asyncio.to_thread(self.acknowledge_evidence, ppu_id, site_id, job_id, **ack)

    def terminal_receipt(self, job_id: str) -> dict[str, Any]:
        validate_job_id(job_id)
        directory = self.root / job_id
        state = json.loads((directory / "job_state.json").read_text())
        result = json.loads((directory / "result.json").read_text())
        if (state.get("job_id") != job_id or result.get("job_id") != job_id
                or state.get("site_id") != result.get("site_id")
                or state.get("operation") != result.get("operation")
                or state.get("state") != result.get("state")
                or not JobState(state["state"]).terminal):
            raise ValueError("inconsistent terminal receipt")
        for key in self._TERMINAL_RESULT_FIELDS:
            if key in result:
                state.setdefault(key, result[key])
        return {**state, "result": result}

    def _note_unreadable(self, name: str, exc: OSError) -> None:
        """One Receipt that cannot be read is neither absent nor acknowledged.

        It is kept, counted and its Job ID stays refused; ``SiteManager`` then
        isolates the PPU. An unreadable store is not one Receipt: it raises.
        """
        if isinstance(exc, FileNotFoundError):
            raise exc
        os.scandir(self.root).close()
        self.unreadable.add(name)
        self.unreadable_error = errno.errorcode.get(exc.errno or 0, type(exc).__name__)

    def has_record(self, name: str, file: str = "") -> bool:
        try:
            return (self.root / name / file).exists()
        except OSError as exc:
            self._note_unreadable(name, exc)
            return True

    def acknowledge_evidence(self, ppu_id: str, site_id: int, job_id: str, *,
                             verified_outcome: str, safe_off_verified: bool,
                             debug_evidence_sha256: str) -> str:
        """The Manager holds this evidence durably, so the Receipt ends here.

        Custody only: it proves no SAFE_OFF, opens no Site, ends no isolation
        and changes no result.

        EXPIRED: nothing is held for the ID (a repeated ACK, or never here)."""
        validate_site_id(site_id)
        ack = {"ppu_id": ppu_id, "site_id": site_id, "job_id": job_id,
               "verified_outcome": verified_outcome, "safe_off_verified": safe_off_verified,
               "debug_evidence_sha256": debug_evidence_sha256}
        validate_job_id(job_id)
        if not self.has_record(job_id):
            return "EXPIRED"
        self._require_ack(job_id, ack)
        self._controller_time = job_id_timestamp(job_id) or self._controller_time
        if verified_outcome in ("PASS", "FAIL"):
            self._tell_evidence_ack(verified_outcome, site_id, job_id, debug_evidence_sha256)
        self._end_receipt(job_id, verified_outcome != "PASS"
                          or os.environ.get("PLASMA_M0_TIMING") == "1", sync=True)
        return "ACKNOWLEDGED"

    def _tell_evidence_ack(self, outcome: str, site_id: int, job_id: str, digest: str) -> None:
        """One line per verified ACK. The Site Worker may give up its own
        evidence of a PASS only because of this line, never because a Receipt
        is absent. A lost line only keeps that evidence, so no fsync is needed.

        A FAIL has its own file, which the Worker never reads and which has no
        age limit: an operator may remove such evidence much later
        (``ppu_site_evidence.py``)."""
        if self.evidence_acks is None:
            return
        with suppress(OSError):
            self.evidence_acks.mkdir(exist_ok=True)
            name = f"{_utc_day()}.log" if outcome == "PASS" else "fail.acks"
            with (self.evidence_acks / name).open("a", encoding="ascii") as stream:
                stream.write(f"{outcome} {site_id} {job_id} {digest} {time.time_ns()}\n")

    def expired_evidence_acks(self, now: float | None) -> list[Path]:
        if self.evidence_acks is None or now is None or not self.evidence_acks.is_dir():
            return []
        oldest_day = _utc_day(now - EVIDENCE_ACK_DAYS * 86400)
        return [path for path in self.evidence_acks.glob("*.log")
                if DAY_FOLDER.match(path.stem) and path.stem < oldest_day]

    def _require_ack(self, job_id: str, ack: dict[str, Any]) -> None:
        """The ACK must be complete and name exactly this terminal Job."""
        digest, safe_off = ack["debug_evidence_sha256"], ack["safe_off_verified"]
        if (ack["verified_outcome"] not in {"PASS", "FAIL", "BLOCKED"} or type(safe_off) is not bool
                or ack["verified_outcome"] == "PASS" and not safe_off
                or not isinstance(digest, str) or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)):
            raise ValueError("verified durable Controller evidence is required")
        job = self.terminal_receipt(job_id)
        if (ack["job_id"] != job_id or ack["site_id"] != job["site_id"]
                or type(ack["ppu_id"]) is not str
                or ack["ppu_id"] != (job.get("job_binding") or {}).get("ppu_id")):
            raise ValueError("terminal evidence ACK identity mismatch")
        if ack["verified_outcome"] == "PASS" and job["state"] != "success":
            raise ValueError("PASS confirmation requires a successful terminal Job")

    def _end_receipt(self, job_id: str, keep_diagnostics: bool, *, sync: bool) -> None:
        """One atomic rename ends the Receipt; a crash after it only leaves
        files that the next scan deletes, or keeps as diagnostics."""
        source = self.root / job_id
        target = self.root / (DIAGNOSTICS_PREFIX + job_id)
        if keep_diagnostics and target.exists():  # an earlier Job with this ID
            self._remove_diagnostics(target.name)
            keep_diagnostics = not target.exists()
        if not keep_diagnostics:
            target = self.root / (PRUNING_PREFIX + job_id)
            with suppress(OSError):
                shutil.rmtree(target)
        self._ending.add(job_id)
        try:
            if os.name == "nt":
                from .windows_state import replace

                replace(source, target, replace_existing=False)
            else:
                os.rename(source, target)
                if sync:
                    _fsync_directory(self.root)
            if self._live is not None:
                self._live.discard(job_id)
        finally:
            self._ending.discard(job_id)
        if keep_diagnostics:
            self._note_diagnostics(target)
        else:
            with suppress(OSError):
                shutil.rmtree(target)

    def _note_diagnostics(self, directory: Path) -> None:
        """Diagnostics never block a Job: damaged ones are logged and left out."""
        try:
            changed = directory.stat().st_mtime
            self._diagnostics[directory.name] = (changed, 0)  # it still expires
            with os.scandir(directory) as files:
                size = sum(entry.stat(follow_symlinks=False).st_size for entry in files)
            self._diagnostics[directory.name] = (changed, size)
        except OSError as exc:
            self._report_diagnostics(directory.name, exc)

    def _report_diagnostics(self, name: str, exc: OSError) -> None:
        if name not in self._reported and self.on_diagnostics_error is not None:
            self._reported.add(name)
            self.on_diagnostics_error(name, exc)

    def _remove_diagnostics(self, name: str) -> int:
        """Bytes given up. A failed removal is retried by the next scan."""
        try:
            shutil.rmtree(self.root / name)
        except OSError as exc:
            self._report_diagnostics(name, exc)
        return self._diagnostics.pop(name, (0.0, 0))[1]

    def _migrate_acknowledged(self, name: str) -> bool:
        """End a Receipt that an earlier release acknowledged but kept.

        An ACK file alone proves nothing: it must be complete and match the
        Job's own terminal result. Anything else stays an open Receipt. A
        non-canonical ID (Package Action) is never touched.
        """
        directory = self.root / name
        retired = (directory / "retired-receipt.json").is_file()
        if job_id_timestamp(name) is None or not (
                retired or (directory / "manager-evidence-ack.json").is_file()):
            return False
        try:
            if any(child.is_dir() or child.is_symlink() for child in directory.iterdir()):
                return False
            if retired:  # its result was checked and removed by that release
                record = json.loads((directory / "retired-receipt.json").read_text())
                ack = record["ack"]
                if (record["job_id"] != name or ack["job_id"] != name
                        or ack["safe_off_verified"] is not True
                        or ack["verified_outcome"] not in {"PASS", "FAIL"}
                        or len(ack["debug_evidence_sha256"]) != 64):
                    return False
            else:
                ack = json.loads((directory / "manager-evidence-ack.json").read_text())
                self._require_ack(name, ack)
        except (FileNotFoundError, ValueError, KeyError, TypeError, AttributeError):
            return False  # incomplete or not matching; other OSErrors isolate
        self._end_receipt(name, not retired and ack["verified_outcome"] != "PASS", sync=False)
        return True

    def pending_evidence_ids(self) -> list[str]:
        """Persisted receipts without a Manager ACK (O(live receipts))."""
        self._ensure_receipt_index()
        return [name for name in sorted(self._live) if self.has_record(name, "job_state.json")]

    def _index_receipts(self) -> None:
        self._begun = set()
        try:
            live, loose = self._list_receipts()
            live |= self._begun
            self._live, self._loose_bytes = live, loose
            live |= self._begun  # begun between the last two steps
        finally:
            self._begun = None

    def _list_receipts(self) -> tuple[set[str], int]:
        live: set[str] = set()
        # In place: a Job may measure the store meanwhile and must not see it emptier.
        kept: set[str] = set()
        self._unmigrated = []
        loose = migrated = 0
        with os.scandir(self.root) if self.root.exists() else suppress() as entries:
            for entry in list(entries or ()):
                try:
                    if entry.is_symlink():
                        continue
                    if not entry.is_dir(follow_symlinks=False):
                        loose += entry.stat(follow_symlinks=False).st_size
                    elif entry.name.startswith(PRUNING_PREFIX):
                        shutil.rmtree(entry.path)
                    elif entry.name.startswith(DIAGNOSTICS_PREFIX):
                        kept.add(entry.name)
                        if entry.name not in self._diagnostics:
                            self._note_diagnostics(Path(entry.path))
                    elif migrated < CLEANUP_PER_SCAN and self._migrate_acknowledged(entry.name):
                        migrated += 1
                        kept.add(DIAGNOSTICS_PREFIX + entry.name)
                    else:
                        live.add(entry.name)
                        if migrated >= CLEANUP_PER_SCAN:
                            self._unmigrated.append(entry.name)
                except OSError as exc:
                    if entry.name.startswith(DIAGNOSTICS_PREFIX):
                        self._report_diagnostics(entry.name, exc)
                        continue
                    self._note_unreadable(entry.name, exc)
                    if not entry.name.startswith(PRUNING_PREFIX):
                        live.add(entry.name)
        for name in set(self._diagnostics) - kept:
            self._diagnostics.pop(name, None)
        return live, loose

    def measure_receipts(self) -> ReceiptUse:
        """Look at every open Receipt once. One that cannot be read is noted."""
        self._ensure_receipt_index()
        # Copies: another Job's write may begin or end in its thread meanwhile.
        live, diagnostics = list(self._live), list(self._diagnostics.values())
        names = {name for name in live if self.has_record(name, "job_state.json")}
        used = ((self.root.stat().st_size if self.root.exists() else 0) + self._loose_bytes
                + sum(self._live_bytes(name) for name in live)
                + sum(size for _age, size in diagnostics))
        return ReceiptUse(names, used, len(diagnostics), self.max_receipts, self.max_storage_bytes,
                          self.free_bytes())

    def free_bytes(self) -> int | None:
        """Of the disk with the Job evidence; None where no Site Worker keeps any."""
        return (None if self.evidence_acks is None
                else shutil.disk_usage(self.evidence_acks.parent).free)

    def retention_now(self) -> float | None:
        """The time that age is judged by: never later than the last Job that the
        Controller named and acknowledged. A PPU clock that runs ahead therefore
        removes nothing early; without such a Job no age is judged at all."""
        return None if self._controller_time is None else min(time.time(), self._controller_time)

    def maintain_receipts(self, *, admission: bool = False, required_bytes: int = 0,
                          now: float | None = None) -> dict[str, int]:
        """Unacknowledged evidence is never deleted; a full store refuses new
        Jobs only after every kept FAIL diagnostic was given up."""
        now = self.retention_now() if now is None else now
        if not admission:
            self._index_receipts()
        use = self.measure_receipts()

        def full() -> bool:
            use.diagnostics = len(self._diagnostics)
            return use.full(admission=admission, required_bytes=required_bytes)

        # An upgraded store may be full of Receipts that need no more ACK: end
        # just enough of them now instead of refusing Jobs until later scans.
        while full() and self._unmigrated:
            name = self._unmigrated.pop()
            size = self._live_bytes(name)
            try:
                if name in self._live and self._migrate_acknowledged(name):
                    use.names.discard(name)  # a tombstone counts bytes only
                    use.used += self._diagnostics.get(DIAGNOSTICS_PREFIX + name, (0.0, 0))[1] - size
            except OSError as exc:
                self._note_unreadable(name, exc)
        removed = 0
        for name, (changed, _size) in sorted(self._diagnostics.items(), key=lambda item: item[1]):
            if (now is None or now - changed < self.abnormal_ttl_days * 86400) and not full():
                break
            use.used -= self._remove_diagnostics(name)
            removed += 1
        if admission and use.disk_full(required_bytes):
            raise PlasmaError(ErrorCode.PPU_BUSY, "PPU storage is almost full",
                              recoverable=True, context={"receipt_backpressure": True,
                                  "storage_free_bytes": use.free_bytes})
        if admission and full():
            raise PlasmaError(ErrorCode.PPU_BUSY, "PPU receipt capacity is held by unacknowledged Jobs",
                              recoverable=True, context={"receipt_backpressure": True,
                                  "storage_bytes": use.used, "receipt_count": len(use.names)})
        return {"receipt_count": len(use.names), "storage_bytes": use.used, "retired": removed}

    @staticmethod
    def _tree_bytes(directory: Path) -> int:
        """Every entry is looked at each time: this is also the check that the
        Receipt can be read. ``scandir``, as ``rglob`` costs five times more."""
        used, folders = os.lstat(directory).st_size, [os.fspath(directory)]
        while folders:
            try:
                entries = os.scandir(folders.pop())
            except PermissionError:
                continue  # not ours to list, such as a folder of a root Package Action
            with entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        used += entry.stat(follow_symlinks=False).st_size
                        if entry.is_dir(follow_symlinks=False):
                            folders.append(entry.path)
                    except FileNotFoundError:
                        if not entry.name.endswith(".tmp"):  # a finished write renamed its temporary
                            raise
        return used

    def _live_bytes(self, name: str) -> int:
        try:
            directory = self.root / name
            return self._tree_bytes(directory) if directory.is_dir() else 0
        except FileNotFoundError:
            # Normal only for a Receipt its own ACK is ending or has ended.
            if name in self._ending or name not in (self._live or ()):
                return 0
            raise
        except OSError as exc:
            self._note_unreadable(name, exc)
            return 0  # size unknown; still counted as a Receipt

    def _ensure_receipt_index(self) -> None:
        if self._live is None:
            self._index_receipts()

    def write_read_sections(
        self,
        job_id: str,
        site_id: int,
        sections: dict[str, bytes],
    ) -> list[Path]:
        directory = self.job_directory(job_id)
        used_names: set[str] = set()
        prepared: list[tuple[Path, bytes]] = []
        for raw_name, data in sections.items():
            safe_name = "".join(
                char if char.isascii() and (char.isalnum() or char in "-_") else "_"
                for char in raw_name
            )
            if not safe_name or len(safe_name) > 128:
                raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "read section name is empty or too long")
            if safe_name in used_names:
                raise PlasmaError(
                    ErrorCode.INVALID_ARGUMENT,
                    "read section names collide after filename sanitization",
                    context={"section_name": raw_name, "safe_name": safe_name},
                )
            used_names.add(safe_name)
            path = directory / f"read_SITE{site_id}_{safe_name}.bin"
            prepared.append((path, data))

        paths: list[Path] = []
        for path, data in prepared:
            atomic_write_bytes(path, data)
            paths.append(path)
        return paths

    def _tell_unrecovered(self, name: str, reason: str) -> None:
        if self.on_unrecovered is not None:
            self.on_unrecovered(name, reason)

    def recover_incomplete(self) -> list[str]:
        recovered: list[str] = []
        if not self.root.exists():
            return recovered
        for directory in list(self.root.iterdir()):
            if directory.name.startswith(DIAGNOSTICS_PREFIX):
                continue
            if not self.has_record(directory.name, "job_state.json"):
                continue
            state_path = directory / "job_state.json"
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:  # not UTF-8 or not JSON
                self._tell_unrecovered(directory.name, type(exc).__name__)
                continue
            if not isinstance(state, dict):
                self._tell_unrecovered(directory.name, "not an object")
                continue
            if state.get("state") not in {JobState.QUEUED.value, JobState.RUNNING.value}:
                continue
            # A previous result may have been written before the last state
            # update. An interrupted Job has no provable successful result.
            state["state"] = JobState.ABORTED.value
            state["finished_at"] = iso_now()
            state["error"] = {
                "error_code": ErrorCode.JOB_ABORTED.value,
                "error_type": "JOB_ABORTED",
                "message": "job was incomplete when the server restarted",
                "recoverable": False,
            }
            try:
                job_id = state["job_id"]
                validate_job_id(job_id)
                site_id = validate_site_id(state["site_id"])
                operation = Operation(state["operation"])
            except (KeyError, TypeError, ValueError, PlasmaError):
                # Corrupt state stays unavailable to exact-ID recovery.
                self._tell_unrecovered(directory.name, "invalid identity")
                continue
            if state_path.parent.name != job_id:
                self._tell_unrecovered(directory.name, "identity of another Job")
                continue
            result = JobResult(
                job_id=job_id, site_id=site_id, operation=operation,
                state=JobState.ABORTED, created_at=state.get("created_at") or "",
                started_at=state.get("started_at"), finished_at=state["finished_at"],
                error=ErrorDetail.from_exception(
                    PlasmaError(ErrorCode.JOB_ABORTED,
                                "job was incomplete when the server restarted"),
                    site_id=site_id, job_id=job_id, operation=operation),
            )
            # Persist the terminal result first. A crash between writes leaves
            # mismatched state/result, which the receipt route rejects.
            self.write_result(result)
            atomic_write_json(state_path, state)
            recovered.append(str(state.get("job_id", state_path.parent.name)))
        return recovered
