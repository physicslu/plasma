"""The account of the machine against the Manager and against the PPUs."""
from __future__ import annotations

import json
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any

from plasma_cli import api

from .handler import BINS, READY, read_lines
from .rest import BATCHES, ORDERS, Refused

#: Refusals that a correct machine gets: a session or the order ended a moment before.
EXPECTED = {"ACCEPTED", "DUPLICATE", "NOT_KNOWN", "handler_session_not_open", "work_order_ended",
            "work_order_not_found", "work_order_site_mismatch"}
#: Answers to a planned fault, when it is one that must change nothing.
NOTHING = {"NOT_KNOWN", "handler_event_stale", "handler_session_not_open", "work_order_ended", "work_order_not_found"}
ALLOWED = {
    **dict.fromkeys(("message_twice", "message_late", "message_old"), NOTHING | {"DUPLICATE"}),
    **dict.fromkeys(("frame_partial", "frame_length", "line_silent", "connection_fifth"), {None, "closed", "NOT_KNOWN"}),
    "wrong_site": NOTHING | {"work_order_site_mismatch"}, "early_report": {"NOT_KNOWN", "handler_unload_not_permitted"},
    "answer_lost": EXPECTED, "late_copy": EXPECTED | NOTHING, "order_twice": {"ACCEPTED"},
    "order_revision": {"ACCEPTED", "work_order_ended"},
    "credential_wrong": {"HTTP 401", "HTTP 403", "HTTP without an answer"}}
CODES = {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2, "NOT VERIFIED": 3}
NOTE = "Mock PPUs. Not a hardware result."


def _read(call: Any, *words: Any, **more: Any) -> Any:
    """A read of the judge: a lost answer is asked again, a refusal is not."""
    for wait in (1, 2, 4, 8, 0):
        try:
            return call(*words, **more)
        except api.FleetError as exc:
            if not wait or isinstance(exc, api.ManagerRefused):
                raise
            time.sleep(wait)


def cycles(url: str, batch_id: str) -> list[dict[str, Any]]:
    """Every load of a session that got a Job: settled ones from the permanent record,
    and those that ended the session as UNKNOWN from the Batch (they never settle)."""
    found, offset = [], 0
    while True:
        page = _read(api.manager_call, url, "GET", f"{BATCHES}/{batch_id}/cycles?offset={offset}&limit=1000", timeout=30)
        found += [r for r in page["records"] if any(a.get("job_id") for a in r.get("attempts") or ())]
        if page["next_offset"] <= offset or page["next_offset"] >= page["total"]:
            break
        offset = page["next_offset"]
    settled = {r["cycle_id"] for r in found}
    return found + [
        {"ppu_alias": u["ppu_alias"], "site_id": u["site_id"], "cycle_id": u["cycle"]["cycle_id"],
         "outcome": u["outcome"], "attempts": u["attempts"][-1:]}
        for u in _read(api.manager_batch, url, batch_id, timeout=30)["units"]
        if u.get("outcome") == "OUTCOME_UNKNOWN" and u["attempts"] and u["cycle"]["cycle_id"] not in settled]


def ppu_jobs(folder: Path, batches: set[str]) -> Counter:
    """(PPU, Site, Job) that the Mock PPUs say they accepted for these sessions."""
    jobs: Counter = Counter()
    for file in sorted(folder.glob("**/server.log*")):
        with open(file, encoding="utf-8", errors="replace") as lines:
            for line in lines:
                if " job_queued " in line:
                    said = dict(re.findall(r"(\w+)='?([^' ]+)", line))
                    if said.get("execution_owner_id") in batches:
                        jobs[said["ppu_id"], int(said["site_id"]), said["job_id"]] += 1
    return jobs


def witness(logs: Path, out: Path) -> int:
    """What ``ppu_jobs`` needs of the logs, in a new folder, for ``report`` on another host."""
    files, count = sorted(logs.glob("**/server.log*")), 0
    if not files:
        raise Refused(f"{logs}: no log of a Mock PPU")
    out.mkdir(parents=True)
    with open(out / "server.log", "x", encoding="utf-8") as copy:
        for file in files:
            with open(file, encoding="utf-8", errors="replace") as lines:
                for line in lines:
                    if " job_queued " in line:
                        copy.write(line.rstrip("\n") + "\n")
                        count += 1
    return count


