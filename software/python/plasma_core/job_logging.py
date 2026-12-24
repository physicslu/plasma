from __future__ import annotations

import errno
import json
import os
import shutil
import threading
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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


REPLAY_FLOOR_FILE = "replay-floor.json"
PRUNING_PREFIX = ".pruned-"


def read_replay_floor(root: Path) -> float:
    """Durable, never-decreasing admission floor (UTC epoch s); 0 before the first one.

    A corrupt or unreadable floor raises: it never silently re-admits Job IDs.
    """
    path = root / REPLAY_FLOOR_FILE
    try:
        floor = json.loads(path.read_text())["replay_floor_utc"]
    except FileNotFoundError:
        return 0.0
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise PlasmaError(ErrorCode.INTERNAL_ERROR, "PPU replay floor is unreadable",
                          original_exception=exc) from exc
    if type(floor) is not int or floor < 0:
        raise PlasmaError(ErrorCode.INTERNAL_ERROR, "PPU replay floor is invalid")
    return float(floor)


def replay_expired(root: Path, job_id: str) -> bool:
    """True when a canonical Job ID is below the floor and holds no PPU record.

    Such an ID can never be admitted again and this PPU holds nothing for it:
    its Receipt is gone (410). This proves neither that it ever ran here nor
    that a Manager ACK was ever recorded -- only that it is expired.
    """
    stamp = job_id_timestamp(job_id)
    return (stamp is not None and not (root / job_id).exists()
            and stamp < read_replay_floor(root))


class ServerEventLogger:
    def __init__(self, root: Path) -> None:
        date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.path = root / date / "server.log"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def event(self, level: str, event: str, **fields: Any) -> None:
        values = " ".join(f"{key}={value!r}" for key, value in fields.items() if value is not None)
        line = f"{iso_now()} {level.upper():<5} {event} {values}".rstrip() + "\n"
        try:
            with self._lock:
                with self.path.open("a", encoding="utf-8") as stream:
                    stream.write(line)
        except OSError as exc:
            raise PlasmaError(
                ErrorCode.OUTPUT_WRITE_FAILED,
                f"failed to write server log: {self.path}",
                original_exception=exc,
            ) from exc


JOB_EVENTS_FILE = "events.jsonl"


class JobEventLogger:
    """One Job's diagnostic trail, kept inside its Receipt directory.

    Living there gives it the Receipt's own retention, capacity limit,
    unacknowledged-evidence protection and replay-floor pruning.
    """

    def __init__(self, directory: Path, site_id: int, job_id: str) -> None:
        validate_job_id(job_id)
        validate_site_id(site_id)
        self.path = directory / JOB_EVENTS_FILE
        self.site_id = site_id
        self.job_id = job_id
        self._lock = threading.Lock()

    def event(self, event: str, *, level: str = "INFO", **fields: Any) -> None:
        record = {
            "timestamp": iso_now(),
            "level": level.upper(),
            "event": event,
            "job_id": self.job_id,
            "site_id": self.site_id,
            **{key: value for key, value in fields.items() if value is not None},
        }
        json_line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        try:
            with self._lock:
                with self.path.open("a", encoding="utf-8") as stream:
                    stream.write(json_line)
        except OSError as exc:
            raise PlasmaError(
                ErrorCode.OUTPUT_WRITE_FAILED,
                f"failed to write job log for {self.job_id}",
                original_exception=exc,
            ) from exc


