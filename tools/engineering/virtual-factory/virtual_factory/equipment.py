"""Where the time of each Site goes, and what went wrong. Everything here is added up
from the journal and the books of a run: nothing is asked, stored or decided. Time
without a line that says what happened is ``not known``, never the activity before it."""
from __future__ import annotations

import base64
import copy
import hashlib
import heapq
import json
from collections import Counter
from contextlib import suppress
from pathlib import Path
from typing import Any, Iterator

from plasma_cli import api

from . import checks
from .handler import LOOK_S

ARM, PLASMA, PERMISSION = "waiting for an arm", "waiting for PLASMA", "waiting for permission"
NO_SESSION, NOT_KNOWN = "no session", "not known"
ACTIVITIES = {"loading": "handling", "unloading": "handling", ARM: "waiting", "waiting to be taken over": "waiting",
              PLASMA: "waiting", PERMISSION: "waiting", "programming": "working",
              NO_SESSION: "stopped", "held": "stopped", NOT_KNOWN: "not known"}     # activity -> its group
ALARMS = 200                            # the last ones; more are only counted
SILENT = int(LOOK_S * 3000)             # ms without a line of the machine: nobody was looking


def activity(state: str | None, is_open: bool, permitted: bool, inside: bool, hand: str) -> str | None:
    """What a Site is doing; None: no order has it."""
    if state is None:
        return None
    if hand in ("load", "unload"):
        return hand + "ing"
    if state == "EMPTY":
        return "waiting to be taken over" if is_open and inside else NO_SESSION
    if state == "UNLOAD" and permitted:                     # the IC is out, PLASMA has to say EMPTY
        return PLASMA
    return {"LOADED": PLASMA, "GRANTED": PLASMA, "RUNNING": "programming", "TERMINAL": PERMISSION,
            "UNLOAD": PERMISSION, "HELD": "held"}.get(state, NOT_KNOWN)


class Equipment:
    """Takes the lines in the order of their time; all times in ms."""

    def __init__(self, targets: list[int]):
        self.targets, self.sites, self.bins = targets, {}, [Counter() for _ in targets]
        self.first = self.last = self.newest = 0            # line of the machine: first, last; of anybody: last
        self.good: list[int] = []                           # when the first and the last good unit came out
        self.answers: Counter = Counter()
        self.inside, self.order, self.needed = set(), 0, False
        self.open: dict[tuple[str, str], tuple[int, int, str]] = {}
        self.alarms, self.alarm_count = [], 0

    def add(self, line: dict[str, Any], order: int = 0) -> None:
        now = self.newest = max(self.newest, round(line["t"] * 1000))
        kind = line.get("kind")
        if kind is None:                                    # a line of the book: an IC was moved
            key = line["ppu"], line["site"]
            (self.inside.add if line["to"] == "SOCKET" else self.inside.discard)(key)
            if line["to"] != "SOCKET":
                self.bins[order][line["to"]] += 1
            if line["to"] == "PASS":
                self.good = [*self.good[:1], now]
            self._need(now)
        elif kind in ("look", "blind", "message"):
            if self.last and now - self.last > SILENT:
                self._lost(self.last)
            since = round(line["since"] * 1000) if kind == "blind" else now
            if kind != "message":
                self._alarm(kind == "blind", "no answer", "", since, 3000, "PLASMA or the adapter does not answer")
            if kind == "look":
                for ppu, number, *shown, starts in line["sites"]:
                    self._site((ppu, number), shown, round(starts * 1000), now)
            elif kind == "blind":
                self._lost(since)
            else:
                self.answers[line["answer"]] += 1
                if line["answer"] not in checks.EXPECTED:
                    self._note("refusal nobody expects", f"{line['ppu']} Site {line['site']}", now, now, line["answer"])
            self.last = now
        elif kind == "start" and self.last and any(site["now"] for site in self.sites.values()):
            self._lost(self.last)
            self._note("simulator did not run", "", self.last, now, "the run was stopped or killed")
        elif kind == "order":
            self.order = line["order"]
            self._need(now)
        elif kind == "incomplete":
            self._lost(self.last)
            self._note("run stopped", "", now, now, line["why"])
        elif kind == "ended":
            for key in self.sites:
                self._set(key, None, now)
        elif kind == "session" and line.get("refused"):
            self._note("session refused", line["ppu"], now, now, line["refused"])

    def _site(self, key: tuple[str, int], shown: list[Any], starts: int, now: int) -> None:
        self.first = self.first or now
        site = self.sites.setdefault(key, {"now": None, "since": now, "arm": 0, "ms": Counter()})
        self._set(key, activity(*shown), now)
        site.update(state=shown[0], seen=now, arm=starts)
        self._alarm(shown[0] == "HELD", "Site held", f"{key[0]} Site {key[1]}", now, 0,
                    "UNKNOWN: a person has to look at the IC and clear the Site")

    def _set(self, key: tuple[str, int], what: str | None, now: int) -> None:
        site = self.sites[key]
        self._spend(site, now)
        site["now"] = what
        self._alarm(self.needed and what == NO_SESSION, NO_SESSION,
                    f"{key[0]} Site {key[1]}", now, 10_000, "the order still needs ICs")

    def _need(self, now: int) -> None:
        """More good units are wanted than the ICs inside could give."""
        held = sum(self.sites.get(key, {}).get("state") == "HELD" for key in self.inside)
        needed = self.bins[self.order]["PASS"] + len(self.inside) - held < self.targets[self.order]
        if needed != self.needed:
            self.needed = needed
            for key, site in self.sites.items():
                self._set(key, site["now"], now)

    def _lost(self, since: int) -> None:
        for key, site in self.sites.items():
            if site["now"]:
                self._set(key, NOT_KNOWN, max(since, site["since"]))

    def _spend(self, site: dict[str, Any], now: int) -> None:
        since = site["since"]
        begins = min(max(site["arm"], since), now) if site["now"] in ("loading", "unloading") else since
        for what, a, b in ((ARM, since, begins), (site["now"], begins, now)):
            if what and b > a:
                site["ms"][what] += b - a
        site["since"] = max(since, now)

    def _alarm(self, on: bool, what: str, where: str, now: int, least: int, why: str) -> None:
        """An alarm begins, goes on or ends; one shorter than ``least`` was none."""
        if on:
            self.open.setdefault((what, where), (now, least, why))
        elif now - (since := self.open.pop((what, where), (now + 1,))[0]) >= least:
            self._note(what, where, since, now, why)

    def _note(self, what: str, where: str, since: int, end: int | None, why: str) -> None:
        self.alarm_count += 1
        self.alarms = [*self.alarms[-ALARMS + 1:], [what, where, since, end, why]]

    def view(self, now: float | None = None) -> dict[str, Any]:
        """The figures until ``now``, or until the last line of a run that does not run."""
        me = copy.deepcopy(self)
        end = max(self.newest, round(now * 1000)) if now else self.newest
        if now is None or end - me.last > SILENT:
            me._lost(me.last)
        for site in me.sites.values():
            me._spend(site, end)
        for (what, where), (since, least, why) in sorted(me.open.items(), key=lambda item: item[1]):
            if end - since >= least:
                me._note(what, where, since, None, why)
        total = sum((site["ms"] for site in me.sites.values()), Counter())
        good, span = sum(count["PASS"] for count in me.bins), me.good[-1] - me.good[0] if me.good else 0
        return {"recorded": bool(me.first), "from": me.first, "to": end, "activities": ACTIVITIES,
                "sites": [{"ppu": key[0], "site": key[1], "activity": site["now"], "state": site["state"],
                           "seen": site["seen"], "ms": dict(site["ms"])} for key, site in sorted(me.sites.items())],
                "ms": dict(total), "alarms": me.alarms, "alarm_count": me.alarm_count,
                "answers": dict(me.answers), "in_sockets": len(me.inside),
                "orders": [{"target": target, "bins": dict(count)} for target, count in zip(me.targets, me.bins)],
                "good_units_per_hour": round((good - 1) / span * 3_600_000) if span else None}


