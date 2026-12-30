"""The loading machine: one behaviour, whatever carries its messages.

A transport has ``read() -> {(ppu, site): Site} | None`` (None: nothing is known
now) and ``send(event, key, site) -> str`` (ACCEPTED, DUPLICATE, NOT_KNOWN or the
code of a refusal), and ``close()``. The Sites of an order that has ended are not in
the answer.
"""
from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, NamedTuple

READY, UNLOADED = "PresentationReady", "UnloadAcknowledged"
LOOK_S = 5.0                            # the journal shows at least this often that the machine still looks
BINS = ("PASS", "FAIL", "NOT_PROCESSED", "RETURNED", "BY_HAND")
Key = tuple[str, int]


class Site(NamedTuple):
    state: str
    open: bool              # a session takes ICs here
    permitted: bool         # the only permission to open the clamp
    result: str | None
    cycle_id: str
    load_seq: int


class RuleBroken(RuntimeError):
    """PLASMA permitted something that this machine must not do."""


class Journal:
    """Lines of JSON that survive a killed process; a half last line is dropped."""

    def __init__(self, path: Path):
        self.path, self.lines = path, read_lines(path)
        if path.exists():
            os.truncate(path, path.read_bytes().rfind(b"\n") + 1)
        self._file = open(path, "a", encoding="utf-8", buffering=1)

    def write(self, **line: Any) -> dict[str, Any]:
        line = {"t": round(time.time(), 3), **line}
        self._file.write(json.dumps(line) + "\n")
        return line

    def close(self) -> None:
        self._file.close()


def read_lines(path: Path) -> list[dict[str, Any]]:
    raw = path.read_bytes().split(b"\n")[:-1] if path.exists() else []
    return [json.loads(line) for line in raw]


class Handler:
    """Moves ICs. ``book`` has one line for each movement, written before the
    message that reports it: the machine's own account, never PLASMA's."""

    def __init__(self, transport: Any, book: Journal, events: Journal, *, arms: int = 0,
                 settle_s: float = 5.0, seconds: Callable[[int, str], float] = lambda ic, movement: 0.0,
                 clock: Callable[[], float] = time.monotonic):
        self.transport, self.book, self.events = transport, book, events
        self.settle_s, self.seconds, self.clock = settle_s, seconds, clock
        self.arms = [0.0] * arms                            # when each arm is free again
        self.sockets: dict[Key, dict[str, Any]] = {}
        self.taken = self.moves = 0
        self._due: dict[Key, tuple[tuple[str, str], float, float]] = {}
        self._shown: dict[Key, tuple] = {}                  # what the journal says about each Site
        self._looked = self._noted = 0.0                    # last answer, last line
        self._pool = ThreadPoolExecutor(16)
        for line in book.lines:
            self._apply(line)

    def _apply(self, line: dict[str, Any]) -> None:
        key = (line["ppu"], line["site"])
        self.moves += 1
        if line["to"] == "SOCKET":
            self.taken, self.sockets[key] = max(self.taken, line["ic"]), line
        else:
            del self.sockets[key]

    def _move(self, key: Key, ic: int, to: str, site: Site | None) -> None:
        self._apply(self.book.write(ic=ic, ppu=key[0], site=key[1], to=to, **({} if site is None else {
            "cycle_id": site.cycle_id, "permitted": site.permitted})))

    def _next(self, key: Key, site: Site) -> tuple[str, float]:
        """What the machine wants to do at this Site, and how long its hand needs."""
        ic = self.sockets.get(key)
        if site.state == "EMPTY":
            if ic is None:
                return ("load", self.seconds(self.taken + 1, "load_s")) if site.open else ("", 0)
            # It was put in, and PLASMA does not have it: tell it, or take the IC out.
            return ("tell", 0) if site.open else ("return", self.settle_s)
        if site.state == "UNLOAD" and site.permitted:
            return "unload", self.seconds(ic["ic"], "unload_s") if ic else 0
        return "", 0

    def step(self) -> bool:
        """One look at all Sites and what follows from it; False: nothing was known."""
        picture = self.transport.read()
        if picture is None:
            self._due.clear()                               # never move from an old picture
            self._show(None, 0.0)
            return False
        now, messages = self.clock(), []
        for key, ic in list(self.sockets.items()):
            if key not in picture:                          # the order ended without this IC
                self._move(key, ic["ic"], "RETURNED", None)
            elif picture[key].state == "EMPTY" and picture[key].cycle_id != ic["cycle_id"]:
                # A new session voided a load PLASMA never took; else a person emptied and cleared the Site.
                self._move(key, ic["ic"], "RETURNED" if self._shown.get(key, ("",))[0] == "EMPTY" else "BY_HAND", None)
        for key, site in picture.items():
            action, hand_s = self._next(key, site)
            if not action:
                self._due.pop(key, None)
                continue
            wanted, start, end = self._due.get(key, (None, 0.0, 0.0))
            if wanted != (action, site.cycle_id):
                start = now
                if self.arms and action in ("load", "unload") and hand_s:
                    arm = self.arms.index(min(self.arms))
                    start = max(now, self.arms[arm])
                    self.arms[arm] = start + hand_s
                end = start + hand_s
                self._due[key] = (action, site.cycle_id), start, end
            if now < end:
                continue
            del self._due[key]
            ic = self.sockets.get(key)
            if action == "return":
                self._move(key, ic["ic"], "RETURNED", site)
                continue
            if action == "load":
                self._move(key, self.taken + 1, "SOCKET", site)
            elif action == "unload" and ic:
                if ic["cycle_id"] != site.cycle_id or site.result not in ("PASS", "FAIL", "NOT_PROCESSED"):
                    raise RuleBroken(f"{key}: UNLOAD of {site} with IC {ic} in the socket")
                self._move(key, ic["ic"], site.result, site)
            messages.append((UNLOADED if action == "unload" else READY, key, site))
        self._show(picture, now)
        list(self._pool.map(self._send, messages))
        return True

    def _show(self, picture: dict[Key, Site] | None, now: float) -> None:
        """For the equipment view: what changed since the last look. It decides nothing."""
        wall, before = time.time(), self._shown
        due = wall - self._noted >= LOOK_S
        self._shown = {} if picture is None else dict.fromkeys(before, (None, False, False, False, "", 0.0))
        for key, site in (picture or {}).items():
            (action, _), start, _ = self._due.get(key, (("", ""), 0.0, 0.0))
            self._shown[key] = site.state, site.open, site.permitted, key in self.sockets, action, start
        new = [[*key, *shown[:5], round(wall + shown[5] - now, 3) if shown[4] else 0]
               for key, shown in self._shown.items() if before.get(key) != shown]
        if picture is not None:
            self._looked = round(wall, 3)
        if new or due or (picture is None and before):
            self._noted = wall
            self.events.write(**({"kind": "look", "sites": new} if picture is not None else
                                 {"kind": "blind", "since": self._looked or round(wall, 3)}))

    def _send(self, message: tuple[str, Key, Site]) -> str:
        event, key, site = message
        started = time.perf_counter()
        answer = self.transport.send(event, key, site)
        self.events.write(kind="message", event=event, ppu=key[0], site=key[1], cycle_id=site.cycle_id,
                          answer=answer, ms=round((time.perf_counter() - started) * 1000, 1))
        return answer
