"""Planned faults: the same machine and the same MES, which do one thing wrong at planned ICs.
The seed says which. Each fault that was done is a line of the journal, with PLASMA's answer."""
from __future__ import annotations

import random
import struct
import time
from collections.abc import Callable
from contextlib import ExitStack
from typing import Any
from urllib.request import Request

from plasma_cli import api

from . import rest, scenario
from .handler import READY, UNLOADED, Handler, Journal, Key, Site

#: What goes over the wire instead of a request: half of a write, a wrong length, half of a header.
FRAMES = {"frame_partial": struct.pack(">HHHBBHHB", 7, 0, 247, 0xFF, 16, 2000, 120, 240) + bytes(100),
          "frame_length": struct.pack(">HHHB", 7, 0, 512, 0xFF) + bytes(12), "line_silent": bytes(3)}


class FaultyHandler(Handler):
    def __init__(self, transport: Any, book: Journal, events: Journal, plan: dict[str, Any], number: int,
                 mes: rest.Mes, **setting: Any):
        self.plan, self.number, self.mes, self.setting = plan, number, mes, setting
        before = [e for e in events.lines if e["kind"] == "fault" and e["order"] == number]
        self.done = {(e["n"], e["ic"]) for e in before}     # also by a run that was killed
        more = sum((e["fault"], e["answer"]) == ("order_revision", "ACCEPTED") for e in before)
        mes.order.update(revision=mes.order["revision"] + more, max_makeup=mes.order["max_makeup"] + more)
        self.ic_of, self.last = {}, {}                      # load -> IC; Site -> its last message
        self.late, self.copies = [], {}                     # messages that come again later
        self.stand, self.gone, self.seen, self.forget = 0.0, 0.0, 0, False
        super().__init__(transport, book, events, **setting)

    def _take(self, kind: str, ic: int, event: str | None = None) -> tuple[int, int, dict[str, Any]] | None:
        """The planned fault of this kind for this IC, once; of a message fault for one of its two messages."""
        for n, fault in enumerate(self.plan["faults"]):
            if fault["kind"] == kind and scenario.has_fault(self.plan, self.number, n, ic) and (
                    n, ic) not in self.done and event in (None, random.Random(
                    f"{self.plan['seed']}/{self.number}/{n}/{ic}").choice((READY, UNLOADED))):
                self.done.add((n, ic))
                return n, ic, fault
        return None

    def _note(self, taken: tuple[int, int, dict[str, Any]], answer: str | None) -> None:
        n, ic, fault = taken
        self.events.write(kind="fault", fault=fault["kind"], n=n, order=self.number, ic=ic, answer=answer)

    def _do(self, kind: str, ic: int, event: str | None = None,
            what: Callable[[dict[str, Any]], str | None] = lambda fault: None) -> dict[str, Any] | None:
        if taken := self._take(kind, ic, event):
            self._note(taken, what(taken[2]))
        return taken and taken[2]

    def _apply(self, line: dict[str, Any]) -> None:
        super()._apply(line)
        if line["to"] == "SOCKET":
            self.ic_of[line["cycle_id"]] = line["ic"]

    def step(self) -> bool:
        if self.forget:                                     # all but the book is gone
            self.forget = False
            for line in getattr(self.transport, "lines", ()):
                line.close()
            super().__init__(self.transport, Journal(self.book.path), self.events, **self.setting)
        if self.clock() < self.stand:                       # it looks, but nothing moves and nothing is told
            self._show(self.transport.read(), self.clock())
            return True
        known, now = super().step(), self.clock()
        for one in [one for one in self.late if one[0] <= now]:
            self.late.remove(one)
            self._note(one[1], self.transport.send(*one[2]))
        return known

    def _next(self, key: Key, site: Site) -> tuple[str, float]:
        inside = self.sockets.get(key)
        if key in self.copies and site.state == "EMPTY":    # refused: out with it; its message comes again later
            if inside:
                return "return", 0
            if site.open:
                taken, message = self.copies.pop(key)
                self._note(taken, self.transport.send(*message))
                return "", 0
        elif not inside and site.state == "EMPTY" and not site.open and (
                taken := self._take("late_copy", self.taken + 1)):
            self.copies[key] = taken, (READY, key, site)
            return "load", 0
        action, hand_s = super()._next(key, site)
        for kind in ("slow_hand", "ic_stays"):
            if action == "unload" and inside and (fault := self._do(kind, inside["ic"])):
                hand_s += fault["seconds"]
        return action, hand_s

    def _send(self, message: tuple[str, Key, Site]) -> str:
        event, key, site = message
        ic, send = self.ic_of.get(site.cycle_id, 0), self.transport.send       # no fault is planned for IC 0
        if key in self.last and (self.last[key][0], self.last[key][2].cycle_id) != (event, site.cycle_id):
            self._do("message_old", ic, event, lambda _: send(*self.last[key]))
        self._do("wrong_site", ic, event, lambda _: send(event, (key[0], key[1] % 8 + 1), site))
        for kind in (*FRAMES, "connection_fifth", "connection_cut"):
            self._do(kind, ic, event, lambda fault: self._wire(fault, key[0]))
        self.last[key] = message
        if self._do("request_lost", ic, event) or self._do("answer_lost", ic, event, lambda _: send(*message)):
            self.events.write(kind="message", event=event, ppu=key[0], site=key[1], cycle_id=site.cycle_id,
                              answer="NOT_KNOWN", ms=0)
            return "NOT_KNOWN"
        answer = super()._send(message)
        if answer not in ("ACCEPTED", "DUPLICATE"):
            return answer
        for kind in ("message_twice", "message_late"):      # twice: after this look, without a wait
            if taken := self._take(kind, ic, event):
                self.late.append((self.clock() + taken[2].get("seconds", 0), taken, message))
        # Too early only while this load is sure to get a Job; else PLASMA may permit it at once.
        if event == READY and self.mes.view.get("missing", 0) - self.mes.view.get("running", 0) > len(self.sockets):
            self._do("early_report", ic, None, lambda _: send(UNLOADED, key, site))
        if fault := self._do("jam", ic):
            self.stand = self.clock() + fault["seconds"]
        if self._do("restart", ic):
            self.forget = True
        return answer

    def _wire(self, fault: dict[str, Any], ppu: str) -> str | None:
        """On the connection of this PPU, which is new afterwards; or on one more than PLASMA serves."""
        own = self.transport.lines[self.transport.ppus.index(ppu) % len(self.transport.lines)]
        if fault["kind"] == "connection_cut":
            own.cut = True                                  # at its next request
            return None
        fifth, said, more = fault["kind"] == "connection_fifth", "NOT_KNOWN", []
        with ExitStack() as held:
            try:
                for line in self.transport.lines if fifth else [own]:
                    held.enter_context(line.lock)
                    line.read(0, 4)                         # connected, and served
                said = "closed"
                if fifth:
                    more = [type(own)(self.plan["transport"]) for _ in range(5 - len(self.transport.lines))]
                    for line in more:
                        line.read(0, 4)
                    return "answered"
                own._peer.sendall(FRAMES[fault["kind"]])
                time.sleep(fault.get("seconds", 0))
                return None if fault["kind"] != "frame_length" else "answered" if own._peer.recv(1) else "closed"
            except OSError as exc:
                return "open" if isinstance(exc, TimeoutError) else said
            finally:
                for line in (own, *more):
                    line.close()

    def tick(self) -> bool:
        """The look of the MES at its order, and its own faults."""
        while self.seen < self.taken:
            self.seen += 1
            for kind in ("mes_gone", "order_twice", "order_revision", "credential_wrong"):
                self._do(kind, self.seen, None, self._mes)
        return self.clock() < self.gone or self.mes.tick()

    def _mes(self, fault: dict[str, Any]) -> str | None:
        mes, order = self.mes, self.mes.order
        if fault["kind"] == "mes_gone":
            self.gone = self.clock() + fault["seconds"]
            return None
        if fault["kind"] == "credential_wrong":
            route = rest.ORDERS if mes.url.startswith("http:") else rest.ORDERS.replace("/api", "/api/machine", 1)
            try:
                api._opener(True).open(Request(f"{mes.url}{route}/{order['work_order_id']}", headers={
                    "Authorization": "Bearer plasma_mc_wrong." + "A" * 43}), timeout=5).close()
                return "ACCEPTED"
            except OSError as exc:
                return f"HTTP {getattr(exc, 'code', 'without an answer')}"
        if fault["kind"] == "order_revision":
            mes.order = {**order, "revision": order["revision"] + 1, "max_makeup": order["max_makeup"] + 1}
        try:
            mes.submit()
        except api.ManagerRefused as exc:
            mes.order = order
            return exc.code
        return "ACCEPTED" if mes.view["revision"] == mes.order["revision"] else "another order"
