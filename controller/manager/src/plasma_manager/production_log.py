"""Unified Controller production log (PERF-04-01).

One append-only JSONL source on the Controller host serves three uses:

* **Recovery journal** - the Manager working set (Runs, Starts, Batches and
  their Site units) is stored as ``put``/``patch``/``drop`` records. Only what
  changed since the last durable write is appended; the full working set is
  written once per file as a checkpoint, so recovery reads one file.
* **Production history** - every Cycle, blocked dispatch, Continue and full
  transaction evidence record is appended once (``ledger``/``transaction``)
  and read back by day, by Batch, or by the console cursor.
* **Diagnostic history / user log console** - every record carries a
  category (USR, NET, DAT, PPU, SYS) and an independent severity.

Files are ``YYYYMMDD_HHMMSS.jsonl`` (UTC, ``_NN`` on a same-second collision)
and rotate at Manager startup, at the UTC date boundary, at the configured
size (default 64 MiB) or on request. Records and atomic groups are never
split; a checkpoint or commit that cannot fit is refused. Nothing is deleted
automatically: a user may delete a closed file that no recovery or unresolved
transaction depends on.

Durability: one ``write`` + ``fsync`` per commit. A commit of several records
is a *group*; recovery applies a group only when every line of it is present,
so a crash never leaves half a commit. Any write failure latches the log
closed (the owners then refuse new work, exactly as a failed journal did).
"""
from __future__ import annotations

import collections
import copy
import errno
import hashlib
import json
import os
import re
import shutil
import threading
import weakref
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping

if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes
else:
    import fcntl

_BINARY = getattr(os, "O_BINARY", 0)

SCHEMA = "plasma.manager.production-log.v1"
DIRECTORY_NAME = "production-log"
HEAD_NAME = "HEAD.json"
SETTINGS_NAME = "settings.json"
LOCK_NAME = ".lock"
DEFAULT_MAX_FILE_BYTES = 64 * 1024 * 1024
MIN_MAX_FILE_BYTES = 1024 * 1024
MAX_MAX_FILE_BYTES = 4 * 1024 * 1024 * 1024
#: A single record above this is refused (and latches the log): it cannot be
#: a legitimate Manager record and must not exhaust memory on recovery.
MAX_RECORD_BYTES = 256 * 1024 * 1024
#: Free space kept back for in-flight transactions. Below it, new work is
#: refused at admission; running transactions still complete their evidence.
DEFAULT_MIN_FREE_BYTES = 256 * 1024 * 1024
CONSOLE_CAPACITY = 2000
CATEGORIES = ("USR", "NET", "DAT", "PPU", "SYS")
SEVERITIES = ("INFO", "WARN", "ERROR")
ENTITY_KINDS = ("run", "start", "batch", "unit", "index")
#: Production History: Cycle History, other Batch history, full evidence.
HISTORY_KINDS = ("ledger", "history", "transaction")
FILE_RE = re.compile(r"^(\d{8})_(\d{6})(?:_(\d{2,6}))?\.jsonl$")
#: Controller state written before the production log (Run/Start and Batch
#: journals, Cycle segments, Production History archive) and the leftovers of
#: a pre-release migration. None is read: their presence refuses start-up.
LEGACY_STATE = ("bundle-programming-runs.json", "programming-batches.json",
                "programming-batches.json.v2", "programming-batches.json.cycles",
                "programming-batches.json.v2.cycles", "programming-history")
LEGACY_SUFFIX = ".pre-production-log"


class ProductionLogError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


def _statvfs_free(path: Path) -> int:
    return shutil.disk_usage(path).free


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _dumps(value: Any) -> bytes:
    # ASCII-only, so a byte range of a file is always valid text.
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def record_digest(record: Mapping[str, Any]) -> str:
    """The ``record_id`` of a history record (same rule as before PERF-04-01)."""
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _move_write_through(source: Path, destination: Path, *, replace: bool) -> None:
    # Windows has no portable directory fsync. Use its native same-volume
    # write-through rename for namespace publication, never a copy fallback.
    move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
    move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
    move.restype = wintypes.BOOL
    flags = 0x8 | (0x1 if replace else 0)  # WRITE_THROUGH | REPLACE_EXISTING
    if not move(str(source), str(destination), flags):
        raise ctypes.WinError(ctypes.get_last_error())


def _stat_named_file(path: Path) -> os.stat_result:
    if os.name != "nt":
        return os.stat(path, follow_symlinks=False)

    # CPython 3.12's path stat on Windows reports creation time as ctime,
    # while fstat reports NT change time. Open only metadata, without following
    # a reparse point, then use fstat for both the name and the write handle.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    # FILE_READ_ATTRIBUTES, share read/write/delete, OPEN_EXISTING,
    # FILE_FLAG_OPEN_REPARSE_POINT. No content access or share-mode changes
    # to the journal's write handle.
    handle = create(str(path), 0x80, 0x7, None, 3, 0x00200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | _BINARY)
    except OSError:
        close = kernel.CloseHandle
        close.argtypes = (wintypes.HANDLE,)
        close.restype = wintypes.BOOL
        close(handle)
        raise
    try:
        info = os.fstat(fd)
        # Do not accept an object without a stable file identity, a directory,
        # or a final-component reparse point as the journal or HEAD.
        if not info.st_ino or info.st_file_attributes & (0x10 | 0x400):
            raise OSError(f"not an identifiable ordinary file: {path}")
        return info
    finally:
        os.close(fd)


def _publish_file(source: Path, destination: Path, *, replace: bool = True) -> None:
    if os.name == "nt":
        _move_write_through(source, destination, replace=replace)
    else:
        os.replace(source, destination)
        _fsync_directory(destination.parent)


def _create_checkpoint_file(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
        os.close(fd)
        return
    # Publish the new name without replacing a collision. The actual
    # checkpoint is subsequently appended and flushed before publishing HEAD.
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BINARY, 0o600)
    try:
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        _publish_file(temporary, path, replace=False)
    finally:
        temporary.unlink(missing_ok=True)