def judge(order: dict[str, Any], book: list[dict[str, Any]], record: list[dict[str, Any]],
          jobs: Counter | None, ended: bool) -> tuple[dict[str, bool | None], dict[str, Any]]:
    """The rules K1 to K7 for one order; None: could not be checked."""
    put, out, sockets, legal = {}, {}, {}, True
    for line in book:                                       # in the order in which the machine moved
        ic, key = line["ic"], (line["ppu"], line["site"])
        if line["to"] == "SOCKET":                          # the next new IC, into a free socket
            legal = legal and ic == len(put) + 1 and key not in sockets
            put[ic] = sockets[key] = line
        elif sockets.get(key, {}).get("ic") == ic and line["to"] in BINS:
            out[ic] = line
            del sockets[key]
        else:                                               # this IC is not in this socket
            legal = False
    bins = Counter(line["to"] for line in out.values())
    cycle_of = {ic: line["cycle_id"] for ic, line in put.items()}
    place_of = {line["cycle_id"]: (line["ppu"], line["site"]) for line in put.values()}
    binned = {name: {cycle_of[ic] for ic, line in out.items() if line["to"] == name} for name in bins}
    results = {r["cycle_id"]: r["outcome"] for r in record}
    sent = [(r["ppu_alias"], r["site_id"], a["job_id"]) for r in record for a in r["attempts"] if a.get("job_id")]
    # Of an UNKNOWN the Manager may not know whether the PPU has the Job, or its number.
    unsure = Counter((r["ppu_alias"], r["site_id"]) for r in record
                     if r["outcome"] == "OUTCOME_UNKNOWN" and not r["attempts"][0].get("job_id"))
    open_jobs = {(r["ppu_alias"], r["site_id"], a.get("job_id")) for r in record
                 if r["outcome"] == "OUTCOME_UNKNOWN" for a in r["attempts"]}
    counts, by_hand = order["counts"], binned.get("BY_HAND", set())
    made = {name: {c for c, outcome in results.items() if outcome == name} for name in ("PASS", "FAIL", "OUTCOME_UNKNOWN")}
    rules = {
        "K1 every IC is in one place, every socket has one IC": legal and len(place_of) == len(put),
        "K2 no load has two Jobs": len(results) == len(record) and len(set(sent)) == len(sent)
        and all(len(r["attempts"]) == 1 for r in record)
        and (jobs is None or max(jobs.values(), default=1) == 1),
        "K3 the bins agree with the Manager": all(
            binned.get(name, set()) == made[name] - by_hand if ended
            else binned.get(name, set()) <= made[name] for name in ("PASS", "FAIL"))
        and not (binned.get("NOT_PROCESSED", set()) | binned.get("RETURNED", set())) & set(results),
        "K3 every Job is where the machine put the IC": all(
            place_of.get(r["cycle_id"]) == (r["ppu_alias"], r["site_id"]) for r in record),
        "K3 the PPUs did these Jobs and no other": None if jobs is None else (
            set(sent) - set(jobs) <= open_jobs
            and Counter(job[:2] for job in set(jobs) - set(sent)) <= unsure),
        "K4 not more than the target": counts["pass"] <= order["target_quantity"]
        and (order["state"] != "COMPLETED" or counts["pass"] == order["target_quantity"])
        and (not ended or [counts["pass"], counts["fail"], counts["unknown"]] == [
            len(made[name]) for name in ("PASS", "FAIL", "OUTCOME_UNKNOWN")]),
        "K5 no IC left without permission": all(
            line.get("permitted") and line["cycle_id"] == cycle_of[ic]
            for ic, line in out.items() if line["to"] in ("PASS", "FAIL", "NOT_PROCESSED")),
        "K6 no UNKNOWN in a bin": not made["OUTCOME_UNKNOWN"] & set().union(
            *(binned.get(name, set()) for name in ("PASS", "FAIL", "NOT_PROCESSED", "RETURNED"))),
        "K7 the order ended and no IC is left inside": ended and not sockets and order["state"] == "COMPLETED",
    }
    return rules, {"state": order["state"], "status": order["status"], "target": order["target_quantity"],
                   "counts": counts, "taken": len(put), "bins": dict(bins), "in_sockets": len(sockets),
                   "jobs_at_the_manager": len(sent), "jobs_at_the_ppus": None if jobs is None else sum(jobs.values())}


def manager_log(logs: Path) -> list[tuple[str, dict[str, Any]]]:
    """Each (event, data) of the Manager's log; nothing if a line or a durable group is missing, twice, cut or unreadable."""
    try:
        lines = [line for file in logs.glob("**/production-log/*.log") for line in file.read_text("utf-8").splitlines(True)]
        log = {int(seq): (name, json.loads(data)) for line in lines
               for seq, name, data in re.findall(r"^\S+ (\d+) \S+ \S+ (\S+) [^\t]*\t([^\t]*)\n$", line)}
        whole = len(log) == len(lines) == max(log) - min(log) + 1 and all(
            number in range(group[0], sum(group)) and all(log[n][1].get("group") == group for n in range(group[0], sum(group)))
            for number, (_, data) in log.items() if (group := data.get("group")))
    except (ValueError, LookupError, TypeError, AttributeError):
        return []
    return [log[number] for number in sorted(log)] if whole else []