@dataclass(slots=True)
class OutputManager:
    root: Path
    pass_ttl_days: float = 7
    abnormal_ttl_days: float = 30
    max_receipts: int = 10000
    max_storage_bytes: int = 1024 * 1024 * 1024
    # Durably isolates a Runtime without replay-floor support (rollback) before
    # any record is pruned; True only when that guard is on disk. None: never prune.
    replay_guard: Any = field(default=None, repr=False, compare=False)
    # PERF-04-03 timestamp replay window for canonical Job IDs. The Manager
    # mints the ID immediately before one submit and never resends it, so the
    # window only needs Controller->PPU latency plus clock skew.
    admission_window_s: int = 900
    clock_skew_s: int = 300
    # Receipt index (PERF-03R B05): a full scan happens at startup and at the
    # periodic maintenance only. Replay tombstones are immutable once their
    # cleanup completed, so their bytes are read once; admission and Status
    # then cost O(live receipts), never O(every historical Job).
    _live: set[str] | None = field(default=None, init=False, repr=False, compare=False)
    _stated: set[str] = field(default_factory=set, init=False, repr=False, compare=False)
    _acked: dict[str, tuple] = field(default_factory=dict, init=False, repr=False, compare=False)
    _retired: dict[str, int] = field(default_factory=dict, init=False, repr=False, compare=False)
    _loose_bytes: int = field(default=0, init=False, repr=False, compare=False)
    unreadable_error: str | None = field(default=None, init=False, repr=False, compare=False)
    # Receipts whose entries could not be read (names; never removed here).
    unreadable: set[str] = field(default_factory=set, init=False, repr=False, compare=False)
    _floor: float | None = field(default=None, init=False, repr=False, compare=False)
    _newest: float = field(default=0.0, init=False, repr=False, compare=False)

    def replay_floor(self) -> float:
        if self._floor is None:
            self._floor = read_replay_floor(self.root)
        return self._floor

    def check_job_admission(self, job_id: str, *, legacy: bool = False,
                            now: float | None = None) -> None:
        """Timestamp replay window; exact duplicates are still rejected by the caller.

        ``legacy`` admits a non-canonical ID (trusted root Package Action only);
        such an ID keeps its permanent exact-ID tombstone.
        """
        stamp = job_id_timestamp(job_id)
        if stamp is None:
            if legacy:
                return
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT,
                              "job_id must be canonical job-YYYYMMDD-HHMMSS-xxxxxxxx",
                              context={"job_id_admission": "NON_CANONICAL"})
        now = datetime.now(timezone.utc).timestamp() if now is None else now
        floor = self.replay_floor()
        reason = ("FUTURE" if stamp > now + self.clock_skew_s
                  else "BELOW_REPLAY_FLOOR" if stamp < floor
                  else "EXPIRED" if stamp < now - self.admission_window_s else None)
        if reason is not None:
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT,
                              f"job_id is outside the PPU admission window: {reason}",
                              recoverable=True, context={
                                  "job_id_admission": reason, "job_id_utc": int(stamp),
                                  "ppu_utc": int(now), "replay_floor_utc": int(floor)})

    def _note_admitted(self, job_id: str) -> None:
        # Only a durably admitted ID (both clocks agreed) may advance the floor.
        self._newest = max(self._newest, job_id_timestamp(job_id) or 0.0)

    def _advance_replay_floor(self, now: float) -> float:
        """Persist the floor BEFORE any record below it is pruned.

        It follows only the newest ID both clocks agreed on, so a lone PPU
        clock jump cannot poison it, and it never decreases (rollback/restart).
        """
        floor = self.replay_floor()
        candidate = int(min(now, self._newest) - self.admission_window_s)
        if candidate > floor:
            atomic_write_json(self.root / REPLAY_FLOOR_FILE, {"replay_floor_utc": candidate},
                              sync_parent=True)
            self._floor = floor = float(candidate)
        return floor

    def _prune(self, name: str) -> None:
        """Remove a below-floor record; the atomic rename ends it, a crash resumes."""
        trash = self.root / (PRUNING_PREFIX + name)
        if os.name == "nt":
            from .windows_state import replace

            replace(self.root / name, trash, replace_existing=False)
        else:
            os.rename(self.root / name, trash)
            _fsync_directory(self.root)
        shutil.rmtree(trash)

    def job_directory(self, job_id: str) -> Path:
        validate_job_id(job_id)
        if self._live is not None and job_id not in self._retired:
            self._live.add(job_id)  # a lookup of an absent ID is dropped at maintenance
        return self.root / job_id

    def write_state(self, job_id: str, data: dict[str, Any]) -> Path:
        path = self.job_directory(job_id) / "job_state.json"
        atomic_write_json(path, data)
        self._note_admitted(job_id)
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

    def terminal_receipt(self, job_id: str) -> dict[str, Any]:
        directory = self.job_directory(job_id)
        if (directory / "retired-receipt.json").is_file() or replay_expired(self.root, job_id):
            raise ValueError("receipt expired; replay protection is retained")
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

    def evidence_acknowledged(self, job_id: str) -> bool:
        try:
            return self._evidence_acknowledged(job_id)
        except OSError as exc:
            self._note_unreadable(job_id, exc)
            return False

    def _evidence_acknowledged(self, job_id: str) -> bool:
        retired = self.job_directory(job_id) / "retired-receipt.json"
        if retired.is_file():
            try:
                record = json.loads(retired.read_text())
                ack = record["ack"]
                return (record["job_id"] == job_id and ack["job_id"] == job_id
                        and ack.get("safe_off_verified") is True
                        and ack.get("verified_outcome") in {"PASS", "FAIL"}
                        and len(ack.get("debug_evidence_sha256", "")) == 64)
            except (OSError, ValueError, KeyError, TypeError):
                return False
        marker = self.job_directory(job_id) / "manager-evidence-ack.json"
        if not marker.is_file():
            return False
        try:
            ack = json.loads(marker.read_text())
            state = json.loads((marker.parent / "job_state.json").read_text())
            return all(ack.get(key) == value for key, value in {
                "ppu_id": (state.get("job_binding") or {}).get("ppu_id"),
                "site_id": state["site_id"], "job_id": job_id}.items())
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def receipt_acknowledged(self, job_id: str) -> bool:
        """``evidence_acknowledged`` through the Receipt Index.

        An indexed ACK (live ``_acked`` or retired tombstone) is immutable and
        is what cleanup already acts on; only an unindexed Job is verified on
        disk, and a confirmed ACK is indexed so it is not read again.
        """
        if job_id in self._acked or job_id in self._retired:
            return True
        if not self.evidence_acknowledged(job_id):
            return False
        self._cache_acked(job_id)
        return True

    def acknowledge_evidence(self, ppu_id: str, site_id: int, job_id: str, *,
                             verified_outcome: str, safe_off_verified: bool,
                             debug_evidence_sha256: str) -> str:
        """Record a verified Manager ACK: ACKNOWLEDGED, or EXPIRED when the ID
        is below the replay floor with no record (unverifiable, never re-run)."""
        validate_site_id(site_id)
        if (verified_outcome not in {"PASS", "FAIL"} or safe_off_verified is not True
                or not isinstance(debug_evidence_sha256, str)
                or len(debug_evidence_sha256) != 64
                or any(c not in "0123456789abcdef" for c in debug_evidence_sha256)):
            raise ValueError("verified durable Controller evidence is required")
        expected = {"ppu_id": ppu_id, "site_id": site_id, "job_id": job_id,
                    "verified_outcome": verified_outcome, "safe_off_verified": True,
                    "debug_evidence_sha256": debug_evidence_sha256}
        directory = self.job_directory(job_id)
        if replay_expired(self.root, job_id):
            return "EXPIRED"  # nothing left to release; not proof of an earlier ACK
        retired = directory / "retired-receipt.json"
        if retired.exists():
            if json.loads(retired.read_text()).get("ack") != expected:
                raise ValueError("retired receipt ACK conflict")
            return "ACKNOWLEDGED"
        job = self.terminal_receipt(job_id)
        if job["site_id"] != site_id or (job.get("job_binding") or {}).get("ppu_id") != ppu_id:
            raise ValueError("terminal evidence ACK identity mismatch")
        if verified_outcome == "PASS" and job["state"] != "success":
            raise ValueError("PASS confirmation requires a successful terminal Job")
        marker = directory / "manager-evidence-ack.json"
        if marker.exists():
            if json.loads(marker.read_text()) != expected:
                raise ValueError("terminal evidence ACK conflict")
            return "ACKNOWLEDGED"
        atomic_write_json(marker, expected)
        if verified_outcome == "PASS" and os.environ.get("PLASMA_M0_TIMING") != "1":
            # state/result hold everything a confirmed PASS needs. Whatever
            # survives here is removed when the Receipt itself is retired.
            with suppress(OSError):
                (directory / JOB_EVENTS_FILE).unlink(missing_ok=True)
        return "ACKNOWLEDGED"

    def pending_evidence_ids(self) -> list[str]:
        """Persisted receipts without a valid Manager ACK (O(live receipts))."""
        self._ensure_receipt_index()
        pending = []
        for job_id in sorted(self._live):
            if job_id in self._acked or not self.has_record(job_id, "job_state.json"):
                continue
            try:
                acknowledged = self.evidence_acknowledged(job_id)
            except (OSError, ValueError, PlasmaError):
                continue
            if acknowledged:
                self._cache_acked(job_id)
            else:
                pending.append(job_id)
        return pending

    @staticmethod
    def _tree_bytes(directory: Path) -> int:
        return directory.lstat().st_size + sum(
            p.lstat().st_size for p in directory.rglob("*") if not p.is_symlink())

    def _live_bytes(self, name: str) -> int:
        try:
            return self._tree_bytes(self.root / name) if (self.root / name).is_dir() else 0
        except OSError as exc:
            self._note_unreadable(name, exc)
            return 0  # size unknown; still counted as a Receipt

    def _ensure_receipt_index(self) -> None:
        if self._live is None:
            self._index_receipts()

    def _cache_acked(self, job_id: str) -> None:
        """Remember an ACKed terminal receipt's (immutable) cleanup facts."""
        directory = self.root / job_id
        try:
            if any(child.is_dir() or child.is_symlink() for child in directory.iterdir()):
                return  # nested/linked content is never a cleanup candidate
            job = self.terminal_receipt(job_id)
            ack = json.loads((directory / "manager-evidence-ack.json").read_text())
            if (ack.get("safe_off_verified") is not True
                    or ack.get("verified_outcome") not in {"PASS", "FAIL"}
                    or len(ack.get("debug_evidence_sha256", "")) != 64):
                return
            successful = ack["verified_outcome"] == "PASS" and job["state"] == "success"
            stamp = job.get("result", {}).get("finished_at") or job.get("finished_at")
            finished = (datetime.fromisoformat(stamp).timestamp() if stamp
                        else (directory / "manager-evidence-ack.json").stat().st_mtime)
            self._acked[job_id] = (not successful, finished, ack, self._tree_bytes(directory))
        except (OSError, ValueError, KeyError, TypeError, PlasmaError):
            return  # active, unconfirmed, corrupt or recovery-pending stays protected

    def _index_entry(self, entry: os.DirEntry, live: set[str], retired: dict[str, int]) -> int:
        if entry.is_symlink():
            return 0
        if not entry.is_dir(follow_symlinks=False):
            return entry.stat(follow_symlinks=False).st_size
        name, directory = entry.name, Path(entry.path)
        if name.startswith(PRUNING_PREFIX):
            shutil.rmtree(directory)  # finish a prune interrupted by a crash
            return 0
        stamp = job_id_timestamp(name) or 0.0
        if stamp > self._newest and (name in self._retired
                or (directory / "job_state.json").is_file()
                or (directory / "retired-receipt.json").is_file()):
            self._newest = stamp  # durably admitted records only
        if name in self._retired:
            retired[name] = self._retired[name]
            return 0
        tombstone = directory / "retired-receipt.json"
        try:
            confirmed = tombstone.is_file() and self.evidence_acknowledged(name)
        except (ValueError, PlasmaError):
            confirmed = False
        if confirmed:
            # Complete a cleanup interrupted after its durable replay marker.
            for child in directory.iterdir():
                if child.name != tombstone.name and child.is_file() and not child.is_symlink():
                    child.unlink()
            retired[name] = self._tree_bytes(directory)
        else:
            live.add(name)  # incl. a corrupt tombstone: counted, never cleaned
        return 0

    def _index_receipts(self) -> None:
        """Full scan: completes interrupted cleanups, reads new tombstones once."""
        live: set[str] = set()
        retired: dict[str, int] = {}
        loose = 0
        if self.root.exists():
            with os.scandir(self.root) as entries:
                for entry in entries:
                    try:
                        loose += self._index_entry(entry, live, retired)
                    except OSError as exc:
                        self._note_unreadable(entry.name, exc)
                        if not entry.name.startswith(PRUNING_PREFIX):
                            live.add(entry.name)
        self._live, self._retired, self._loose_bytes = live, retired, loose
        self._stated &= live
        self._acked = {k: v for k, v in self._acked.items() if k in live}

    def receipt_storage_bytes(self) -> int:
        # Replay tombstones and directory metadata count against the SAME PPU cap.
        self._ensure_receipt_index()
        if not self.root.exists():
            return 0
        live = sum(self._acked[name][3] if name in self._acked else self._live_bytes(name)
                   for name in self._live)
        return self.root.stat().st_size + self._loose_bytes + sum(self._retired.values()) + live

    def maintain_receipts(self, *, admission: bool = False, required_bytes: int = 0,
                          now: float | None = None) -> dict[str, int]:
        """Outcome-aware PPU-only collection; no active/unconfirmed deletion.

        Startup/periodic maintenance (``admission=False``) rescans the store;
        admission uses the index and costs O(live receipts).
        """
        now = datetime.now(timezone.utc).timestamp() if now is None else now
        if not admission or self._live is None:
            self._index_receipts()
        # Only periodic maintenance moves the durable floor (not per admission).
        floor = self.replay_floor() if admission else self._advance_replay_floor(now)
        guard: list[bool] = []

        def may_prune() -> bool:
            # Asked lazily, once: nothing is isolated unless a record is pruned.
            if not guard:
                guard.append(floor > 0 and self.replay_guard is not None
                             and self.replay_guard() is True)
            return guard[0]

        if not admission:
            below = [n for n in self._retired if (job_id_timestamp(n) or floor) < floor]
            for name in below if below and may_prune() else ():
                self._prune(name)  # ACK-confirmed tombstone no longer needed
                del self._retired[name]
        candidates, count = [], 0
        for name in sorted(self._live):
            directory = self.root / name
            if name not in self._stated:
                try:
                    if not directory.is_dir() or directory.is_symlink():
                        self._live.discard(name)  # looked up, never created
                        continue
                    if (directory / "retired-receipt.json").is_file():
                        continue  # corrupt marker never authorizes destructive cleanup
                    if not (directory / "job_state.json").exists():
                        continue
                except OSError as exc:
                    self._note_unreadable(name, exc)
                    count += 1
                    continue
                self._stated.add(name)
            count += 1
            if name not in self._acked:
                try:
                    if not self.evidence_acknowledged(name):
                        continue
                except (OSError, ValueError, PlasmaError):
                    continue
                self._cache_acked(name)
                if name not in self._acked:
                    continue
            abnormal, finished, ack, _size = self._acked[name]
            ttl = self.abnormal_ttl_days if abnormal else self.pass_ttl_days
            candidates.append((abnormal, finished, now - finished >= ttl * 86400, directory, ack))
        removed = 0
        used = self.receipt_storage_bytes()
        for abnormal, finished, expired, directory, ack in sorted(candidates, key=lambda c: (c[0], c[1])):
            pressure = count + int(admission) > self.max_receipts or used + required_bytes > self.max_storage_bytes
            if not expired and not pressure:
                continue
            try:
                before = sum(child.stat().st_size for child in directory.iterdir())
            except OSError as exc:
                self._note_unreadable(directory.name, exc)
                continue  # nothing was removed; it stays counted
            if (job_id_timestamp(directory.name) or floor) < floor and may_prune():
                # The durable floor already rejects this ID: no tombstone needed.
                used -= self._tree_bytes(directory)
                self._prune(directory.name)
                self._live.discard(directory.name)
                self._stated.discard(directory.name)
                self._acked.pop(directory.name, None)
                count -= 1
                removed += 1
                continue
            retired = directory / "retired-receipt.json"
            # Keep the exact-ID replay guard until the durable floor passes the
            # ID's timestamp (forever for a legacy non-canonical ID). The storage
            # budget includes these markers; if protected data fills it, new
            # admission stops instead of forgetting a still-admissible ID.
            atomic_write_json(retired, {"job_id": directory.name, "ack": ack}, sync_parent=True)
            for child in directory.iterdir():
                if child.name != retired.name:
                    child.unlink()
            self._live.discard(directory.name)
            self._stated.discard(directory.name)
            self._acked.pop(directory.name, None)
            self._retired[directory.name] = self._tree_bytes(directory)
            used -= before - retired.stat().st_size
            count -= 1
            removed += 1
        # Admission without retirement does not mutate the receipt tree. It
        # runs synchronously on its owning Runtime, so do not recount the same
        # capacity before returning the decision. Recount after any cleanup.
        if removed or not admission:
            used = self.receipt_storage_bytes()
        if admission and (count + 1 > self.max_receipts or used + required_bytes > self.max_storage_bytes):
            raise PlasmaError(ErrorCode.PPU_BUSY, "PPU receipt capacity has no safe cleanup candidate",
                              recoverable=True, context={"receipt_backpressure": True,
                                  "storage_bytes": used, "receipt_count": count})
        return {"receipt_count": count, "storage_bytes": used, "retired": removed}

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

    def recover_incomplete(self) -> list[str]:
        recovered: list[str] = []
        if not self.root.exists():
            return recovered
        for directory in list(self.root.iterdir()):
            if not self.has_record(directory.name, "job_state.json"):
                continue
            state_path = directory / "job_state.json"
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):  # not UTF-8 or not JSON
                continue
            if not isinstance(state, dict):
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
                continue
            if state_path.parent.name != job_id:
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