def _atomic_write(path: Path, data: bytes) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _BINARY, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        _publish_file(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def history_day(record: Mapping[str, Any], fallback: str | None = None) -> str | None:
    """The UTC day a history record belongs to (unchanged archive rule)."""
    stamp = (record.get("settled_at") or record.get("finished_at")
             or record.get("at") or fallback)
    try:
        return datetime.fromisoformat(str(stamp)).date().isoformat()
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- file reading
def iter_committed(path: Path, *, limit: int | None = None,
                   strict: bool = False) -> Iterator[tuple[int, int, dict[str, Any]]]:
    """``(offset, length, record)`` of every committed record of one file.

    A torn final line and an incomplete final group are not committed and are
    skipped. Anything else that cannot be read is corruption: ``strict``
    raises, otherwise the line is skipped (history readers stay available).
    """
    with path.open("rb") as stream:
        data = stream.read() if limit is None else stream.read(limit)
    position = 0
    group: list[tuple[int, int, dict[str, Any]]] = []
    expected = 0
    while position < len(data):
        end = data.find(b"\n", position)
        if end < 0:
            break  # torn final line: never committed
        line = data[position:end]
        offset, length = position, end + 1 - position
        position = end + 1
        try:
            record = json.loads(line)
            if not isinstance(record, dict) or type(record.get("seq")) is not int:
                raise ValueError("record")
        except ValueError:
            if strict:
                raise ProductionLogError("PRODUCTION_LOG_CORRUPT",
                                         f"{path.name}: unreadable record at byte {offset}")
            group, expected = [], 0
            continue
        span = record.get("group")
        if span is None:
            if group:
                if strict:
                    raise ProductionLogError("PRODUCTION_LOG_CORRUPT",
                                             f"{path.name}: interrupted group at byte {offset}")
                group, expected = [], 0
            yield offset, length, record
            continue
        if not group:
            if (not isinstance(span, list) or len(span) != 2 or span[0] != record["seq"]
                    or type(span[1]) is not int or span[1] < 2):
                if strict:
                    raise ProductionLogError("PRODUCTION_LOG_CORRUPT",
                                             f"{path.name}: invalid group at byte {offset}")
                continue
            expected = span[1]
        elif span != group[0][2].get("group"):
            if strict:
                raise ProductionLogError("PRODUCTION_LOG_CORRUPT",
                                         f"{path.name}: interleaved group at byte {offset}")
            group, expected = [], 0
            continue
        group.append((offset, length, record))
        if len(group) == expected:
            yield from group
            group, expected = [], 0
    # An incomplete final group is a torn commit: nothing of it is applied.


def _apply(state: dict[str, dict[str, Any]], record: Mapping[str, Any]) -> None:
    kind = record.get("kind")
    if kind not in ENTITY_KINDS:
        return
    key = record["key"]
    table = state.setdefault(kind, {})
    op = record.get("op")
    if op == "put":
        table[key] = record["data"]
    elif op == "patch":
        if key not in table:
            raise ProductionLogError("PRODUCTION_LOG_CORRUPT",
                                     f"patch of unknown {kind} {key} at seq {record['seq']}")
        current = dict(table[key])
        current.update(record.get("set") or {})
        for name in record.get("unset") or []:
            current.pop(name, None)
        # JR06: a list field changes by its changed / appended items only.
        for name, diff in (record.get("list_in") or {}).items():
            old = current.get(name)
            length = diff.get("len") if isinstance(diff, dict) else None
            if not isinstance(old, list) or type(length) is not int or length < 0:
                raise ProductionLogError("PRODUCTION_LOG_CORRUPT",
                                         f"list patch of {kind} {key}.{name} at seq {record['seq']}")
            field = list(old[:length]) + [None] * max(0, length - len(old))
            for index, item in (diff.get("items") or {}).items():
                position = int(index)
                if not 0 <= position < length:
                    raise ProductionLogError("PRODUCTION_LOG_CORRUPT",
                                             f"list item outside {kind} {key}.{name} "
                                             f"at seq {record['seq']}")
                field[position] = item
            current[name] = field
        # JR06: a dict field (e.g. a Run's receipt) changes by its changed
        # sub-fields only; the whole field is never rewritten.
        nested = set(record.get("set_in") or {}) | set(record.get("unset_in") or {})
        for name in nested:
            if not isinstance(current.get(name), dict):
                raise ProductionLogError("PRODUCTION_LOG_CORRUPT",
                                         f"nested patch of non-object {kind} {key}.{name} "
                                         f"at seq {record['seq']}")
            field = {**current[name], **(record.get("set_in") or {}).get(name, {})}
            for sub in (record.get("unset_in") or {}).get(name, []):
                field.pop(sub, None)
            current[name] = field
        table[key] = current
    elif op == "drop":
        table.pop(key, None)
    else:
        raise ProductionLogError("PRODUCTION_LOG_CORRUPT", f"unknown op at seq {record['seq']}")


def file_order(name: str) -> tuple[str, int]:
    """Chronological order of log file names (numeric collision suffix)."""
    match = FILE_RE.fullmatch(name)
    if match is None:
        raise ValueError(name)
    return match.group(1) + match.group(2), int(match.group(3) or 0)


def _log_files(directory: Path) -> list[str]:
    if not directory.is_dir():
        return []
    return sorted((name for name in os.listdir(directory) if FILE_RE.fullmatch(name)),
                  key=file_order)


def _recover(directory: Path) -> tuple[dict[str, dict[str, Any]], int, str | None,
                                        list[dict[str, Any]], bool]:
    """``(state, last_seq, recovery_file, tail_records, fresh)``. Read-only.

    Fails closed when the newest durable state cannot be proven: the HEAD
    names a file that is missing, a file after the recovery base holds
    committed records without a checkpoint, or a record is corrupt.
    """
    files = _log_files(directory)
    head_path = directory / HEAD_NAME
    if not head_path.exists():
        # Only an interrupted very first startup (empty checkpoints) may
        # exist without a HEAD; anything else means the HEAD was removed.
        for name in files:
            for _offset, _length, record in iter_committed(directory / name):
                if (record.get("kind") != "checkpoint" or record["data"].get("entities")) \
                        and not (record.get("kind") == "log"):
                    raise ProductionLogError(
                        "PRODUCTION_LOG_HEAD_MISSING",
                        f"{HEAD_NAME} is missing but {name} holds production records")
        return {}, 0, None, [], True
    try:
        head = json.loads(head_path.read_text(encoding="utf-8"))
        base = head["checkpoint_file"]
        if head.get("schema") != SCHEMA or not FILE_RE.fullmatch(base):
            raise ValueError("head")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ProductionLogError("PRODUCTION_LOG_HEAD_UNREADABLE", str(exc)) from exc
    if base not in files:
        raise ProductionLogError("PRODUCTION_LOG_FILE_MISSING",
                                 f"recovery file {base} named by {HEAD_NAME} is missing")
    candidates = [name for name in files if file_order(name) >= file_order(base)]
    for index in range(len(candidates) - 1, -1, -1):
        name = candidates[index]
        records = list(iter_committed(directory / name, strict=True))
        if not records or records[0][2].get("kind") != "checkpoint":
            if records:
                raise ProductionLogError("PRODUCTION_LOG_CORRUPT",
                                         f"{name} holds records without a checkpoint")
            continue  # an interrupted rotation: never became the recovery base
        state: dict[str, dict[str, Any]] = {}
        previous = None
        tail: list[dict[str, Any]] = []
        for _offset, _length, record in records:
            if previous is not None and record["seq"] != previous + 1:
                raise ProductionLogError("PRODUCTION_LOG_CORRUPT",
                                         f"{name}: sequence gap after {previous}")
            previous = record["seq"]
            _apply(state, record)
            if record.get("kind") != "checkpoint" and not record.get("checkpoint"):
                tail.append(record)
        return state, previous or 0, name, tail, False
    raise ProductionLogError("PRODUCTION_LOG_CORRUPT",
                             f"no complete checkpoint at or after {base}")


def read_working_set(directory: Path) -> dict[str, dict[str, Any]]:
    """The durable working set, read-only (deployment preflight)."""
    state, _seq, _name, _tail, fresh = _recover(directory)
    if fresh:
        return {}
    return state


def assemble_batches(state: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Batch records with their Site units, as the Manager journals them."""
    batches = []
    units = state.get("unit", {})
    for batch_id, head in (state.get("batch") or {}).items():
        record = {key: value for key, value in head.items() if key != "unit_count"}
        count = head.get("unit_count")
        if type(count) is not int or count < 0:
            raise ProductionLogError("PRODUCTION_LOG_CORRUPT", f"batch {batch_id}: unit count")
        try:
            record["units"] = [dict(units[f"{batch_id}#{index}"]) for index in range(count)]
        except KeyError as exc:
            raise ProductionLogError("PRODUCTION_LOG_CORRUPT",
                                     f"batch {batch_id}: missing unit {exc}") from exc
        batches.append(record)
    return batches


def split_batch(batch: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    units = list(batch.get("units") or [])
    head = {key: value for key, value in batch.items() if key != "units"}
    head["unit_count"] = len(units)
    batch_id = batch["batch_id"]
    return head, {f"{batch_id}#{index}": unit for index, unit in enumerate(units)}


# ------------------------------------------------------------------ console
def _label(data: Mapping[str, Any]) -> str:
    alias = data.get("ppu_alias")
    site = data.get("site_id")
    return " · ".join(part for part in (
        f"PPU {alias}" if alias else "", f"SITE {site}" if site is not None else "") if part)


def _severity(outcome: Any) -> str:
    if outcome == "OUTCOME_UNKNOWN":
        return "ERROR"
    if outcome in ("FAIL", "BLOCKED", "PARTIAL"):
        return "WARN"
    return "INFO"


def classify(kind: str, key: str, op: str, before: Mapping[str, Any] | None,
             after: Mapping[str, Any] | None,
             changed: Iterable[str]) -> tuple[str, str, str | None]:
    """``(category, severity, console message or None)`` of an entity record."""
    changed = set(changed)
    data = after or before or {}
    if kind == "run":
        receipt = data.get("receipt") if isinstance(data.get("receipt"), dict) else {}
        severity = _severity(data.get("outcome"))
        where = _label(data)
        if op == "put" and before is None:
            return "PPU", "INFO", f"RUN {key} · {where} · ACCEPTED"
        if "outcome" in changed and data.get("outcome"):
            reason = f" · {data['reason']}" if data.get("reason") else ""
            return "PPU", severity, f"RUN {key} · {where} · {data['outcome']}{reason}"
        if "receipt" in changed and receipt.get("evidence_ack"):
            before_receipt = (before or {}).get("receipt") or {}
            if before_receipt.get("evidence_ack") != receipt.get("evidence_ack"):
                return "PPU", "INFO", f"RUN {key} · {where} · EVIDENCE ACK {receipt['evidence_ack']}"
        if "state" in changed:
            return "PPU", severity, f"RUN {key} · {where} · {str(data.get('state')).upper()}"
        return "PPU", severity, None
    if kind == "start":
        if op == "drop":
            return "USR", "INFO", None
        if before is None or "state" in changed:
            return "USR", "INFO", f"START {key} · {data.get('kind', '').upper()} · {data.get('state')}"
        return "USR", "INFO", None
    if kind == "batch":
        if op == "drop":
            return "USR", "INFO", None
        if before is None:
            return "USR", "INFO", f"BATCH {key} · ACCEPTED · {data.get('unit_count')} Sites"
        if "outcome" in changed and data.get("outcome"):
            reason = f" · {data['reason']}" if data.get("reason") else ""
            return "DAT", _severity(data["outcome"]), f"BATCH {key} · {data['outcome']}{reason}"
        if "stop_requested" in changed and data.get("stop_requested"):
            return "USR", "WARN", f"BATCH {key} · STOP REQUESTED"
        return "USR", "INFO", None
    if kind == "unit":
        if op == "drop" or before is None:
            return "PPU", "INFO", None
        if "outcome" in changed and data.get("outcome"):
            return "PPU", _severity(data["outcome"]), (
                f"BATCH {key.split('#')[0]} · {_label(data)} · {data['outcome']}")
        return "PPU", "INFO", None
    return "SYS", "INFO", None


def _ledger_message(record: Mapping[str, Any]) -> tuple[str, str]:
    where = _label(record)
    kind = record.get("type")
    if kind == "cycle":
        reason = f" · {record['reason']}" if record.get("reason") else ""
        retries = max(0, len(record.get("attempts") or []) - 1)
        retry = f" · {retries} retry" if retries else ""
        return _severity(record.get("outcome")), (
            f"CYCLE {record.get('cycle_index')} · {where} · {record.get('outcome')}{retry}{reason}")
    return _severity(record.get("outcome")), (
        f"{str(kind).upper()} · BATCH {record.get('batch_id')} · {where}"
        + (f" · {record['outcome']}" if record.get("outcome") else ""))


# ------------------------------------------------------------------ the log
_OPEN: "weakref.WeakValueDictionary[str, ProductionLog]" = weakref.WeakValueDictionary()
_OPEN_LOCK = threading.Lock()


def _list_diff(old: list[Any], new: list[Any]) -> dict[str, Any] | None:
    """The changed / appended items of a list that kept most of its items,
    or None when writing the whole list is not larger."""
    items = {str(i): item for i, item in enumerate(new) if i >= len(old) or old[i] != item}
    diff = {"len": len(new), "items": items}
    return diff if len(_dumps(diff)) < len(_dumps(new)) else None


def _nested_diff(before: Mapping[str, Any], changed: Mapping[str, Any]
                 ) -> tuple[dict[str, Any], dict[str, Any], dict[str, list[str]]]:
    """Split changed top-level fields into whole values and, for an object
    field that stays an object, only its changed / removed sub-fields; for a
    list that stays a list, only its changed / appended items (``list_in``,
    returned inside ``set_in`` under the ``"[]"`` key)."""
    whole: dict[str, Any] = {}
    set_in: dict[str, Any] = {}
    unset_in: dict[str, list[str]] = {}
    for name, value in changed.items():
        old = before.get(name)
        if isinstance(old, list) and isinstance(value, list) and old:
            diff = _list_diff(old, value)
            if diff is not None:
                set_in.setdefault("[]", {})[name] = diff
            else:
                whole[name] = value
        elif isinstance(old, dict) and isinstance(value, dict) and old:
            sub = {k: v for k, v in value.items() if k not in old or old[k] != v}
            gone = sorted(k for k in old if k not in value)
            if sub:
                set_in[name] = sub
            if gone:
                unset_in[name] = gone
        else:
            whole[name] = value
    return whole, set_in, unset_in


#: JR06 receipt reference marker inside a history record's data.
RECEIPT_REF = "$receipt"
#: JR06 in-record reference: this field equals another field of the record.
SAME_AS = "$same"
_MISSING = object()


def _receipt_ref(receipt: Mapping[str, Any], run_id: str,
                 durable: Mapping[str, Any]) -> dict[str, Any] | None:
    """A reference to the Run's durable receipt plus only the fields that
    differ, or None when inlining is smaller (nothing to share)."""
    changed = {k: v for k, v in receipt.items() if durable.get(k, _MISSING) != v}
    gone = sorted(k for k in durable if k not in receipt)
    if len(_dumps(changed)) * 2 > len(_dumps(receipt)):
        return None
    ref: dict[str, Any] = {"run_id": run_id, "sha256": record_digest(receipt)}
    if changed:
        ref["set"] = changed
    if gone:
        ref["unset"] = gone
    return {RECEIPT_REF: ref}


def _resolve_receipt(value: Any, runs: Mapping[str, Any]) -> Any:
    """The full receipt a reference stands for, verified by digest; an
    unresolvable reference is returned marked, never guessed."""
    if not (isinstance(value, dict) and set(value) == {RECEIPT_REF}):
        return value
    ref = value[RECEIPT_REF]
    run = runs.get(ref.get("run_id"))
    base = run.get("receipt") if isinstance(run, dict) else None
    if isinstance(base, dict):
        receipt = {**base, **(ref.get("set") or {})}
        for name in ref.get("unset") or []:
            receipt.pop(name, None)
        if record_digest(receipt) == ref.get("sha256"):
            return receipt
    return {RECEIPT_REF: {**ref, "unresolved": True}}


def _resolve_data(kind: Any, data: Any, runs: Mapping[str, Any]) -> Any:
    if not isinstance(data, dict):
        return data
    if kind == "transaction" and "receipt" in data:
        data = {**data, "receipt": _resolve_receipt(data["receipt"], runs)}
    binding = data.get("original_job_binding")
    if (kind == "transaction" and isinstance(binding, dict)
            and binding.get(SAME_AS) == "job.original_job_binding"
            and isinstance(data.get("job"), dict)):
        data = {**data, "original_job_binding": data["job"].get("original_job_binding")}
    if isinstance(data.get("transaction_receipts"), list):
        data = {**data, "transaction_receipts": [
            _resolve_receipt(item, runs) for item in data["transaction_receipts"]]}
    return data


def _resolving(path: Path, limit: int | None = None
               ) -> Iterator[tuple[int, int, dict[str, Any]]]:
    """``iter_committed`` with every receipt reference resolved against the
    Run state of the same file at that commit (checkpoint + later records)."""
    runs: dict[str, dict[str, Any]] = {}
    pending: list[tuple[int, int, dict[str, Any]]] = []
    for offset, length, record in iter_committed(path, limit=limit):
        if record.get("kind") == "run":
            try:
                _apply({"run": runs}, record)
            except ProductionLogError:
                pass  # history stays readable; references to it stay unresolved
        pending.append((offset, length, record))
        span = record.get("group")
        if span is not None and record["seq"] != span[0] + span[1] - 1:
            continue  # a group resolves against its own post-commit state
        for item in pending:
            entry = item[2]
            if entry.get("kind") in ("ledger", "history", "transaction"):
                entry = {**entry, "data": _resolve_data(entry["kind"], entry.get("data"), runs)}
            yield item[0], item[1], entry
        pending = []


class ProductionLog:
    """The single writer of one production-log directory."""

    def __init__(self, directory: Path, *, clock: Callable[[], datetime] = _utcnow,
                 free_bytes: Callable[[Path], int] | None = None) -> None:
        self.directory = Path(directory)
        self.clock = clock
        self._free_bytes = free_bytes or _statvfs_free
        self._lock = threading.RLock()
        self._failure: str | None = None
        self._superseded = False
        self._fd: int | None = None
        self._lock_fd: int | None = None
        self._file: str | None = None
        self._size = 0
        self._checkpoint_bytes = 0
        self._active_stamp: tuple[int, ...] | None = None
        self._head_stamp: tuple[int, ...] | None = None
        self._console: collections.deque[dict[str, Any]] = collections.deque(maxlen=CONSOLE_CAPACITY)
        self._ledger_offsets: dict[str, list[tuple[str, int, int]]] = {}
        self._refs_cache: dict[str, tuple[int, int, dict[str, set[str]]]] = {}
        #: Persistence counters (benchmark / diagnostics), cumulative.
        self.stats: collections.Counter[str] = collections.Counter()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with _OPEN_LOCK:
            previous = _OPEN.get(str(self.directory.resolve()))
            if previous is not None:
                previous._supersede()
            self._acquire_directory_lock()
            _OPEN[str(self.directory.resolve())] = self
        try:
            settings = self._read_settings()
            self.max_file_bytes = settings["max_file_bytes"]
            self.min_free_bytes = settings["min_free_bytes"]
            self._state, self._seq, self.recovered_from, tail, self.fresh = _recover(self.directory)
            for record in tail:
                self._console_add(record)
            self.rotate("startup")
        except BaseException:
            self.close()
            raise

    # ------------------------------------------------------------ lifecycle
    def _acquire_directory_lock(self) -> None:
        fd = os.open(self.directory / LOCK_NAME, os.O_RDWR | os.O_CREAT | _BINARY, 0o600)
        try:
            if os.name == "nt":
                # Byte zero is locked even when the lock file is empty.
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise ProductionLogError(
                "PRODUCTION_LOG_LOCKED",
                f"{self.directory} is in use by another Manager process") from exc
        self._lock_fd = fd

    def _supersede(self) -> None:
        """A newer instance of this process owns the directory (restart)."""
        with self._lock:
            self._superseded = True
            self._close_file()
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None

    def __del__(self) -> None:
        # Raw descriptors are not closed by garbage collection on their own:
        # an instance nobody holds any more must not keep its lock and file.
        for name in ("_fd", "_lock_fd"):
            fd = getattr(self, name, None)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                setattr(self, name, None)

    def close(self) -> None:
        with _OPEN_LOCK:
            if _OPEN.get(str(self.directory.resolve())) is self:
                del _OPEN[str(self.directory.resolve())]
        self._supersede()

    def _close_file(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            finally:
                self._fd = None

    # ------------------------------------------------------------- settings
    def _read_settings(self) -> dict[str, int]:
        settings = {"max_file_bytes": DEFAULT_MAX_FILE_BYTES,
                    "min_free_bytes": DEFAULT_MIN_FREE_BYTES}
        path = self.directory / SETTINGS_NAME
        if path.exists():
            try:
                stored = json.loads(path.read_text(encoding="utf-8"))
                settings.update(self._validate_settings(stored))
            except (OSError, ValueError, TypeError) as exc:
                raise ProductionLogError("PRODUCTION_LOG_SETTINGS_INVALID", str(exc)) from exc
        return settings

    @staticmethod
    def _validate_settings(values: Mapping[str, Any]) -> dict[str, int]:
        if not isinstance(values, Mapping) or set(values) - {"max_file_bytes", "min_free_bytes"}:
            raise ValueError("settings accept max_file_bytes and min_free_bytes only")
        result = {}
        if "max_file_bytes" in values:
            value = values["max_file_bytes"]
            if type(value) is not int or not MIN_MAX_FILE_BYTES <= value <= MAX_MAX_FILE_BYTES:
                raise ValueError(f"max_file_bytes must be an integer from "
                                 f"{MIN_MAX_FILE_BYTES} to {MAX_MAX_FILE_BYTES}")
            result["max_file_bytes"] = value
        if "min_free_bytes" in values:
            value = values["min_free_bytes"]
            if type(value) is not int or not 0 <= value <= MAX_MAX_FILE_BYTES:
                raise ValueError("min_free_bytes must be an integer from 0 to "
                                 f"{MAX_MAX_FILE_BYTES}")
            result["min_free_bytes"] = value
        return result

    def settings(self) -> dict[str, Any]:
        return {"max_file_bytes": self.max_file_bytes, "min_free_bytes": self.min_free_bytes,
                "default_max_file_bytes": DEFAULT_MAX_FILE_BYTES,
                "min_max_file_bytes": MIN_MAX_FILE_BYTES,
                "max_max_file_bytes": MAX_MAX_FILE_BYTES}

    def update_settings(self, values: Mapping[str, Any]) -> dict[str, Any]:
        validated = self._validate_settings(values)
        with self._lock:
            self.verify_durable()
            merged = {"max_file_bytes": self.max_file_bytes,
                      "min_free_bytes": self.min_free_bytes, **validated}
            notice = self._notice("USR", "INFO", "LOG SETTINGS · max file "
                                  f"{merged['max_file_bytes']} B · reserve {merged['min_free_bytes']} B")
            if merged["max_file_bytes"] < self.max_file_bytes:
                # Refuse an unusable lower limit before persisting settings.
                # Preview with the longest valid name and full UTC precision.
                now = self.clock().replace(microsecond=999999)
                checkpoint = self._checkpoint_records(
                    "99999999_999999_999999.jsonl", "settings",
                    previous="99999999_999999_999999.jsonl",
                    max_file_bytes=merged["max_file_bytes"])
                frames = self._frame(checkpoint, now, account=False)
                notice_frames = self._frame([notice], now, account=False,
                                            first_seq=self._seq + len(frames) + 1)
                if sum(len(line) for line, _ in frames + notice_frames) > merged["max_file_bytes"]:
                    raise ValueError("max_file_bytes cannot hold the recovery checkpoint and settings record")
            _atomic_write(self.directory / SETTINGS_NAME, _dumps(merged) + b"\n")
            self.max_file_bytes = merged["max_file_bytes"]
            self.min_free_bytes = merged["min_free_bytes"]
            if self._size > self.max_file_bytes:
                self.rotate("settings")
            self._commit([notice])
        return self.settings()

    # ------------------------------------------------------------ admission
    @property
    def superseded(self) -> bool:
        return self._superseded

    def failure(self) -> str | None:
        return self._failure

    @staticmethod
    def _file_stamp(info: os.stat_result) -> tuple[int, ...]:
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
                info.st_ctime_ns, info.st_nlink)

    def _check_active(self, expected_size: int, *, unchanged: bool) -> tuple[int, ...]:
        """The named file, not merely an open descriptor, must be durable."""
        try:
            if self._fd is None or self._file is None:
                raise OSError("no active production log")
            fd_stat = os.fstat(self._fd)
            stamp = self._file_stamp(fd_stat)
            named = self._file_stamp(_stat_named_file(self.directory / self._file))
            if (stamp != named or fd_stat.st_nlink != 1
                    or fd_stat.st_size != expected_size
                    or (unchanged and stamp != self._active_stamp)):
                raise OSError("active file was changed, removed or replaced")
            return stamp
        except OSError as exc:
            self._failure = "PRODUCTION_LOG_ACTIVE_FILE_CHANGED"
            raise ProductionLogError(self._failure, str(exc)) from exc

    def verify_durable(self) -> None:
        """Refuse new work or evidence ACK after observed external file loss.

        The directory is Manager-owned. This detects changes at each durable
        boundary; it cannot protect against arbitrary deletion after a check.
        """
        with self._lock:
            if self._superseded:
                raise ProductionLogError("PRODUCTION_LOG_SUPERSEDED",
                                         "a newer Manager instance owns this production log")
            if self._failure is not None:
                raise ProductionLogError(self._failure, "production log failure is latched")
            self._check_active(self._size, unchanged=True)
            self._check_head()

    def _check_head(self) -> None:
        try:
            if self._file_stamp(_stat_named_file(self.directory / HEAD_NAME)) != self._head_stamp:
                raise OSError("HEAD was changed or replaced")
        except OSError as exc:
            self._failure = "PRODUCTION_LOG_HEAD_CHANGED"
            raise ProductionLogError(self._failure, str(exc)) from exc

    def admission_refusal(self) -> str | None:
        """Why new work must not start now, or None (capacity protection)."""
        with self._lock:
            try:
                self.verify_durable()
                if self.min_free_bytes and self._free_bytes(self.directory) < self.min_free_bytes:
                    return "PRODUCTION_LOG_STORAGE_LOW"
            except ProductionLogError as exc:
                return exc.code
            except OSError:
                return "PRODUCTION_LOG_STORAGE_UNOBSERVABLE"
            return None

    # ---------------------------------------------------------------- state
    def entities(self, kind: str) -> dict[str, Any]:
        """A private copy: the durable image is never aliased by a caller,
        or an in-place change would look already written and be lost."""
        with self._lock:
            return copy.deepcopy(self._state.get(kind, {}))

    # --------------------------------------------------------------- writes
    def _notice(self, category: str, severity: str, message: str,
                **data: Any) -> dict[str, Any]:
        return {"kind": "log", "category": category, "severity": severity,
                "message": message, **({"data": data} if data else {})}

    def notice(self, category: str, severity: str, message: str, **data: Any) -> None:
        if category not in CATEGORIES or severity not in SEVERITIES:
            raise ValueError("category/severity")
        with self._lock:
            self._commit([self._notice(category, severity, message, **data)])

    def operator_event(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Bounded, explicitly browser-reported observations, never Job evidence.

        Browser ingress uses the existing declared-PPU capability boundary.
        The caller cannot supply a durable-state operation, severity, timestamp,
        result, digest or evidence category. Do not send credentials or raw
        gateway responses here.
        """
        event_types = {
            "TARGET_SELECTED": ("USR", "INFO"),
            "IC_SELECTED": ("USR", "INFO"),
            "SOURCE_SELECTED": ("USR", "INFO"),
            "IMAGE_SELECTED": ("USR", "INFO"),
            "OPERATIONS_SELECTED": ("USR", "INFO"),
            "SITES_SELECTED": ("USR", "INFO"),
            "PRODUCTION_SET": ("USR", "INFO"),
            "STATUS_LOST": ("NET", "WARN"),
            "STATUS_RESTORED": ("NET", "INFO"),
            "READ_SAVED": ("DAT", "INFO"),
            "READ_SAVE_FAILED": ("SYS", "WARN"),
        }
        if set(body) != {"mode", "event", "ppu_alias", "detail"}:
            raise ValueError("operator event requires mode, event, ppu_alias and detail")
        mode, event, alias, detail = (body[k] for k in ("mode", "event", "ppu_alias", "detail"))
        if (not isinstance(mode, str) or mode not in ("EMode", "PMode")
                or not isinstance(event, str) or event not in event_types
                or not isinstance(alias, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", alias)
                or not isinstance(detail, str) or not 1 <= len(detail) <= 400
                or any(ord(char) < 32 or ord(char) == 127 for char in detail)):
            raise ValueError("invalid operator event")
        category, severity = event_types[event]
        with self._lock:
            record = self._commit([self._notice(
                category, severity, detail,
                origin="browser_reported", mode=mode, event=event, ppu_alias=alias,
                detail=detail)])[0]
            return {"seq": record["seq"]}

    def sync(self, changed: Mapping[str, Mapping[str, Mapping[str, Any]]], *,
             members: Mapping[str, Iterable[str]],
             ledger: Iterable[tuple[str, Mapping[str, Any]]] = (),
             evidence: Mapping[str, Any] | None = None) -> int:
        """Make the durable working set of these kinds equal to the caller's.

        ``members`` names every retained key of each kind: a durable entity
        outside it is dropped. ``changed`` carries the current value of every
        retained entity that may differ from its durable image; a retained
        entity not in it is unchanged by contract and is not compared. Appends
        one ``put``/``patch``/``drop`` per changed entity (only the changed
        top-level fields), and the given ledger records, as one atomic commit.
        Nothing changed means nothing is written. Returns the number of
        records written. ``evidence`` (full transaction evidence, whose digest
        the caller already put in its Run) commits atomically with that Run
        change.
        """
        retained = {kind: frozenset(keys) for kind, keys in members.items()}
        if not set(changed) <= set(retained):
            raise ValueError("changed entities of a kind without members")
        for kind, current in changed.items():
            if not retained[kind].issuperset(current):
                raise ValueError(f"changed {kind} entity is not a retained member")
        with self._lock:
            pending: list[dict[str, Any]] = []
            dropped_batches = []
            for kind, keep in retained.items():
                current = changed.get(kind, {})
                durable = self._state.get(kind, {})
                for key, value in current.items():
                    before = durable.get(key)
                    if before is None:
                        pending.append(self._entity(kind, key, "put", None, value, value))
                        continue
                    fields = {name: field for name, field in value.items()
                              if name not in before or before[name] != field}
                    removed = [name for name in before if name not in value]
                    if fields or removed:
                        record = self._entity(kind, key, "patch", before, value, fields)
                        whole, set_in, unset_in = _nested_diff(before, fields)
                        record.pop("set")
                        lists = set_in.pop("[]", None)
                        if lists:
                            record["list_in"] = lists
                        if whole:
                            record["set"] = whole
                        if set_in:
                            record["set_in"] = set_in
                        if unset_in:
                            record["unset_in"] = unset_in
                        if removed:
                            record["unset"] = sorted(removed)
                        pending.append(record)
                for key in [key for key in durable if key not in keep]:
                    pending.append(self._entity(kind, key, "drop", durable[key], None, ()))
                    if kind == "batch":
                        dropped_batches.append(key)
            for batch_id in dropped_batches:
                self._ledger_offsets.pop(batch_id, None)
                if batch_id in self._state.get("index", {}):
                    pending.append({"kind": "index", "key": batch_id, "op": "drop",
                                    "category": "DAT", "severity": "INFO"})
            if evidence is not None:
                pending.append(self._transaction_entry(evidence))
            ledger = list(ledger)
            if not pending and not ledger:
                self.verify_durable()  # a no-op persistence request still fails closed
                return 0
            self._commit(pending, ledger=ledger)  # verifies before writing
            return len(pending) + len(ledger)

    def _entity(self, kind: str, key: str, op: str, before: Mapping[str, Any] | None,
                after: Mapping[str, Any] | None, fields: Any) -> dict[str, Any]:
        category, severity, message = classify(
            kind, key, op, before, after, fields.keys() if isinstance(fields, Mapping) else ())
        record: dict[str, Any] = {"kind": kind, "key": key, "op": op,
                                  "category": category, "severity": severity}
        if op == "put":
            record["data"] = after
        elif op == "patch":
            record["set"] = fields
        if message:
            record["message"] = message
        return record

    def ledger(self, batch_id: str, record: Mapping[str, Any]) -> dict[str, Any]:
        """Durably append one Batch history record; returns it as stored."""
        with self._lock:
            return self._commit([], ledger=[(batch_id, record)])[0]["data"]

    @staticmethod
    def _transaction_entry(record: Mapping[str, Any]) -> dict[str, Any]:
        data = {**record, "record_id": record_digest(record)}
        job = data.get("job")
        if (isinstance(job, dict) and "original_job_binding" in job
                and data.get("original_job_binding") == job["original_job_binding"]):
            # JR06: the Job's own copy is the one stored.
            data["original_job_binding"] = {SAME_AS: "job.original_job_binding"}
        return {"kind": "transaction", "key": str(record.get("run_id") or ""),
                "category": "DAT", "severity": _severity(record.get("outcome")),
                "message": f"EVIDENCE · {record.get('job_id')} · {_label(record)} · "
                           f"{record.get('outcome')} · durable", "data": data}

    def transaction(self, record: Mapping[str, Any]) -> str:
        """Durably append full transaction evidence; returns its record_id."""
        with self._lock:
            self._commit([self._transaction_entry(record)])
        return record_digest(record)

    def history_record(self, record: Mapping[str, Any]) -> str:
        """Durably append a Production History record that is not part of a
        Batch's Cycle History (e.g. a terminal UNKNOWN/BLOCKED Site)."""
        digest = record_digest(record)
        severity, message = _ledger_message(record)
        with self._lock:
            self._commit([{"kind": "history", "key": str(record.get("batch_id") or ""),
                           "category": "DAT", "severity": severity, "message": message,
                           "data": {**record, "record_id": digest}}])
        return digest

    def _ledger_records(self, ledger: Iterable[tuple[str, Mapping[str, Any]]]
                        ) -> list[dict[str, Any]]:
        out = []
        for batch_id, record in ledger:
            data = dict(record)
            data["record_id"] = record_digest(record)
            severity, message = _ledger_message(data)
            framed = {"kind": "ledger", "key": batch_id, "category": "DAT",
                      "severity": severity, "message": message, "data": data}
            out.append(framed)
        return out

    def _commit(self, pending: list[dict[str, Any]], *,
                ledger: Iterable[tuple[str, Mapping[str, Any]]] = ()) -> list[dict[str, Any]]:
        """Write ``pending`` + ledger records as one durable group (lock held)."""
        if self._superseded:
            raise ProductionLogError("PRODUCTION_LOG_SUPERSEDED",
                                     "a newer Manager instance owns this production log")
        if self._failure is not None:
            raise ProductionLogError(self._failure, "production log write failure is latched")
        ledger_records = self._ledger_records(ledger)
        records = pending + ledger_records
        self._refer_receipts(records)
        # Do not hide an externally lost file behind a new checkpoint.
        self.verify_durable()
        now = self.clock()
        if self._file is not None and self._file_day(self._file) < now.strftime("%Y%m%d"):
            self.rotate("date")
        frames = self._frame(records + self._index_records(ledger_records), now)
        if any(len(line) > MAX_RECORD_BYTES for line, _ in frames):
            self._failure = "PRODUCTION_LOG_RECORD_TOO_LARGE"
            raise ProductionLogError(self._failure, "a record exceeds the hard record limit")
        size = sum(len(line) for line, _ in frames)
        if self._size > self._checkpoint_bytes and self._size + size > self.max_file_bytes:
            self.rotate("size")
            frames = self._frame(records + self._index_records(ledger_records), now)
        return self._write(frames)

    def _refer_receipts(self, records: list[dict[str, Any]]) -> None:
        """JR06: a history record never repeats a receipt the log already
        holds. Each receipt equal (or nearly equal) to its Run's receipt as
        of this commit becomes a reference plus the differing fields; the
        full receipt is stored once, in the Run's own records."""
        if not any(r.get("kind") in ("ledger", "history", "transaction") for r in records):
            return
        runs = dict(self._state.get("run", {}))
        scratch = {"run": runs}
        for record in records:
            if record.get("kind") == "run":
                _apply(scratch, {**record, "seq": 0})

        def refer(receipt: Any, candidates: Iterable[Any]) -> Any:
            if not isinstance(receipt, dict):
                return receipt
            for run_id in candidates:
                durable = (runs.get(run_id) or {}).get("receipt")
                if isinstance(durable, dict):
                    ref = _receipt_ref(receipt, run_id, durable)
                    if ref is not None:
                        return ref
            return receipt

        for record in records:
            kind, data = record.get("kind"), record.get("data")
            if kind not in ("ledger", "history", "transaction") or not isinstance(data, dict):
                continue
            data = dict(data)
            if kind == "transaction" and "receipt" in data:
                data["receipt"] = refer(data["receipt"], [data.get("run_id")])
            receipts = data.get("transaction_receipts")
            if isinstance(receipts, list):
                attempts = [a.get("run_id") for a in data.get("attempts") or []
                            if isinstance(a, dict)]
                data["transaction_receipts"] = [
                    refer(item, [item.get("run_id")] + attempts if isinstance(item, dict)
                          else attempts) for item in receipts]
            record["data"] = data

    def _index_records(self, ledger_records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """A Batch's first ledger record in the active file indexes that file in
        the same commit, so the Batch's Cycle History is always findable."""
        index_records: list[dict[str, Any]] = []
        for record in ledger_records:
            entry = self._state.get("index", {}).get(record["key"])
            files = list(entry["files"]) if entry else []
            if self._file not in files and not any(r["key"] == record["key"] for r in index_records):
                index_records.append({"kind": "index", "key": record["key"],
                                      "op": "put" if entry is None else "patch",
                                      "category": "DAT", "severity": "INFO",
                                      **({"data": {"files": files + [self._file]}} if entry is None
                                         else {"set": {"files": files + [self._file]}})})
        return index_records

    def _frame(self, records: list[dict[str, Any]], now: datetime, *,
               account: bool = True, first_seq: int | None = None
               ) -> list[tuple[bytes, dict[str, Any]]]:
        """``(line, record)`` per record: serialized once, applied as written."""
        at = now.isoformat()
        first = self._seq + 1 if first_seq is None else first_seq
        count = len(records)
        frames = []
        for offset, record in enumerate(records):
            framed = {"seq": first + offset, "at": at, **record}
            if count > 1:
                framed["group"] = [first, count]
            frames.append((_dumps(framed) + b"\n", framed))
        if account:
            self.stats["serialized_bytes"] += sum(len(line) for line, _ in frames)
        return frames

    def _write(self, frames: list[tuple[bytes, dict[str, Any]]]) -> list[dict[str, Any]]:
        if any(len(line) > MAX_RECORD_BYTES for line, _ in frames):
            self._failure = "PRODUCTION_LOG_RECORD_TOO_LARGE"
            raise ProductionLogError(self._failure, "a record exceeds the hard record limit")
        size = sum(len(line) for line, _ in frames)
        if self._size + size > self.max_file_bytes:
            self._failure = "PRODUCTION_LOG_FILE_LIMIT"
            raise ProductionLogError(self._failure,
                                     "checkpoint or atomic commit cannot fit within max_file_bytes")
        data = b"".join(line for line, _ in frames)
        assert self._fd is not None
        start = self._size
        # The named file was verified just before, under this lock, by every
        # caller (_commit: verify_durable or a rotation; rotate: the new file).
        try:
            view = memoryview(data)
            while view:
                count = os.write(self._fd, view)
                view = view[count:]
            os.fsync(self._fd)
        except OSError as exc:
            # Undo a partial append; a torn tail would be skipped anyway.
            try:
                os.ftruncate(self._fd, start)
            except OSError:
                pass
            self._failure = ("PRODUCTION_LOG_STORAGE_FULL" if exc.errno in (errno.ENOSPC, errno.EDQUOT)
                             else f"PRODUCTION_LOG_WRITE_{type(exc).__name__}")
            raise ProductionLogError(self._failure, str(exc)) from exc
        # An unlinked fd can accept write/fsync successfully. Verify the
        # directory entry before publishing this commit to the working set.
        self._active_stamp = self._check_active(start + len(data), unchanged=False)
        if self._head_stamp is not None:
            self._check_head()
        self.stats["write_calls"] += 1
        self.stats["fsync_calls"] += 1
        self.stats["bytes_written"] += len(data)
        self.stats["records"] += len(frames)
        written = []
        position = start
        for line, record in frames:
            # The image must never alias a caller's objects (see entities()).
            record = json.loads(line) if record.get("op") in ("put", "patch") else record
            _apply(self._state, record)
            self._seq = record["seq"]
            if record.get("kind") == "ledger" and record["key"] in self._ledger_offsets:
                self._ledger_offsets[record["key"]].append((self._file, position, len(line)))
            position += len(line)
            self._console_add(record)
            written.append(record)
        self._size = position
        return written

    @staticmethod
    def _console_entry(record: Mapping[str, Any]) -> dict[str, Any] | None:
        message = record.get("message")
        if not message:
            return None
        return {"seq": record["seq"], "at": record.get("at"),
                "category": record.get("category", "SYS"),
                "severity": record.get("severity", "INFO"),
                "kind": record.get("kind"), "message": message}

    def _console_add(self, record: Mapping[str, Any]) -> None:
        entry = self._console_entry(record)
        if entry is not None:
            self._console.append(entry)

    # ------------------------------------------------------------- rotation
    @staticmethod
    def _file_day(name: str) -> str:
        return name[:8]

    def _next_name(self) -> str:
        stamp = self.clock().strftime("%Y%m%d_%H%M%S")
        files = _log_files(self.directory)
        newest = files[-1] if files else None
        # Clock rollback never makes a new file sort before an older one.
        if newest is not None and stamp <= newest[:15]:
            stamp = newest[:15]
        for counter in range(0, 1000000):
            name = f"{stamp}.jsonl" if counter == 0 else f"{stamp}_{counter:02d}.jsonl"
            if newest is not None and file_order(name) <= file_order(newest):
                continue
            try:
                _create_checkpoint_file(self.directory / name)
            except FileExistsError:
                continue
            return name
        raise ProductionLogError("PRODUCTION_LOG_NAME_EXHAUSTED", stamp)

    def _checkpoint_records(self, name: str, reason: str, *,
                            previous: str | None,
                            max_file_bytes: int | None = None) -> list[dict[str, Any]]:
        entity_count = sum(len(table) for table in self._state.values())
        records: list[dict[str, Any]] = [{
            "kind": "checkpoint", "category": "SYS", "severity": "INFO",
            "message": f"LOG FILE {name} · {reason.upper()} · checkpoint {entity_count} entities",
            "data": {"schema": SCHEMA, "reason": reason,
                     "previous_file": previous,
                     "entities": entity_count, "max_file_bytes": (
                         self.max_file_bytes if max_file_bytes is None else max_file_bytes)}}]
        for kind in ENTITY_KINDS:
            for key, value in self._state.get(kind, {}).items():
                records.append({"kind": kind, "key": key, "op": "put", "data": value,
                                "checkpoint": True})
        return records

    def rotate(self, reason: str = "manual") -> str:
        """Close the active file; open a new one that starts with a checkpoint."""
        with self._lock:
            if self._superseded:
                raise ProductionLogError("PRODUCTION_LOG_SUPERSEDED",
                                         "a newer Manager instance owns this production log")
            if self._failure is not None:
                raise ProductionLogError(self._failure, "production log write failure is latched")
            previous = self._file
            if self._fd is not None:
                self.verify_durable()
            try:
                name = self._next_name()
                fd = os.open(self.directory / name, os.O_WRONLY | os.O_APPEND | _BINARY)
            except OSError as exc:
                self._failure = f"PRODUCTION_LOG_ROTATION_{type(exc).__name__}"
                raise ProductionLogError(self._failure, str(exc)) from exc
            self._close_file()
            self._fd, self._file, self._size, self._checkpoint_bytes = fd, name, 0, 0
            self._active_stamp = self._check_active(0, unchanged=False)
            records = self._checkpoint_records(name, reason, previous=previous)
            state = self._state
            self._state = {}
            try:
                self._write(self._frame(records, self.clock()))
                if os.name != "nt":
                    _fsync_directory(self.directory)
                _atomic_write(self.directory / HEAD_NAME, _dumps(
                    {"schema": SCHEMA, "checkpoint_file": name,
                     "updated_at": self.clock().isoformat()}) + b"\n")
                self._head_stamp = self._file_stamp(_stat_named_file(self.directory / HEAD_NAME))
                self.verify_durable()
            except (OSError, ProductionLogError) as exc:
                self._state = state
                if self._failure is None:
                    self._failure = f"PRODUCTION_LOG_ROTATION_{type(exc).__name__}"
                raise ProductionLogError(self._failure, str(exc)) from exc
            self._checkpoint_bytes = self._size
            self.stats["rotations"] += 1
            return name

    # ---------------------------------------------------------- file access
    def _protected_keys(self) -> dict[str, set[str]]:
        runs, batches = set(), set()
        for key, run in self._state.get("run", {}).items():
            receipt = run.get("receipt") if isinstance(run.get("receipt"), dict) else {}
            plan = run.get("plan") if isinstance(run.get("plan"), dict) else {}
            if (run.get("outcome") in (None, "OUTCOME_UNKNOWN")
                    or receipt.get("evidence_ack_pending") is True
                    or (plan.get("execution_owner_id") and not run.get("lane_released"))):
                runs.add(key)
        for key, batch in self._state.get("batch", {}).items():
            if batch.get("outcome") in (None, "OUTCOME_UNKNOWN") or batch.get("state") != "finished":
                batches.add(key)
        ledger_files = {name for entry in self._state.get("index", {}).values()
                        for name in entry.get("files", [])}
        return {"run": runs, "batch": batches, "ledger_files": ledger_files}

    def _file_refs(self, name: str) -> dict[str, set[str]]:
        path = self.directory / name
        stat = path.stat()
        cached = self._refs_cache.get(name)
        if cached is not None and cached[:2] == (stat.st_size, stat.st_mtime_ns):
            return cached[2]
        refs: dict[str, set[str]] = {"run": set(), "batch": set()}
        for _offset, _length, record in iter_committed(path):
            kind, key = record.get("kind"), record.get("key")
            if kind == "run" or kind == "transaction":
                refs["run"].add(str(key))
            elif kind in ("batch", "ledger", "history"):
                refs["batch"].add(str(key))
            elif kind == "unit":
                refs["batch"].add(str(key).split("#")[0])
        self._refs_cache[name] = (stat.st_size, stat.st_mtime_ns, refs)
        return refs

    def _file_state(self, name: str, protected: Mapping[str, set[str]]) -> tuple[str, str | None]:
        if name == self._file:
            return "ACTIVE", "the active file holds the recovery checkpoint and is being written"
        if name in protected["ledger_files"]:
            return "PROTECTED", "holds Cycle History of a retained Batch"
        refs = self._file_refs(name)
        if refs["run"] & protected["run"]:
            return "PROTECTED", "holds an unresolved, unacknowledged or lane-held Run"
        if refs["batch"] & protected["batch"]:
            return "PROTECTED", "holds an unfinished or OUTCOME_UNKNOWN Batch"
        return "CLOSED", None

    def files(self) -> list[dict[str, Any]]:
        with self._lock:
            protected = self._protected_keys()
            result = []
            for name in _log_files(self.directory):
                try:
                    size = (self.directory / name).stat().st_size
                    state, reason = self._file_state(name, protected)
                except FileNotFoundError:
                    continue  # deleted externally while listing
                result.append({"name": name, "size": size, "state": state,
                               "deletable": state == "CLOSED", "reason": reason})
            return result

    def _checked_name(self, name: str) -> Path:
        if not isinstance(name, str) or not FILE_RE.fullmatch(name):
            raise ProductionLogError("PRODUCTION_LOG_FILE_INVALID", "not a production log file name")
        path = self.directory / name
        if not path.is_file():
            raise ProductionLogError("PRODUCTION_LOG_FILE_NOT_FOUND", name)
        return path

    def read_chunk(self, name: str, offset: int, limit: int) -> dict[str, Any]:
        """A byte range of one file, for download (ASCII, so always text)."""
        if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= 8 * 1024 * 1024:
            raise ProductionLogError("PRODUCTION_LOG_RANGE_INVALID", "offset >= 0, limit 1..8 MiB")
        with self._lock:
            path = self._checked_name(name)
            size = self._size if name == self._file else path.stat().st_size
        with path.open("rb") as stream:
            stream.seek(offset)
            data = stream.read(max(0, min(limit, size - offset)))
        return {"name": name, "offset": offset, "size": size,
                "next_offset": offset + len(data), "eof": offset + len(data) >= size,
                "data": data.decode("ascii", errors="replace")}

    def delete_file(self, name: str) -> dict[str, Any]:
        with self._lock:
            path = self._checked_name(name)
            state, reason = self._file_state(name, self._protected_keys())
            if state != "CLOSED":
                raise ProductionLogError("PRODUCTION_LOG_FILE_PROTECTED", f"{name}: {reason}")
            size = path.stat().st_size
            if os.name == "nt":
                # Remove the canonical closed-file name via a write-through
                # rename before unlinking; no recovery file may reach here.
                retired = path.with_name(f".{path.name}.{os.getpid()}.deleted")
                _publish_file(path, retired, replace=False)
                retired.unlink()
            else:
                path.unlink()
                _fsync_directory(self.directory)
            self._refs_cache.pop(name, None)
            self._commit([self._notice("USR", "WARN", f"LOG FILE DELETED · {name} · {size} B",
                                       file=name, size=size)])
            return {"name": name, "deleted": True, "size": size}

    def console(self, after: int = 0, limit: int = 500) -> dict[str, Any]:
        with self._lock:
            events = [event for event in self._console if event["seq"] > after][:limit]
            oldest = self._console[0]["seq"] if self._console else None
            return {"events": events, "last_seq": self._seq, "oldest_seq": oldest,
                    "next_after": events[-1]["seq"] if events else max(after, 0),
                    "active_file": self._file, "failure": self._failure}

    def console_history(self, day: str, before: int = 0,
                        limit: int = 500) -> dict[str, Any]:
        """Latest/older bounded UTC-day Console pages from persisted records.

        Scan candidate files on demand, newest first. A file name never goes
        backwards on clock rollback, so a later-named file may contain events
        for this day. Never reconstruct browser observations from Batch data.
        """
        if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise ValueError("date must be YYYY-MM-DD")
        day_key = datetime.strptime(day, "%Y-%m-%d").strftime("%Y%m%d")
        if type(before) is not int or before < 0 or not 1 <= limit <= 2000:
            raise ValueError("invalid Console history cursor or limit")
        with self._lock:
            active, active_size, last_seq = self._file, self._size, self._seq
            failure = self._failure
            names = [name for name in _log_files(self.directory) if name[:8] >= day_key]
        newest: list[dict[str, Any]] = []
        for name in reversed(names):
            # Keep only the newest needed records of this file in memory.
            page: collections.deque[dict[str, Any]] = collections.deque(maxlen=limit + 1)
            try:
                for _offset, _length, record in iter_committed(
                        self.directory / name, limit=active_size if name == active else None):
                    if (record["seq"] > last_seq or (before and record["seq"] >= before)
                            or str(record.get("at", ""))[:10] != day):
                        continue
                    entry = self._console_entry(record)
                    if entry is not None:
                        page.append(entry)
            except FileNotFoundError:
                continue  # explicitly deleted history is no longer available
            newest.extend(reversed(page))
            if len(newest) > limit:
                break
        events = list(reversed(newest[:limit]))
        return {"events": events, "last_seq": last_seq, "active_file": active,
                "failure": failure, "next_after": events[-1]["seq"] if events else 0,
                "next_before": events[0]["seq"] if len(newest) > limit else None}

    # ---------------------------------------------------------------- reads
    def _scan_ledgers(self, names: Iterable[str]) -> dict[str, list[tuple[str, int, int]]]:
        found: dict[str, list[tuple[str, int, int]]] = collections.defaultdict(list)
        for name in names:
            path = self.directory / name
            if not path.exists():
                raise ProductionLogError("PRODUCTION_LOG_FILE_MISSING",
                                         f"{name} holding Cycle History is missing")
            limit = self._size if name == self._file else None
            for offset, length, record in iter_committed(path, limit=limit):
                if record.get("kind") == "ledger":
                    found[str(record.get("key"))].append((name, offset, length))
        return found

    def _ledger_index(self, batch_id: str) -> list[tuple[str, int, int]]:
        index = self._ledger_offsets.get(batch_id)
        if index is None:
            entry = self._state.get("index", {}).get(batch_id)
            names = list(entry["files"]) if entry else []
            index = self._scan_ledgers(names).get(batch_id, [])
            self._ledger_offsets[batch_id] = index
        return index

    def _read_entries(self, entries: list[tuple[str, int, int]]) -> list[dict[str, Any] | None]:
        result: list[dict[str, Any] | None] = []
        handles: dict[str, Any] = {}
        try:
            for name, offset, length in entries:
                stream = handles.get(name)
                if stream is None:
                    stream = handles[name] = (self.directory / name).open("rb")
                stream.seek(offset)
                try:
                    record = json.loads(stream.read(length))
                    result.append(record.get("data"))
                except ValueError:
                    result.append(None)
        except FileNotFoundError as exc:
            raise ProductionLogError("PRODUCTION_LOG_FILE_MISSING", str(exc)) from exc
        finally:
            for stream in handles.values():
                stream.close()
        return result

    def ledger_page(self, batch_id: str, offset: int,
                    limit: int) -> tuple[int, list[tuple[int, dict[str, Any] | None]]]:
        with self._lock:
            index = list(self._ledger_index(batch_id))
        total = len(index)
        end = min(total, offset + limit)
        if offset >= total:
            return total, []
        records = self._read_entries(index[offset:end])
        return total, list(zip(range(offset, end), records))

    def ledger_records(self, batch_id: str) -> list[dict[str, Any]]:
        with self._lock:
            index = list(self._ledger_index(batch_id))
        return [record for record in self._read_entries(index) if record is not None]

    def has_ledger(self, batch_id: str) -> bool:
        with self._lock:
            return batch_id in self._state.get("index", {})

    def history(self, predicate: Callable[[Mapping[str, Any]], bool], *,
                days: Iterable[str] | None = None) -> Iterator[dict[str, Any]]:
        """History records (ledger + transaction), oldest first.

        ``days`` (YYYYMMDD) limits the scan to files named for those days.
        """
        with self._lock:
            names = _log_files(self.directory)
            active, active_size = self._file, self._size
        if days is not None:
            wanted = set(days)
            names = [name for name in names if name[:8] in wanted]
        for name in names:
            try:
                limit = active_size if name == active else None
                for _offset, _length, record in _resolving(self.directory / name, limit=limit):
                    if (record.get("kind") in HISTORY_KINDS
                            and predicate(record)):
                        yield record
            except FileNotFoundError:
                continue  # deleted by the user (or externally) meanwhile


def live_log(directory: Path) -> ProductionLog | None:
    """The instance of this process that owns ``directory``, if any."""
    with _OPEN_LOCK:
        log = _OPEN.get(str(Path(directory).resolve()))
    return None if log is None or log.superseded else log


def day_files(day: str) -> list[str]:
    """Files that may hold records of a UTC day: that day and the next one."""
    start = datetime.strptime(day, "%Y-%m-%d")
    return [start.strftime("%Y%m%d"), (start + timedelta(days=1)).strftime("%Y%m%d")]


def refuse_legacy_state(state_dir: Path, *journal_paths: Path) -> None:
    """Fail closed on Controller state this Manager does not read.

    A pre-production-log journal, Cycle segment or history archive is never
    migrated, rewritten or deleted here: starting beside it would silently
    present an empty production state. The operator reconciles it with the
    Manager that wrote it, then moves it out of the state directory.
    """
    names = set(LEGACY_STATE) | {Path(path).name for path in journal_paths}
    found = sorted(name for name in names if (state_dir / name).exists()
                   or (state_dir / name).is_symlink())
    found += sorted(path.name for path in state_dir.glob(f"*{LEGACY_SUFFIX}*"))
    if found:
        raise ProductionLogError(
            "PRODUCTION_LOG_LEGACY_STATE",
            f"legacy Controller state in {state_dir}: {', '.join(found)}; it is not "
            "migrated - reconcile it with the Manager that wrote it, then move it "
            "out of the state directory")


RUN_JOURNAL_SCHEMA = "plasma.manager.bundle-programming-journal.v1"
BATCH_JOURNAL_SCHEMA = "plasma.manager.programming-batch-journal.v2"


def journal_view(path: Path) -> dict[str, Any]:
    """The durable working set in the shape of the pre-PERF-04-01 journal
    that lived at ``path`` (read-only: deployment preflight, diagnostics).

    ``*batch*`` names give the Batch journal, any other the Run/Start one.
    """
    path = Path(path)
    directory = path.parent / DIRECTORY_NAME
    live = live_log(directory)
    if live is not None:
        state = {kind: live.entities(kind) for kind in ENTITY_KINDS}
    elif (directory / HEAD_NAME).exists():
        state = read_working_set(directory)
    else:
        raise FileNotFoundError(f"no production log at {directory}")
    if "batch" in path.name:
        return {"schema": BATCH_JOURNAL_SCHEMA, "batches": assemble_batches(state)}
    return {"schema": RUN_JOURNAL_SCHEMA, "runs": list(state.get("run", {}).values()),
            "starts": list(state.get("start", {}).values())}