def first_state(log: list[tuple[str, dict[str, Any]]], order: str) -> dict[str, Any] | None:
    """The order as the first line of the log has it, if that line shows that only older files of the log are
    missing: the Manager opened this file after one that it had proved complete. Else None."""
    name, data = log[0] if log else ("", {})
    before = data.get("previous_complete")
    if name != "LOG.OPEN" or not before or before[0] != data.get("previous_file"):
        return None
    return (data.get("open") or {}).get("work_order", {}).get(order)


def voided(order: str, book: list[dict[str, Any]], record: list[dict[str, Any]], logs: Path
           ) -> tuple[set[tuple[str, int, str]], set[tuple[str, int, str]]]:
    """(PPU, Site, cycle_id) of each load that the whole log of the Manager shows EMPTY until the durable group of
    a session start gave its Site another number, that no RUN.INTENT has, and whose IC only came back.
    Second: the loads for which only the deleted first part of the log can show this. The rest of the log is
    whole, says nothing against it, and has the RUN.INTENT of each Job that began in it. That proves nothing."""
    log = manager_log(logs)
    state = first_state(log, order)
    first = {key: site for key, site in (state or {}).items() if key.startswith("site:")}
    now, given, void, begun, seen = dict(first), {}, set(), set(), set()
    # What the rest of the log itself must show: the loads that were still open where it begins, and all later ones.
    sent = [json.dumps(run) for run in log[0][1]["open"].get("run", {}).values() if run.get("job_submission_count")] if state else []
    here = {site["cycle_id"] for site in first.values() if site["state"] == "EMPTY"
            or site["state"] == "LOADED" and not any(site["cycle_id"] in run for run in sent)}
    named = {site.get(name) for site in first.values() for name in ("cycle_id", "previous")}
    for name, data in log:
        new, group = data.get("new") or {}, data.get("group")
        if name == "SITE.ACCEPTED" and group:
            given[f"site:{new['ppu_alias']}#{new['site_id']}"] = (new["cycle"]["cycle_id"], group)
        elif name == "RUN.INTENT":
            begun.add((data.get("reservation") or {}).get("unit"))      # a Job without an order has none
        elif data.get("key") == order:
            seen.add("end" if data.get("close") else name)
            for key, site in (new or data.get("set") or {}).items():
                if key.startswith("site:"):
                    named |= {site["cycle_id"], site.get("previous")}
                    here |= {site["cycle_id"]} - {now.get(key, {}).get("cycle_id")}
                if key in given and given[key] == (site["cycle_id"], group) and now.get(key, {}).get("state") == "EMPTY":
                    void.add((key, now[key]["cycle_id"]))
                now[key] = site
    silent = {r["cycle_id"] for r in record} - begun
    whole = {"WORK_ORDER.ACCEPTED", "end"} <= seen and not silent
    cut = not whole and state is not None and "end" in seen and not silent & here
    loads = {(b["ppu"], b["site"], b["cycle_id"]) for b in book if b.get("cycle_id") and b["cycle_id"] not in begun
             and [line["to"] for line in book if line["ic"] == b["ic"]] == ["SOCKET", "RETURNED"]}
    shown = {load for load in loads if (f"site:{load[0]}#{load[1]}", load[2]) in void}
    before = {load for load in loads if f"site:{load[0]}#{load[1]}" in first and load[2] not in named}
    return shown if whole else set(), shown | before if cut else set()