class Run:
    """The folder of a run; each look reads only the lines that are new."""

    def __init__(self, folder: Path):
        orders = json.loads((folder / "scenario.json").read_text())["orders"]
        self.machine, self.lines = Equipment([order["target"] for order in orders]), 0
        self.files = {folder / "events.jsonl": -1, **{folder / f"ics-{n + 1}.jsonl": n for n in range(len(orders))}}
        self.read = dict.fromkeys(self.files, 0)

    def _new(self, path: Path, order: int) -> Iterator[tuple[dict[str, Any], int]]:
        with suppress(FileNotFoundError), open(path, "rb") as file:
            file.seek(self.read[path])
            for line in file:
                if line.endswith(b"\n"):                    # not the half line of a killed or a busy run
                    self.read[path] += len(line)
                    yield json.loads(line), order

    def look(self) -> Equipment:
        for line, order in heapq.merge(*(self._new(*file) for file in self.files.items()), key=lambda new: new[0]["t"]):
            self.machine.add(line, order)
            self.lines += order < 0
        return self.machine


def report(folder: Path, ppu_logs: Path | None = None) -> dict[str, Any]:
    """The judgement of ``checks``, with the equipment view beside it, as JSON and as one HTML file."""
    try:
        result, run = checks.report(folder, ppu_logs), Run(folder)
    except api.FleetError as exc:
        raise api.FleetError(f"{folder} is not judged, use `report` later: {exc}") from exc
    result.update(equipment=run.look().view(), lines=run.lines)
    (folder / "report.json").write_text(json.dumps(result, indent=1))
    (folder / "report.html").write_text(page(result), encoding="utf-8")
    return result


def page(result: dict[str, Any] | None = None) -> str:
    """The page: live without a result, else a report that needs nothing but this file."""
    text = __loader__.get_data(str(Path(__file__).with_name("page.html"))).decode()
    code = text.partition("<script>")[2].partition("</script>")[0]
    data = json.dumps(result).replace("<", "\\u003c")       # no name can end the block it is in
    return text.replace("CODE_HASH", base64.b64encode(hashlib.sha256(code.encode()).digest()).decode()).replace(
        "null</script>", data + "</script>")
