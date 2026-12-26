"""Test helpers for the unified Controller event log (UEL-01).

The event log is the only Controller persistence. Tests read what it holds
through these helpers and simulate a crash by cutting the log after a chosen
line: every durable state is a prefix of the log (one writer, append only),
so a cut log IS the state a crash at that point leaves.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Mapping

from plasma_manager import production_log as pl
from plasma_manager import programming as pm
from plasma_manager import programming_batch as pb


def log_dir(path: Path) -> Path:
    """The event-log directory for a state directory or a journal path."""
    path = Path(path)
    if path.name == pl.DIRECTORY_NAME:
        return path
    return path / pl.DIRECTORY_NAME if path.is_dir() else path.parent / pl.DIRECTORY_NAME


def log_files(directory: Path) -> list[Path]:
    return [Path(directory) / name for name in pl._log_files(Path(directory))]


def lines(path: Path) -> list[dict[str, Any]]:
    """Every parsed line, oldest first, with its file, offset and length."""
    result = []
    for file in log_files(log_dir(path)):
        for offset, length, record in pl.iter_lines(file):
            result.append({**record, "file": file.name, "offset": offset, "length": length})
    return result


def folded(path: Path) -> dict[str, dict[str, Any]]:
    """Every entity the log ever described, closed ones included."""
    state: dict[str, dict[str, Any]] = {}
    for record in lines(path):
        data = record["data"]
        if data.get("entity") is None:
            continue
        pl.apply(state, {**record, "data": {k: v for k, v in data.items() if k != "close"}})
    return state


def stored_journal(path: Path, *, open_only: bool = False) -> dict[str, Any]:
    """What the log holds, in the Manager's in-memory record shapes:
    ``{"runs", "starts"}`` for the run journal path, ``{"batches"}`` for the
    Batch journal path (a name containing "batch"). Closed entities are
    included unless ``open_only`` (then: what recovery would load)."""
    state = pl.read_open_state(log_dir(path)) if open_only else folded(path)
    if "batch" in Path(path).name:
        units = state.get("unit", {})
        batches = []
        for batch_id, head in state.get("batch", {}).items():
            batch = {k: v for k, v in head.items() if k != "unit_count"}
            batch["units"] = [pb._unit_loaded(units[f"{batch_id}#{index}"])
                              for index in range(int(head["unit_count"]))]
            batches.append(batch)
        return {"batches": batches}
    return {"runs": [_with_receipt(path, run) for run in state.get("run", {}).values()],
            "starts": list(state.get("start", {}).values())}


def _with_receipt(path: Path, run: dict[str, Any]) -> dict[str, Any]:
    """A Run whose logged Receipt is a verdict, with the Receipt and the Job
    the Manager rebuilds from its RUN.EVIDENCE line on load (D5)."""
    receipt = run.get("receipt")
    if not isinstance(receipt, dict) or not receipt.get(pm.FROM_EVIDENCE):
        return run
    ref = run["evidence_ref"]
    evidence = next(item for item in lines(path) if item["file"] == ref["file"]
                    and item["offset"] == ref["offset"])["data"]["evidence"]
    job = run["job"]
    if set(job) == {"job_id", "state"}:
        job = {key: evidence["job"].get(key) for key in pm.JOB_PROGRESS}
    return {**run, "job": job, "receipt": pm._receipt_from_job(receipt, evidence["job"])}


def log_snapshot(root: Path) -> dict[str, bytes]:
    """Every byte the event log under ``root`` holds (read-only checks)."""
    return {path.name: path.read_bytes() for path in log_files(log_dir(root))}


def crash_history(root: Path) -> None:
    """After a test cut the log: a permanent record never holds an event the
    log does not (it is written after the log's fsync)."""
    directory = log_dir(root)
    for path in log_files(directory.with_name(pl.HISTORY_DIRECTORY_NAME)):
        own = directory / path.name
        known = {record["seq"] for _, _, record in pl.iter_lines(own)} if own.exists() else set()
        kept = [line for line in path.read_bytes().splitlines(keepends=True)
                if pl.parse_line(line[:-1])["seq"] in known]
        if kept:
            path.write_bytes(b"".join(kept))
        else:
            path.unlink()


def crash_after(root: Path, predicate: Callable[[Mapping[str, Any]], bool]) -> None:
    """Cut the log right after the LAST line matching ``predicate``; later
    files are removed and HEAD names the file that was cut. That is exactly
    the durable state of a crash at that point."""
    directory = log_dir(root)
    matched = [record for record in lines(directory) if predicate(record)]
    assert matched, "no line matches the crash point"
    last = matched[-1]
    names = [path.name for path in log_files(directory)]
    for name in names[names.index(last["file"]) + 1:]:
        (directory / name).unlink()
    with open(directory / last["file"], "r+b") as stream:
        stream.truncate(last["offset"] + last["length"])
    head = directory / pl.HEAD_NAME
    state = json.loads(head.read_text())
    state["file"] = last["file"]
    head.write_text(json.dumps(state))
    crash_history(directory)


def crash_before(root: Path, predicate: Callable[[Mapping[str, Any]], bool]) -> None:
    """Cut the log right before the FIRST line matching ``predicate``."""
    directory = log_dir(root)
    records = lines(directory)
    index = next(i for i, record in enumerate(records) if predicate(record))
    assert index > 0
    previous = records[index - 1]
    crash_after(root, lambda record: (record["file"], record["offset"])
                == (previous["file"], previous["offset"]))


def event(name: str, **match: Any) -> Callable[[Mapping[str, Any]], bool]:
    """A line predicate: this event name, and data keys equal to ``match``."""
    def test(record: Mapping[str, Any]) -> bool:
        return record["event"] == name and all(
            record["data"].get(key) == value for key, value in match.items())
    return test


def history(path: Path, batch_id: str | None = None) -> list[dict[str, Any]]:
    """History records (Cycle / Production History) the log carries."""
    return [record["data"]["record"] for record in lines(path)
            if isinstance(record["data"].get("record"), dict)
            and (batch_id is None or record["data"]["record"].get("batch_id") == batch_id)]


def store_journal(path: Path, data: Mapping[str, Any]) -> None:
    """Make the durable open set equal ``data`` (the shapes stored_journal
    returns) by appending valid lines - a test stand-in for an external edit
    of what the log holds. A newer writer supersedes the live Manager's."""
    directory = log_dir(path)
    current = pl.read_open_state(directory)
    wanted: dict[str, dict[str, Any]] = {}
    if "batches" in data:
        wanted["batch"], wanted["unit"] = {}, {}
        for batch in data["batches"]:
            units = batch.get("units") or []
            wanted["batch"][batch["batch_id"]] = {
                **{k: v for k, v in batch.items() if k != "units"}, "unit_count": len(units)}
            for index, unit in enumerate(units):
                wanted["unit"][f"{batch['batch_id']}#{index}"] = dict(unit)
    if "runs" in data:
        wanted["run"] = {run["run_id"]: dict(run) for run in data["runs"]}
    if "starts" in data:
        wanted["start"] = {start["start_id"]: dict(start) for start in data["starts"]}
    events = []
    for kind, table in wanted.items():
        have = current.get(kind, {})
        for key in have:
            # A closed Batch takes its units with it (no separate close).
            dropped_with_batch = kind == "unit" and key.split("#")[0] not in wanted["batch"]
            if key not in table and not dropped_with_batch:
                events.append(pl.event("TEST.EDIT", f"close {kind} {key}",
                                       entity=kind, key=key, set={}, close=True))
        for key, value in table.items():
            change = {"new": value} if key not in have else {"set": value}
            events.append(pl.event("TEST.EDIT", f"{kind} {key}", entity=kind, key=key, **change))
    log = pl.ProductionLog(directory)
    try:
        if events:
            log.append(events, barrier=True)
    finally:
        log.close()