def percentiles(values: list[float]) -> dict[str, float] | None:
    values = sorted(values)
    return {f"p{p}": values[min(len(values) - 1, len(values) * p // 100)] for p in (50, 95, 99)} if values else None


def report(folder: Path, ppu_logs: Path | None = None) -> dict[str, Any]:
    """Judge a run, also one that was killed, and write report.json."""
    head = json.loads((folder / "run.json").read_text())
    events, orders, broken, open_ends = read_lines(folder / "events.jsonl"), [], [], []
    void: set[tuple[str, int, str]] = set()
    unproved: set[tuple[str, int, str]] = set()
    answers = Counter(e["answer"] for e in events if e["kind"] == "message")
    ready = {e["cycle_id"]: e["t"] for e in events if (e.get("event"), e.get("answer")) == (READY, "ACCEPTED")}
    sessions = {e["batch"] for e in events if e["kind"] == "session" and e.get("batch")}
    for line in {e["id"]: e for e in events if e["kind"] == "order"}.values():
        number = line["order"]
        order = _read(api.manager_call, head["controller"], "GET", f"{ORDERS}/{line['id']}", timeout=30)["work_order"]
        aliases = [t["ppu_alias"] for t in head["orders"][number]]
        record = [r for batch in _of(events, number, sessions) for r in cycles(head["controller"], batch)]
        jobs = None if ppu_logs is None else ppu_jobs(ppu_logs, _of(events, number, sessions))
        ended = any(e["kind"] == "ended" and e["order"] == number for e in events)
        book = read_lines(folder / f"ics-{number + 1}.jsonl")
        put = {b["cycle_id"]: b["t"] for b in book if b["to"] == "SOCKET"}
        for b in book:      # PLASMA never took this load, and gives its ID to the next IC, whose own message it then took
            if b["t"] < put.get(b.get("cycle_id"), 0) <= ready.get(b["cycle_id"], 0):
                b["cycle_id"] += " given back"
        rules, facts = judge(order, book, record, jobs, ended)
        good = [b["t"] for b in book if b["to"] == "PASS"]
        if good and good[-1] > good[0]:
            facts["good_units_per_hour"] = round((len(good) - 1) / (good[-1] - good[0]) * 3600)
        orders.append({"id": line["id"], "ppus": aliases, **facts, "rules": rules})
        if all(rules.values()):                             # with the logs of the PPUs, and all accounts agree
            for known, more in zip((void, unproved), voided(line["id"], book, record, ppu_logs)):
                known |= more
        broken += [f"{line['id']}: {name}" for name, ok in rules.items() if ok is False and not name.startswith("K7")]
        if rules["K7 the order ended and no IC is left inside"] is False:
            open_ends.append(f"{line['id']}: {order['status']}")
    stale = Counter((e["ppu"], e["site"], e["cycle_id"]) for e in events if e["kind"] == "message"
                    and (e["answer"], e["event"]) == ("handler_event_stale", READY))
    unexpected = Counter(
        e["answer"] for e in events if e["kind"] == "message" and e["answer"] not in EXPECTED
        and not (e["answer"] == "handler_event_stale" and e["event"] == READY
                 and (e["ppu"], e["site"], e["cycle_id"]) in void | unproved))
    open_proofs = [f"K8 handler_event_stale at {ppu} Site {site}, load {cycle} x {n}: only the first part of the log of "
                   "the Manager can show why, and it was deleted" for (ppu, site, cycle), n in stale.items()
                   if (ppu, site, cycle) in unproved - void]
    broken += [f"K8 refusal nobody expects: {answer} x {n}" for answer, n in unexpected.items()]
    faults: dict[str, Any] = {fault["kind"]: Counter() for fault in json.loads(
        (folder / "scenario.json").read_text()).get("faults", ())}
    for e in events:
        if e["kind"] == "fault":
            faults[e["fault"]][e["answer"] or "done"] += 1
            if e["answer"] not in ALLOWED.get(e["fault"], {None}):
                broken.append(f"K8 answer to {e['fault']} at IC {e['ic']}: {e['answer']}")
    absent = [kind for kind, done in faults.items() if not set(done) - {"NOT_KNOWN"}]
    stops = [e for e in events if e["kind"] == "incomplete"]
    broken += [f"K5 {e['why']}" for e in stops if e["rule_broken"]]
    missing = len(head["orders"]) - len(orders)
    verdict = ("FAIL" if broken else "INCOMPLETE" if open_ends or missing or not orders else
               "NOT VERIFIED" if ppu_logs is None or absent or open_proofs else "PASS")
    result = {"verdict": verdict, "note": NOTE, "broken": broken, "not_proved": open_proofs, "not_ended": open_ends,
              "faults": faults, "faults_that_never_came": absent,
              "orders_not_started": missing, "stops": stops, "orders": orders, "answers": dict(answers),
              "message_ms": percentiles([e["ms"] for e in events if e["kind"] == "message"]),
              "sessions": len(sessions),
              "sessions_refused": dict(Counter(e["refused"] for e in events if e.get("refused"))),
              "seconds": round(events[-1]["t"] - events[0]["t"]) if events else 0, "run": head}
    (folder / "report.json").write_text(json.dumps(result, indent=1))
    return result


def _of(events: list[dict[str, Any]], number: int, sessions: set[str]) -> set[str]:
    """The sessions of one order: the orders run one after the other."""
    found, now = set(), None
    for event in events:
        now = event["order"] if event["kind"] == "order" else now
        if event["kind"] == "session" and event.get("batch") in sessions and now == number:
            found.add(event["batch"])
    return found
