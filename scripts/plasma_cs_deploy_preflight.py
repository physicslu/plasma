#!/usr/bin/env python3
"""Control Station maintenance check, strict log review and fenced v1 archival.

``--maintenance`` is what deploy and restart ask (#1950): is something
programming right now? Everything else is reported and refuses nothing.

The strict review is deliberately conservative: unreadable transaction evidence
or an unobservable PPU blocks. Only the one-time v1 cutover depends on it.
Neither takes a Manager admission lock; a PASS is a snapshot.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import stat
import subprocess
import json
import os
import tempfile
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class Blocked(Exception):
    pass


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def batch_identity(batch: dict) -> dict:
    """Manager's persisted *transaction* identity: Start, Target Set, outcome
    and every Job identity and SAFE_OFF result, without bookkeeping fields."""
    units = batch.get("units")
    if not isinstance(units, list) or not units:
        raise Blocked("Batch: missing or invalid Site units")
    targets = batch.get("targets")
    if targets is None:
        targets = [{"ppu_alias": batch.get("ppu_alias"),
                    "site_ids": [batch.get("site_id")]}]
    if (not isinstance(targets, list) or not targets
            or any(not isinstance(t, dict) for t in targets)):
        raise Blocked("Batch: missing or invalid Target Set")
    projected = []
    for unit in units:
        if not isinstance(unit, dict):
            raise Blocked("Batch: invalid Site unit")
        attempts = unit.get("attempts") or []
        if not isinstance(attempts, list) or any(not isinstance(a, dict) for a in attempts):
            raise Blocked("Batch: invalid Site attempts")
        projected.append({
            "ppu_alias": unit.get("ppu_alias"),
            "site_id": unit.get("site_id"),
            "outcome": unit.get("outcome"),
            "attempts": [{
                key: attempt.get(key) for key in
                ("attempt", "plan_id", "run_id", "job_id",
                 "job_binding_sha256", "outcome", "safe_off")
            } for attempt in attempts],
        })
    return {"start_id": batch.get("start_id"), "targets": targets,
            "outcome": batch.get("outcome"), "units": projected}


def production_log_view(state_dir: Path) -> tuple[dict, dict]:
    """The open Runs, Starts and Batches of the event log (UEL-01), read-only.

    The event log is the only Controller persistence. Legacy journals and
    v1 log files are never read: like the Manager, their presence blocks.
    """
    # The active release venv provides dependencies, not the candidate reader.
    # RAO moved Manager source out of the shared distribution checkout.
    root = Path(__file__).resolve().parents[1] / "controller" / "manager" / "src"
    if not (root / "plasma_manager" / "production_log.py").is_file():
        raise Blocked("candidate Manager production log source missing")
    sys.path.insert(0, str(root))
    from plasma_manager import production_log
    try:
        production_log.refuse_legacy_state(state_dir)
    except production_log.ProductionLogError as exc:
        raise Blocked(f"legacy Controller state requires operator handling ({exc})") from exc
    if not (state_dir / production_log.DIRECTORY_NAME / production_log.HEAD_NAME).exists():
        raise Blocked("production log: missing (no transaction evidence)")
    try:
        state = production_log.read_open_state(state_dir / production_log.DIRECTORY_NAME)
        units = state.get("unit", {})
        batches = [{**{k: v for k, v in head.items() if k != "unit_count"},
                    "units": [units[f"{batch_id}#{index}"]
                              for index in range(int(head["unit_count"]))]}
                   for batch_id, head in state.get("batch", {}).items()]
        # An unknown Batch leaves the open set once every unknown Site is
        # acknowledged. An older Manager did not record that; the log proves it.
        settled = production_log.acknowledged_unknown_batches(
            state_dir / production_log.DIRECTORY_NAME, batches)
        batches = [batch for batch in batches if not any(batch is item for item in settled)]
        # The same for a Start whose Batch a restart closed (#1998).
        starts = list(state.get("start", {}).values())
        ended = production_log.ended_starts(state_dir / production_log.DIRECTORY_NAME, starts)
        starts = [{**start, "outcome": ended[start["start_id"]][0]}
                  if start.get("start_id") in ended else start for start in starts]
        return ({"runs": list(state.get("run", {}).values()), "starts": starts},
                {"batches": batches})
    except Exception as exc:  # noqa: BLE001 - unreadable evidence blocks
        raise Blocked(f"production log: unreadable transaction evidence ({exc})") from exc


def legacy_export_line(record: dict) -> str:
    return json.dumps(record, sort_keys=True) + "\n"


def raw_log_inventory(directory: Path, allowed, *, head_name="HEAD.json") -> dict:
    if not stat.S_ISDIR(directory.lstat().st_mode):
        raise Blocked("log directory is not regular")
    files = {}
    for path in sorted(directory.iterdir()):
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or not allowed(path.name):
            raise Blocked(f"log: unexpected file {path.name}")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        files[path.name] = {"sha256": digest, "bytes": st.st_size}
    if head_name is not None and head_name not in files:
        raise Blocked("log: missing HEAD")
    return files


def legacy_archive_review(state_dir: Path, legacy_log, *, export=None) -> dict:
    """Read only with the previously installed v1 reader, not today's v2 reader.

    The immutable snapshot is a custody receipt, not authorization to move
    state. Recheck it after quiescing the writer before any cutover.
    """
    directory = state_dir / "production-log"
    try:
        if legacy_log.SCHEMA != "plasma.manager.production-log.v1":
            raise Blocked("legacy log reader is not the installed v1 schema")
        if not stat.S_ISDIR(directory.lstat().st_mode):
            raise Blocked("legacy production log directory is not regular")
        legacy_log.refuse_legacy_state(state_dir)
        def inventory():
            return raw_log_inventory(directory, lambda name:
                name in (legacy_log.HEAD_NAME, legacy_log.SETTINGS_NAME, legacy_log.LOCK_NAME)
                or legacy_log.FILE_RE.fullmatch(name), head_name=legacy_log.HEAD_NAME)
        files = inventory()
        head = json.loads((directory / legacy_log.HEAD_NAME).read_text(),
                          object_pairs_hook=unique_object)
        if head.get("schema") != legacy_log.SCHEMA:
            raise Blocked("legacy log: HEAD schema mismatch")
        log_files = sorted((name for name in files if legacy_log.FILE_RE.fullmatch(name)),
                           key=legacy_log.file_order)
        if not log_files:
            raise Blocked("legacy log: no history")
        state = legacy_log.read_working_set(directory)
        view = ({"runs": list(state.get("run", {}).values()),
                 "starts": list(state.get("start", {}).values())},
                {"batches": legacy_log.assemble_batches(state)})
        journal = check_transaction_view(view)
        # Terminal is insufficient if evidence handoff or an unknown outcome
        # remains unresolved. Never archive a live obligation.
        for run in journal["run_records"]:
            receipt = run.get("receipt")
            if (run.get("outcome") == "OUTCOME_UNKNOWN" or
                    (isinstance(receipt, dict) and receipt.get("evidence_ack_pending") is True)):
                raise Blocked("legacy log: unresolved outcome/evidence ACK")
        identities = set()
        history_digest = hashlib.sha256()
        export_digest = hashlib.sha256()
        record_count = 0
        history_count = 0
        for name in log_files:
            path = directory / name
            strict_records = legacy_log.iter_committed(path, strict=True)
            resolved_records = legacy_log._resolving(path)
            for (_, _, raw), (_, _, record) in zip(strict_records, resolved_records, strict=True):
                record_count += 1
                if raw["seq"] != record["seq"]:
                    raise Blocked("legacy log: reader changed record sequence")
                if record.get("kind") not in legacy_log.HISTORY_KINDS:
                    continue
                data = record.get("data")
                ident = data.get("record_id") if isinstance(data, dict) else None
                if (not isinstance(ident, str) or len(ident) != 64
                        or not all(c in "0123456789abcdef" for c in ident)
                        or ident in identities
                        or legacy_log.record_digest({k: v for k, v in data.items()
                                                     if k != "record_id"}) != ident):
                    raise Blocked("legacy log: missing, duplicate or invalid history identity")
                identities.add(ident)
                history_digest.update(bytes.fromhex(ident))
                export_digest.update(legacy_export_line(record).encode("utf-8"))
                history_count += 1
                if export is not None:
                    export(record)
        if inventory() != files:
            raise Blocked("legacy log: changed during custody review")
        return {"schema": legacy_log.SCHEMA, "files": files,
                "committed_records": record_count, "history_records": history_count,
                "history_sha256": history_digest.hexdigest(),
                "history_export_sha256": export_digest.hexdigest(), "journal": journal}
    except Blocked:
        raise
    except Exception as exc:
        raise Blocked(f"legacy log: unreadable custody evidence ({exc})") from exc



def check_transactions(state_dir: Path) -> dict:
    return check_transaction_view(production_log_view(state_dir))


def check_transaction_view(view: tuple[dict, dict]) -> dict:
    seen: dict[str, dict] = {}
    sources = [("production-log", view[1]["batches"])]
    claimed_starts: dict[str, str] = {}
    for name, records in sources:
        local_ids = set()
        for raw in records:
            batch = dict(raw)
            if "units" not in batch:
                raise Blocked(f"{name}: missing Batch units")
            batch_id = batch.get("batch_id")
            if not isinstance(batch_id, str) or not batch_id:
                raise Blocked(f"{name}: invalid batch identity")
            if batch_id in local_ids:
                raise Blocked(f"{name}: duplicate Batch identity")
            local_ids.add(batch_id)
            seen[batch_id] = batch
            start_id = batch.get("start_id")
            if start_id is not None:
                if not isinstance(start_id, str) or not start_id:
                    raise Blocked(f"Batch {batch_id}: invalid Start identity")
                if claimed_starts.setdefault(start_id, batch_id) != batch_id:
                    raise Blocked(f"Start {start_id}: claimed by multiple Batches")
            if (batch.get("outcome") is None
                    or batch.get("outcome") == "OUTCOME_UNKNOWN"
                    or batch.get("execution_status") == "RUNNING"
                    or batch.get("state") == "running"):
                raise Blocked(f"Batch {batch_id}: unresolved/running")
            if batch.get("outcome") not in ("PASS", "FAIL", "PARTIAL", "BLOCKED"):
                raise Blocked(f"Batch {batch_id}: nonterminal or invalid outcome")
            if (batch.get("state") != "finished"
                    or batch.get("execution_status") not in ("COMPLETED", "STOPPED")):
                raise Blocked(f"Batch {batch_id}: nonterminal or invalid execution status")
            units = batch.get("units")
            if not isinstance(units, list) or not units:
                raise Blocked(f"Batch {batch_id}: invalid units")
            for unit in units:
                if not isinstance(unit, dict):
                    raise Blocked(f"Batch {batch_id}: invalid unit")
                if unit.get("outcome") == "PARTIAL":
                    # Manual Repeat: a Site that settled some, not all, of its
                    # Cycles. Terminal only with a consistent Cycle record.
                    cycle = unit.get("cycle")
                    if not (isinstance(cycle, dict) and unit.get("status") == "FINISHED"
                            and all(type(cycle.get(key)) is int
                                    for key in ("planned", "settled", "pass", "fail"))
                            and 0 < cycle["settled"] < cycle["planned"]
                            and cycle["settled"] == cycle["pass"] + cycle["fail"]
                            and cycle.get("state") == "ENDED"):
                        raise Blocked(f"Batch {batch_id}: invalid PARTIAL Site Cycle record")
                elif unit.get("outcome") not in ("PASS", "FAIL", "BLOCKED"):
                    # StopQueuing leaves never-submitted Sites SKIPPED. This
                    # is terminal bookkeeping, not an unknown submitted Job.
                    if not (unit.get("outcome") is None and unit.get("status") == "SKIPPED"
                            and unit.get("attempts") == []
                            and batch.get("execution_status") == "STOPPED"):
                        raise Blocked(f"Batch {batch_id}: unresolved/invalid Site outcome")
                if (not isinstance(unit.get("ppu_alias"), str) or not unit["ppu_alias"]
                        or type(unit.get("site_id")) is not int or unit["site_id"] < 1):
                    raise Blocked(f"Batch {batch_id}: invalid Site identity")
                attempts = unit.get("attempts")
                if not isinstance(attempts, list):
                    raise Blocked(f"Batch {batch_id}: invalid attempts")
                if any(not isinstance(attempt, dict)
                       or attempt.get("outcome") not in ("PASS", "FAIL", "BLOCKED")
                       or attempt.get("state") != "finished"
                       for attempt in attempts):
                    raise Blocked(f"Batch {batch_id}: unresolved/invalid attempt")
            # Validate the declared Target Set even if no duplicate row caused
            # identity comparison. A terminal label cannot mask malformed routing.
            identity = batch_identity(batch)
            declared = []
            for target in identity["targets"]:
                alias, sites = target.get("ppu_alias"), target.get("site_ids")
                if (not isinstance(alias, str) or not alias or not isinstance(sites, list)
                        or not sites or any(type(site) is not int or site < 1 for site in sites)):
                    raise Blocked(f"Batch {batch_id}: invalid Target Set")
                declared.extend((alias, site) for site in sites)
            actual = [(u["ppu_alias"], u["site_id"]) for u in units]
            if (len(set(declared)) != len(declared) or len(set(actual)) != len(actual)
                    or set(declared) != set(actual)):
                raise Blocked(f"Batch {batch_id}: Target Set/Site identity mismatch")
            # The Manager's aggregation rule is a transaction invariant:
            # a claimed PASS cannot hide a FAILED or BLOCKED Site.
            outcomes = [unit["outcome"] for unit in units]
            if "FAIL" in outcomes:
                aggregate = "FAIL"
            elif not any(outcome in ("PASS", "PARTIAL") for outcome in outcomes):
                # A Repeat Site that settled some Cycles executed (PARTIAL).
                aggregate = "BLOCKED"
            elif any(outcome != "PASS" for outcome in outcomes):
                aggregate = "PARTIAL"
            else:
                aggregate = "PASS"
            if batch["outcome"] != aggregate:
                raise Blocked(f"Batch {batch_id}: aggregate/Site outcomes disagree")
    runs = view[0]["runs"]
    # Acknowledgement is explicit on the run; a consumed Start is not itself
    # proof that a Job is still running, so do not invent a deployment blocker.
    run_ids = set()
    plan_ids = set()
    for run in runs:
        ident = run.get("run_id")
        plan = run.get("plan")
        if (not isinstance(ident, str) or not ident or ident in run_ids
                or not isinstance(plan, dict)
                or not isinstance(plan.get("plan_id"), str) or not plan["plan_id"]
                or plan["plan_id"] in plan_ids):
            raise Blocked("Run: invalid/duplicate Run or plan identity")
        run_ids.add(ident)
        plan_ids.add(plan["plan_id"])
        if run.get("outcome") is None or run.get("state") != "finished":
            raise Blocked(f"Run {ident}: outcome not terminal")
        if run.get("outcome") not in ("PASS", "FAIL", "BLOCKED", "OUTCOME_UNKNOWN"):
            raise Blocked(f"Run {ident}: invalid terminal outcome")
        if type(run.get("acknowledged")) is not bool:
            raise Blocked(f"Run {ident}: invalid acknowledgement")
        if run.get("outcome") == "OUTCOME_UNKNOWN" and run.get("acknowledged") is not True:
            raise Blocked(f"Run {ident}: outcome unknown/unacknowledged")
    starts = view[0]["starts"]
    return {"batches": len(seen), "runs": len(runs), "starts": starts, "batch_records": seen,
            "run_records": runs}


def check_start_reconciliation(journal: dict, manager_url: str) -> int:
    """Fail closed if Start admission cannot be accounted for without any writes.

    CONSUMED must identify an existing completed Batch or Run. ISSUED is
    allowed only when Manager's read-only reconciliation proves NOT_ACCEPTED;
    an older never-admitted Start must not block deployments indefinitely.
    """
    starts = journal["starts"]
    batches = journal["batch_records"]
    runs = journal["run_records"]
    known = set()
    for start in starts:
        start_id = start.get("start_id")
        kind = start.get("kind")
        state = start.get("state")
        if (not isinstance(start_id, str) or len(start_id) != 32
                or any(c not in "0123456789abcdef" for c in start_id)
                or start_id in known or kind not in ("run", "batch")
                or state not in ("ISSUED", "CONSUMED", "VOIDED")):
            raise Blocked("Start journal: duplicate/invalid identity or state")
        known.add(start_id)
        matched_batches = [b for b in batches.values() if b.get("start_id") == start_id]
        matched_runs = [r for r in runs if isinstance(r.get("plan"), dict)
                        and r["plan"].get("plan_id") == start_id]
        if len(matched_batches) + len(matched_runs) > 1:
            raise Blocked(f"Start {start_id}: conflicting transaction records")
        settled = state == "CONSUMED" and not matched_batches and not matched_runs
        if settled:
            # UEL-01: a closed Run / Batch leaves the open set; its start
            # keeps the outcome it ended with (START.SETTLED).
            if start.get("outcome") not in ("PASS", "FAIL", "PARTIAL", "BLOCKED",
                                             "OUTCOME_UNKNOWN"):
                raise Blocked(f"Start {start_id}: admitted "
                              f"{'Batch' if kind == 'batch' else 'Run'} record missing")
        elif state == "CONSUMED":
            if kind == "batch":
                ident = start.get("batch_id")
                if (not isinstance(ident, str) or ident not in batches
                        or batches[ident].get("start_id") != start_id
                        or len(matched_batches) != 1 or matched_runs):
                    raise Blocked(f"Start {start_id}: admitted Batch record missing/mismatched")
            else:
                ident = start.get("run_id")
                if (not isinstance(ident, str) or len(matched_runs) != 1
                        or matched_runs[0].get("run_id") != ident or matched_batches):
                    raise Blocked(f"Start {start_id}: admitted Run record missing/mismatched")
        elif state == "VOIDED":
            if matched_batches or matched_runs:
                raise Blocked(f"Start {start_id}: voided Start has admitted transaction")
        else:
            if matched_batches or matched_runs:
                raise Blocked(f"Start {start_id}: issued Start has admitted transaction")
        # The live Manager may have detected an identity mismatch or admitted
        # a transaction since the disk snapshot. Check every Start, including
        # CONSUMED and VOIDED; local terminal rows alone do not prove admission.
        response = http_json(manager_url.rstrip("/") + "/api/programming/starts/" + start_id)
        reconciliation = response.get("reconciliation")
        expected = "TERMINAL_CONFIRMED" if state == "CONSUMED" else "NOT_ACCEPTED"
        if settled and start["outcome"] == "OUTCOME_UNKNOWN":
            expected = "OUTCOME_UNKNOWN"     # closed only once acknowledged
        elif (state == "CONSUMED" and not settled and kind == "run"
                and matched_runs[0]["outcome"] == "OUTCOME_UNKNOWN"):
            expected = "OUTCOME_UNKNOWN"
        if (response.get("ok") is not True or not isinstance(reconciliation, dict)
                or reconciliation.get("start_id") != start_id
                or reconciliation.get("kind") != kind
                or reconciliation.get("read_only") is not True
                or reconciliation.get("state") != expected):
            raise Blocked(f"Start {start_id}: admission not proved inactive")
        if settled:
            if reconciliation.get("outcome") != start["outcome"]:
                raise Blocked(f"Start {start_id}: live transaction mismatch")
        elif state == "CONSUMED":
            record = batches[ident] if kind == "batch" else matched_runs[0]
            live_record = reconciliation.get(kind)
            key = "batch_id" if kind == "batch" else "run_id"
            if (not isinstance(live_record, dict) or live_record.get(key) != ident
                    or reconciliation.get("outcome") != record["outcome"]
                    or live_record.get("outcome") != record["outcome"]):
                raise Blocked(f"Start {start_id}: live transaction mismatch")
            if expected == "OUTCOME_UNKNOWN" and (
                    reconciliation.get("acknowledged") is not True
                    or live_record.get("acknowledged") is not True):
                raise Blocked(f"Start {start_id}: unknown/unacknowledged live Run")
    return len(starts)


def http_json(url: str) -> dict:
    request = Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with urlopen(request, timeout=4) as response:
            if response.status != 200:
                raise Blocked("HTTP endpoint did not return 200")
            payload = json.loads(response.read(1024 * 1024), object_pairs_hook=unique_object)
    except (HTTPError, URLError, OSError, ValueError, UnicodeError) as exc:
        raise Blocked(f"endpoint unavailable or invalid ({type(exc).__name__})") from exc
    if not isinstance(payload, dict):
        raise Blocked("endpoint response is not an object")
    return payload


def check_manager_live(manager_url: str) -> None:
    manager = http_json(manager_url.rstrip("/") + "/api/health/live")
    if manager.get("ok") is not True or manager.get("manager") != "alive":
        raise Blocked("Manager health reported failure")


def check_runtime(manager_url: str, ppu_endpoint: str) -> dict:
    check_manager_live(manager_url)
    check_ppu_idle(ppu_endpoint)
    return {"manager_health": "PASS", "ppu_execution": "IDLE"}


def check_ppu_idle(ppu_endpoint: str) -> None:
    status = http_json(ppu_endpoint.rstrip("/") + "/api/status")
    ppu = status.get("ppu")
    execution = ppu.get("execution") if isinstance(ppu, dict) else None
    if not isinstance(execution, dict):
        raise Blocked("PPU execution status not observable")
    if (execution.get("busy") is not False
            or type(execution.get("active_job_count")) is not int
            or execution["active_job_count"] != 0
            or "owner_kind" not in execution or execution["owner_kind"] is not None
            or "owner_id" not in execution or execution["owner_id"] is not None):
        raise Blocked("PPU has active/unknown execution owner")


def check_config(state_dir: Path, manager_config: Path) -> None:
    if not state_dir.is_dir():
        raise Blocked("Control Station state directory missing")
    # Use the same YAML loader as Manager. The profile invokes this script
    # with the active release venv, which already contains PyYAML. The
    # maintenance check must also run without that venv.
    import yaml
    try:
        config = yaml.safe_load(manager_config.read_text(encoding="utf-8"))
        registry = config["manager"]["registry_state_path"]
        if (not isinstance(registry, str) or not Path(registry).is_absolute()
                or Path(registry).resolve() != (state_dir / "registry.json").resolve()):
            raise ValueError("registry location")
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as exc:
        raise Blocked("Manager config: journal location not proved by registry_state_path") from exc


def check(state_dir: Path, manager_url: str, ppu_endpoint: str, manager_config: Path) -> dict:
    check_config(state_dir, manager_config)
    journal = check_transactions(state_dir)
    checked_starts = check_start_reconciliation(journal, manager_url)
    runtime = check_runtime(manager_url, ppu_endpoint)
    return {"result": "PASS",
            "journal": {"batches": journal["batches"], "runs": journal["runs"],
                        "starts": checked_starts}, **runtime,
            "admission_quiesce": "NOT_IMPLEMENTED",
            "meaning": "read-only snapshot; recheck before activation"}


HELD_RESERVATION = ("ACTIVE", "ACQUIRING", "RELEASING")


def attempts(call, count: int = 3):
    """``call()``, tried again: a log being written, a slow answer."""
    for left in reversed(range(count)):
        try:
            return call()
        except Exception:  # noqa: BLE001 - the last one is the caller's
            if not left:
                raise
            time.sleep(0.5)


def candidate_log_reader():
    """The candidate's log reader alone: the standard library is enough, so a
    damaged release cannot stop the check."""
    path = (Path(__file__).resolve().parents[1]
            / "controller/manager/src/plasma_manager/production_log.py")
    spec = importlib.util.spec_from_file_location("plasma_candidate_production_log", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def running_work(state: dict, manager_url: str, notes: list[str]) -> list[str]:
    """The unfinished work of the log that this Manager process runs. After a
    crash it closes an interrupted Batch only at its first Batch request, so
    the log alone would call that Batch running until somebody opens the UI."""
    work = [f"Run {key}" for key, run in state.get("run", {}).items() if run.get("outcome") is None]
    for key, batch in state.get("batch", {}).items():
        if batch.get("outcome") is not None:
            continue
        try:
            answer = attempts(lambda: http_json(
                f"{manager_url.rstrip('/')}/api/programming/batches/{key}")).get("batch")
            if isinstance(answer, dict) and answer.get("state") == "finished":
                continue
        except Blocked as exc:
            if isinstance(exc.__cause__, HTTPError):
                notes.append(f"the Manager cannot show Batch {key} (HTTP {exc.__cause__.code}); "
                             "only the PPUs were asked")
                continue
        work.append(f"Batch {key}")
    return work


def ppu_work(endpoint: str) -> str | None:
    """What this PPU is doing now, or None. EXPIRED and RECOVERY_REQUIRED only
    stop new Jobs; a Manager restart does not change them."""
    ppu = http_json(endpoint.rstrip("/") + "/api/status").get("ppu")
    execution = ppu.get("execution") if isinstance(ppu, dict) else None
    if not isinstance(execution, dict) or type(execution.get("busy")) is not bool:
        raise Blocked("PPU execution status not observable")
    if execution["busy"] or execution.get("active_job_count"):
        return f"{execution.get('active_job_count')} active Job(s)"
    reservation = ppu.get("resource_reservation")
    held = reservation.get("state") if isinstance(reservation, dict) else None
    return f"Reservation {held}" if held in HELD_RESERVATION else None


def enrolled_endpoints(state_dir: Path, ppu_endpoint: str, notes: list[str]) -> list[str]:
    """Every PPU of the Manager's registry; before its first start, the
    configured one."""
    path = state_dir / "registry.json"
    try:
        if path.exists():
            return sorted({row["endpoint"].rstrip("/")
                           for row in json.loads(path.read_text(encoding="utf-8"))["ppus"]})
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        notes.append(f"PPU registry is unreadable ({type(exc).__name__}); only the configured PPU was asked")
    return [ppu_endpoint.rstrip("/")]


def maintenance_check(state_dir: Path, manager_url: str, ppu_endpoint: str) -> list[str]:
    """Raise ``Blocked`` while something is programming now; return what the
    operator should know. A Manager that does not run sends nothing."""
    notes: list[str] = []
    try:
        attempts(lambda: check_manager_live(manager_url))
        live = True
    except Blocked:
        live = False
        notes.append("the Manager does not run or does not answer; only the PPUs were asked")
    directory = state_dir / "production-log"
    try:
        log = candidate_log_reader()
        if not (directory / log.HEAD_NAME).exists():
            notes.append("there is no production log (normal before the first start)")
        else:
            if live and (work := running_work(attempts(lambda: log.read_open_state(directory)),
                                              manager_url, notes)):
                raise Blocked("the Manager is running " + ", ".join(work[:10]))
            notes += [f"stays open: {item}" for item in attempts(lambda: log.open_items(directory))]
    except Blocked:
        raise
    except Exception as exc:  # noqa: BLE001 - it blocks programming, not maintenance
        notes.append(f"the production log cannot be read ({exc}); it was not changed")
    endpoints = enrolled_endpoints(state_dir, ppu_endpoint, notes)

    def observe(endpoint: str) -> tuple[str | None, str | None]:
        try:
            return ppu_work(endpoint), None
        except Exception as exc:  # noqa: BLE001 - offline is neither busy nor proved safe
            return None, f"PPU {endpoint} gave no usable status ({exc})"

    with ThreadPoolExecutor(max_workers=16) as pool:
        answers = list(pool.map(observe, endpoints))
    busy = [f"PPU {endpoint}: {work}" for endpoint, (work, _) in zip(endpoints, answers) if work]
    if busy:
        raise Blocked("; ".join(busy))
    return notes + [note for _, note in answers if note]


def legacy_transaction_digest(review: dict) -> str:
    """Bind all reconciled Start, Run and Batch facts, not just their counts.

    A clean stop may flush non-transaction notices. Any transaction or
    formal-history change invalidates the earlier live reconciliation.
    """
    journal = review["journal"]
    facts = {
        "starts": sorted(journal["starts"], key=lambda row: row["start_id"]),
        "runs": sorted(journal["run_records"], key=lambda row: row["run_id"]),
        "batches": journal["batch_records"],
        "history_sha256": review["history_sha256"],
        "history_records": review["history_records"],
    }
    return hashlib.sha256(json.dumps(facts, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def legacy_fleet_scope(state_dir: Path, ppu_endpoint: str, *, manager_url=None) -> dict:
    """Use the persisted Manager registry, then directly observe every PPU.

    A single configured seed is not the actual enrolled fleet. Reconcile the
    live registry when the old Manager is still running. No registry writes.
    """
    from plasma_manager.registry import PPURegistryStore

    path = state_dir / "registry.json"
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise Blocked("legacy fleet registry not a regular file")
        before = path.read_bytes()
        json.loads(before, object_pairs_hook=unique_object)
        records = [record.as_dict() for record in PPURegistryStore._load(path)]
        if not records or ppu_endpoint.rstrip("/") not in {r["endpoint"].rstrip("/") for r in records}:
            raise Blocked("configured PPU is not in the persisted fleet")
        if manager_url is not None:
            live = http_json(manager_url.rstrip("/") + "/api/registry")
            if live.get("ok") is not True or live.get("ppus") != records:
                raise Blocked("persisted and live PPU registry differ")
        for record in records:
            check_ppu_idle(record["endpoint"])
        if path.read_bytes() != before:
            raise Blocked("legacy fleet registry changed during observation")
        return {"registry_sha256": hashlib.sha256(before).hexdigest(),
                "observed_ppus": len(records)}
    except Blocked:
        raise
    except Exception as exc:
        raise Blocked(f"legacy fleet scope is unobservable ({exc})") from exc


@contextmanager
def locked_legacy_log(state_dir: Path, legacy_log):
    """Take the existing Linux writer lock; never create or replace its file.

    Owning this lock proves absence of the old writer, not absence of every
    admission producer. The caller must already fence/stop managed services.
    """
    import fcntl

    path = state_dir / "production-log" / legacy_log.LOCK_NAME
    fd = None
    try:
        if not stat.S_ISDIR(path.parent.lstat().st_mode):
            raise Blocked("legacy writer directory not regular")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not os.path.samestat(info, path.lstat())):
            raise Blocked("legacy writer lock identity mismatch")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if fd is not None:
            os.close(fd)
        raise Blocked("legacy writer lock is missing or held") from exc
    except BaseException:
        if fd is not None:
            os.close(fd)
        raise
    try:
        yield
    finally:
        os.close(fd)


def recheck_legacy_stopped(state_dir: Path, legacy_log, ppu_endpoint: str,
                           expected: dict) -> dict:
    """Must be called under the existing writer lock after managed stop.

    Only identical transaction evidence is eligible for subsequent archival.
    Never infer stopped admission from idle PPU snapshots or this read alone.
    """
    review = legacy_archive_review(state_dir, legacy_log)
    scope = legacy_fleet_scope(state_dir, ppu_endpoint)
    if (legacy_transaction_digest(review) != expected.get("transaction_sha256")
            or scope != {key: expected.get(key) for key in scope}):
        raise Blocked("legacy transactions or fleet changed after live reconciliation")
    return {**legacy_custody_report(review), **scope}


def legacy_custody_report(review: dict) -> dict:
    journal = review["journal"]
    return {**{k: v for k, v in review.items() if k != "journal"},
            "transaction_sha256": legacy_transaction_digest(review),
            "journal": {"batches": journal["batches"], "runs": journal["runs"],
                        "starts": len(journal["starts"])}}


def export_legacy_history(state_dir: Path, legacy_log, destination: Path) -> dict:
    """Publish an export only when every original record has validated.
    Existing destination bytes and original archive are never overwritten.
    """
    if destination.resolve().is_relative_to(state_dir.resolve()):
        raise Blocked("legacy export must be outside the original state")
    if not destination.parent.is_dir():
        raise Blocked("legacy export parent missing")
    fd, name = tempfile.mkstemp(prefix=".history-export-", dir=destination.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            result = legacy_archive_review(
                state_dir, legacy_log, export=lambda row: stream.write(legacy_export_line(row)))
            stream.flush()
            os.fsync(stream.fileno())
        # Atomic create, not replace: an existing export is never clobbered.
        os.link(name, destination)
        fsync_directory(destination.parent)
        return legacy_custody_report(result)
    except OSError as exc:
        raise Blocked(f"legacy export could not be created ({exc})") from exc
    finally:
        Path(name).unlink(missing_ok=True)



def verify_legacy_archive(state_dir: Path, legacy_log, exported: Path,
                          expected: dict) -> dict:
    """Reopen the raw archive with the pinned old reader and verify the exact
    resolved history export. The export is a derived query/download, not an
    independent transaction authority. No repair, write, or fallback.
    """
    result = legacy_custody_report(legacy_archive_review(state_dir, legacy_log))
    if any(expected.get(key) != value for key, value in result.items()):
        raise Blocked("archived legacy production-log custody mismatch")
    try:
        if not stat.S_ISREG(exported.lstat().st_mode):
            raise Blocked("legacy history export is not a regular file")
        with exported.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != result["history_export_sha256"]:
            raise Blocked("legacy history export digest mismatch")
    except OSError as exc:
        raise Blocked("legacy history export is unavailable") from exc
    return result


def fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def create_custody_json(path: Path, value: dict) -> None:
    """Durable exclusive publication; never overwrite recovery evidence."""
    fd, name = tempfile.mkstemp(prefix=".custody-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(name, path)
        fsync_directory(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def read_custody_json(path: Path) -> dict:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise Blocked(f"custody file is not regular: {path.name}")
    result = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    if not isinstance(result, dict):
        raise Blocked(f"invalid custody file: {path.name}")
    return result


def cutover_binding(state_dir: Path, intent: Path, old_sha: str, new_sha: str,
                    ppu_endpoint: str, manager_url: str) -> dict:
    if (state_dir.is_symlink() or not state_dir.is_dir()
            or intent.parent.is_symlink() or not intent.parent.is_dir()
            or intent != state_dir.with_name(state_dir.name + ".production-log-v1") / "pending.json"
            or any(len(sha) != 40 or any(c not in "0123456789abcdef" for c in sha)
                   for sha in (old_sha, new_sha)) or old_sha == new_sha):
        raise Blocked("invalid legacy cutover binding")
    return {"state_dir": str(state_dir.resolve()), "old_sha": old_sha,
            "new_sha": new_sha, "ppu_endpoint": ppu_endpoint, "manager_url": manager_url}


def read_bound_intent(intent: Path, binding: dict) -> dict:
    saved = read_custody_json(intent)
    if saved.get("binding") != binding or not isinstance(saved.get("live"), dict):
        raise Blocked("legacy cutover intent does not match release/state binding")
    return saved["live"]


def verify_managed_fence(manager_unit: Path, intent: Path, expected_exec: str | None = None) -> None:
    """Native systemd evidence, not a Manager IDLE/HTTP snapshot."""
    dropin = manager_unit.with_name(manager_unit.name + ".d") / "90-production-log-cutover.conf"
    expected = "[Unit]\nConditionPathExists=!" + str(intent) + "\n"
    if (dropin.parent.is_symlink() or dropin.is_symlink() or dropin.read_text() != expected
            or intent.is_symlink() or not intent.is_file()):
        raise Blocked("legacy startup fence missing or changed")
    def properties(name):
        result = subprocess.run(["systemctl", "--user", "show", name, "--property=ActiveState",
                                 "--property=MainPID", "--property=FragmentPath",
                                 "--property=DropInPaths", "--property=KillMode", "--property=ExecStart"],
                                capture_output=True, text=True, check=True)
        return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    manager = properties(manager_unit.name)
    console = properties("plasma-control-station.service")
    if (manager.get("FragmentPath") != str(manager_unit)
            or manager.get("DropInPaths", "").split() != [str(dropin)]
            or console.get("FragmentPath") != str(manager_unit.with_name("plasma-control-station.service"))
            or any(row.get("KillMode") != "control-group" for row in (manager, console))
            or any(row.get("ActiveState") != "inactive" or row.get("MainPID") != "0"
                   for row in (manager, console))):
        raise Blocked("owned Manager/Console are not stopped behind the startup fence")
    if expected_exec is not None and f"argv[]={expected_exec} ;" not in manager.get("ExecStart", ""):
        raise Blocked("loaded Manager command does not bind the exact new release/config")


def verify_v2_seed(directory: Path, receipt: Path, binding: dict) -> dict:
    sealed = read_custody_json(receipt)
    if (sealed.get("binding") != binding or not isinstance(sealed.get("files"), dict)
            or raw_log_inventory(directory, lambda name: name in sealed["files"]) != sealed["files"]):
        raise Blocked("initial v2 log differs from its exact startup receipt")
    return sealed


def initialize_fenced_v2(state_dir: Path, target_log, intent: Path, binding: dict,
                         manager_unit: Path, expected_exec: str) -> dict:
    """Create a durable empty initial epoch using the actual target writer.

    Stage outside the active path, seal bytes, then atomically move them into
    place before allowing the first Manager start. A missing HEAD after
    activation is therefore never interpreted as a previously empty log.
    """
    verify_managed_fence(manager_unit, intent, expected_exec)
    read_bound_intent(intent, binding)
    archive = intent.parent
    if (target_log.SCHEMA != "plasma.manager.event-log.v2"
            or read_custody_json(archive / "custody.json").get("binding") != binding
            or not (archive / "production-log").is_dir()):
        raise Blocked("v2 startup requires the sealed v1 archive and exact target")
    active = state_dir / "production-log"
    stage = archive / ".v2-initial"
    receipt = archive / "v2-initial.json"
    if receipt.exists() or receipt.is_symlink():
        if active.exists() or active.is_symlink():
            if stage.exists() or stage.is_symlink():
                raise Blocked("both staged and active v2 startup logs exist")
            return verify_v2_seed(active, receipt, binding)
        verify_v2_seed(stage, receipt, binding)
    else:
        if active.exists() or active.is_symlink():
            raise Blocked("active v2 log has no startup custody receipt")
        permitted = lambda name: (name in (target_log.HEAD_NAME, target_log.SETTINGS_NAME,
                                            target_log.LOCK_NAME) or target_log.FILE_RE.fullmatch(name))
        if stage.exists() or stage.is_symlink():
            # Interrupted initialization of the isolated staging directory.
            for name in raw_log_inventory(stage, permitted, head_name=None):
                if target_log.FILE_RE.fullmatch(name):
                    records, tail = target_log._read_recovery(stage / name)
                    if tail or any(record["event"] != "LOG.OPEN" or record["data"].get("open")
                                   for record in records):
                        raise Blocked("staged v2 initialization is not an empty epoch")
        try:
            log = target_log.ProductionLog(stage)
            log.close()
            if target_log.read_open_state(stage):
                raise Blocked("initial v2 log unexpectedly has open transactions")
        except target_log.ProductionLogError as exc:
            raise Blocked(f"initial v2 log refused ({exc})") from exc
        create_custody_json(receipt, {"binding": binding,
                                      "files": raw_log_inventory(stage, permitted)})
    verify_managed_fence(manager_unit, intent, expected_exec)
    os.rename(stage, active)
    fsync_directory(state_dir)
    fsync_directory(archive)
    return verify_v2_seed(active, receipt, binding)


def seal_stopped_legacy(state_dir: Path, legacy_log, intent: Path, binding: dict,
                        manager_unit: Path) -> dict:
    """One-time atomic relocation, resumable before/after rename.

    The durable pending intent fences the existing service until the deploy
    coordinator has installed and durably bound the new release. Never move
    an active/unknown state and never restore v1 over a possible v2 writer.
    """
    verify_managed_fence(manager_unit, intent)
    expected = read_bound_intent(intent, binding)
    archive = intent.parent
    original = state_dir / "production-log"
    archived = archive / "production-log"
    exported = archive / "history.jsonl"
    receipt = archive / "custody.json"
    if archived.exists() or archived.is_symlink():
        if original.exists() or original.is_symlink():
            seed = archive / "v2-initial.json"
            if not seed.is_file() or seed.is_symlink():
                raise Blocked("both active and archived log exist; no v2 startup receipt")
            verify_v2_seed(original, seed, binding)
        record = read_custody_json(receipt)
        if record.get("binding") != binding:
            raise Blocked("legacy custody release binding mismatch")
        scope = legacy_fleet_scope(state_dir, binding["ppu_endpoint"])
        if (scope != {key: expected.get(key) for key in scope}
                or record["custody"]["transaction_sha256"] != expected["transaction_sha256"]):
            raise Blocked("legacy recovery scope or transaction evidence changed")
        result = verify_legacy_archive(archive, legacy_log, exported, record["custody"])
        fsync_directory(state_dir)
        fsync_directory(archive)
        return result
    with locked_legacy_log(state_dir, legacy_log):
        stopped = recheck_legacy_stopped(state_dir, legacy_log, binding["ppu_endpoint"], expected)
        # Export may already exist if killed before receipt publication; verify
        # exact bytes and inventory rather than replacing it on recovery.
        if not exported.exists() and not exported.is_symlink():
            export_legacy_history(state_dir, legacy_log, exported)
        verify_legacy_archive(state_dir, legacy_log, exported, stopped)
        record = {"binding": binding, "custody": stopped}
        if receipt.exists() or receipt.is_symlink():
            if read_custody_json(receipt) != record:
                raise Blocked("existing legacy custody receipt differs")
        else:
            create_custody_json(receipt, record)
        verify_managed_fence(manager_unit, intent)
        # Same-filesystem rename only. No copy fallback or deletion.
        fsync_directory(original)
        os.rename(original, archived)
        fsync_directory(state_dir)
        fsync_directory(archive)
        return verify_legacy_archive(archive, legacy_log, exported, stopped)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--manager-url")
    parser.add_argument("--ppu-endpoint")
    parser.add_argument("--manager-config", type=Path)
    legacy = parser.add_mutually_exclusive_group()
    legacy.add_argument("--maintenance", action="store_true",
                        help="refuse only while something is programming now; report the rest")
    legacy.add_argument("--legacy-review", action="store_true",
                        help="read-only custody review using the installed v1 release interpreter (-I -B)")
    legacy.add_argument("--legacy-preflight", action="store_true",
                        help="read-only v1 custody plus existing live reconciliation")
    legacy.add_argument("--legacy-export", type=Path,
                        help="write a new lossless v1 history export outside the original state")
    legacy.add_argument("--legacy-seal", action="store_true",
                        help=argparse.SUPPRESS)
    legacy.add_argument("--legacy-v2-seed", action="store_true", help=argparse.SUPPRESS)
    legacy.add_argument("--legacy-intent-check", action="store_true",
                        help=argparse.SUPPRESS)
    parser.add_argument("--cutover-intent", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--prior-sha", help=argparse.SUPPRESS)
    parser.add_argument("--target-sha", help=argparse.SUPPRESS)
    parser.add_argument("--manager-unit", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--current-link", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.maintenance:
        if not all((args.manager_url, args.ppu_endpoint)):
            parser.error("--maintenance requires --manager-url and --ppu-endpoint")
        try:
            notes = maintenance_check(args.state_dir, args.manager_url, args.ppu_endpoint)
        except Blocked as exc:
            print(f"BLOCKED: programming now: {exc}")
            return 2
        print("\n".join([*(f"NOTE: {note}" for note in notes), "PASS: nothing is programming now"]))
        return 0
    try:
        if (args.legacy_review or args.legacy_preflight or args.legacy_export is not None
                or args.legacy_seal or args.legacy_intent_check or args.legacy_v2_seed):
            # Only the installed prior release provides this reader. Do not
            # prepend the candidate source path or fall back to v2.
            from plasma_manager import production_log as legacy_log
            if args.legacy_seal or args.legacy_intent_check or args.legacy_v2_seed:
                if not all((args.cutover_intent, args.prior_sha, args.target_sha,
                            args.ppu_endpoint, args.manager_url)):
                    parser.error("legacy cutover requires exact intent and release binding")
                binding = cutover_binding(args.state_dir, args.cutover_intent, args.prior_sha,
                                          args.target_sha, args.ppu_endpoint, args.manager_url)
                if args.legacy_intent_check:
                    read_bound_intent(args.cutover_intent, binding)
                    result = {"result": "PASS", "binding": binding}
                else:
                    if args.manager_unit is None:
                        parser.error("legacy seal requires managed service binding")
                    if args.legacy_v2_seed:
                        if not all((args.current_link, args.manager_config)):
                            parser.error("v2 startup requires the loaded target command binding")
                        command = f"{args.current_link}/venv/bin/python -I -m plasma_manager.asgi --config {args.manager_config}"
                        result = initialize_fenced_v2(args.state_dir, legacy_log, args.cutover_intent,
                                                      binding, args.manager_unit, command)
                    else:
                        result = seal_stopped_legacy(args.state_dir, legacy_log, args.cutover_intent,
                                                     binding, args.manager_unit)
            elif args.legacy_export is not None:
                result = export_legacy_history(args.state_dir, legacy_log, args.legacy_export)
            else:
                review = legacy_archive_review(args.state_dir, legacy_log)
                result = legacy_custody_report(review)
                if args.legacy_preflight:
                    if not all((args.manager_url, args.ppu_endpoint, args.manager_config)):
                        parser.error("legacy preflight requires all Manager/PPU arguments")
                    check_config(args.state_dir, args.manager_config)
                    check_start_reconciliation(review["journal"], args.manager_url)
                    check_manager_live(args.manager_url)
                    result.update(legacy_fleet_scope(args.state_dir, args.ppu_endpoint,
                                                     manager_url=args.manager_url))
                    result.update(manager_health="PASS", ppu_execution="IDLE",
                                  admission_quiesce="NOT_IMPLEMENTED")
                    if args.cutover_intent is not None:
                        if not all((args.prior_sha, args.target_sha)):
                            parser.error("legacy cutover intent requires exact release SHAs")
                        binding = cutover_binding(args.state_dir, args.cutover_intent, args.prior_sha,
                                                  args.target_sha, args.ppu_endpoint, args.manager_url)
                        if args.cutover_intent.exists() or args.cutover_intent.is_symlink():
                            saved = read_bound_intent(args.cutover_intent, binding)
                            if any(saved.get(key) != result[key] for key in
                                   ("transaction_sha256", "registry_sha256", "observed_ppus")):
                                raise Blocked("legacy live transactions or Fleet changed since pending cutover")
                        else:
                            create_custody_json(args.cutover_intent, {"binding": binding, "live": result})
            print(json.dumps(result, sort_keys=True))
            return 0
        if not all((args.manager_url, args.ppu_endpoint, args.manager_config)):
            parser.error("normal preflight requires all Manager/PPU arguments")
        print(json.dumps(check(args.state_dir, args.manager_url, args.ppu_endpoint, args.manager_config),
                         sort_keys=True))
        return 0
    except (Blocked, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(json.dumps({"result": "BLOCKED", "reason": str(exc)},
                         sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
