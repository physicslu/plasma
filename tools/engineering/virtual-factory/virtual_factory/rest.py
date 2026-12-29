"""The Handler's messages over REST, and the MES. Rules of the MES:
docs/development/handler-integration.md, "Sessions: the part of the MES"."""
from __future__ import annotations

import base64
import hashlib
import time
from collections.abc import Callable
from typing import Any

from plasma_cli import api

from .handler import READY, Journal, Key, Site

ORDERS, STARTS, BATCHES = (f"/api/programming/{name}" for name in ("work-orders", "starts", "batches"))
CONTRACT = "1"


class Refused(RuntimeError):
    """This Controller, PPU or credential is not one the simulator may use."""


def fleet(url: str) -> dict[str, dict[str, Any]]:
    """The Mock PPUs of this credential by alias; anything else is refused."""
    if api._credential is None:     # without one the Manager would take this process for the Owner
        raise Refused("a machine credential is needed")
    answer = api.manager_fleet(url)
    if answer.get("contract_version") != CONTRACT:
        raise Refused(f"Manager contract {answer.get('contract_version')!r}; this version supports {CONTRACT!r}")
    if real := [p["alias"] for p in answer["ppus"] if p.get("ppu_class") != "mock"]:
        raise Refused(f"not a Mock PPU: {', '.join(real)}. The credential must name Mock PPUs only")
    return {p["alias"]: p for p in sorted(answer["ppus"], key=lambda p: p["alias"])}


class RestTransport:
    def __init__(self, url: str, order_id: str):
        self.url, self.route = url, f"{ORDERS}/{order_id}"

    def read(self) -> dict[Key, Site] | None:
        try:
            order = api.manager_call(self.url, "GET", self.route)["work_order"]
        except api.FleetError:
            return None
        return {(s["ppu_alias"], s["site_id"]): Site(
            s["state"], s["session"] is not None, s["unload_permitted"] is True, s.get("result"),
            s["cycle_id"], s["load_seq"]) for s in order.get("sites", ())}

    def send(self, event: str, key: Key, site: Site) -> str:
        body = {"event": event, "ppu_alias": key[0], "site_id": key[1], "cycle_id": site.cycle_id}
        if event == READY:
            body["load_seq"] = site.load_seq + 1
        try:
            answer = api.manager_call(self.url, "POST", self.route + "/handler-events", body)
            return "DUPLICATE" if answer["duplicate"] else "ACCEPTED"
        except api.ManagerRefused as exc:
            return exc.code or f"HTTP {exc.status}"
        except api.FleetError:
            return "NOT_KNOWN"

    def close(self) -> None:
        """Each request had its own connection."""


class Mes:
    """One order: submits it, keeps a session where one is needed, reads its end."""

    def __init__(self, url: str, order_id: str, order: dict[str, Any], targets: list[dict[str, Any]],
                 image: bytes, events: Journal, clock: Callable[[], float] = time.monotonic):
        self.url, self.events, self.clock, self.targets = url, events, clock, targets
        self.job = {"icpn": order["ic"], "operations": order["operations"]}
        self.image = {"image_base64": base64.b64encode(image).decode(), "image_filename": "virtual-factory.bin"}
        self.order = {**self.job, "work_order_id": order_id, "revision": 1, "lot": "VIRTUAL-FACTORY",
                      "source_sha256": hashlib.sha256(image).hexdigest(), "targets": targets,
                      "target_quantity": order["target"], "max_makeup": order["make_up"],
                      "handler": api._credential.partition(".")[0].removeprefix("plasma_mc_")}
        self.view: dict[str, Any] = {}
        #: PPU -> its last session, since when, attempts without a lasting one, when to try again, why.
        self.ppus: dict[str, dict[str, Any]] = {t["ppu_alias"]: {
            "batch": None, "opened": 0.0, "tries": 0, "next": 0.0, "why": None} for t in targets}

    def submit(self) -> None:
        """The same statement again is answered with the order as it is: safe after a lost answer."""
        for last in (False, False, True):
            try:
                self.view = api.manager_call(self.url, "POST", ORDERS, self.order, timeout=10)["work_order"]
                return
            except api.ManagerUnknown:
                if last:
                    raise
                time.sleep(1)

    def tick(self) -> bool:
        """One look at the order; False when it has ended."""
        try:
            self.view = view = api.manager_call(
                self.url, "GET", f"{ORDERS}/{self.order['work_order_id']}")["work_order"]
        except api.FleetError:
            return True
        if view["state"] != "OPEN":
            return False
        if view["status"] == "SHORTAGE" and all(s["state"] == "EMPTY" for s in view["sites"]):
            self._call("close", f"{ORDERS}/{view['work_order_id']}/close", {"close": "CLOSE_WORK_ORDER"})
            return True
        for target in self.targets:
            self._session(target, [s for s in view["sites"] if s["ppu_alias"] == target["ppu_alias"]])
        return True

    def _session(self, target: dict[str, Any], sites: list[dict[str, Any]]) -> None:
        ppu, now = self.ppus[target["ppu_alias"]], self.clock()
        if any(s["session"] for s in sites):
            if now - ppu["opened"] > 10:                    # it lasts
                ppu.update(tries=0, why=None)
            return
        usable = [s for s in sites if s["state"] != "HELD"]     # a held Site needs a person
        needed = self.view["missing"] > self.view["running"] and self.view["status"] != "SHORTAGE"
        if now < ppu["next"] or not usable or not (needed or any(s["state"] != "EMPTY" for s in usable)):
            return
        if ppu["batch"]:
            ppu["why"] = self._why(ppu["batch"]) or ppu["why"]
        ppu.update(batch=None, opened=now, next=now + min(30, 2 ** ppu["tries"]), tries=ppu["tries"] + 1)
        start = (self._call("start", STARTS, {"kind": "batch"}) or {}).get("start")
        if start is None:
            return
        body = {**self.job, **self.image, "start_id": start["start_id"],
                "targets": [{"ppu_alias": target["ppu_alias"], "site_ids": [s["site_id"] for s in usable]}],
                "work_order": {"work_order_id": self.view["work_order_id"], "revision": self.order["revision"]}}
        try:
            batch = api.manager_call(self.url, "POST", BATCHES, body, timeout=10)["batch"]
        except api.ManagerRefused as exc:
            ppu["why"] = exc.code
            self._call("void", f"{STARTS}/{start['start_id']}/void", {"void": "VOID_UNSTARTED_START"})
            self.events.write(kind="session", ppu=target["ppu_alias"], refused=exc.code)
            return
        except api.ManagerUnknown:                          # never sent again: ask what became of it
            batch = self._reconcile(start["start_id"])
        if batch:
            ppu["batch"] = batch["batch_id"]
        self.events.write(kind="session", ppu=target["ppu_alias"], batch=ppu["batch"], start=start["start_id"])

    def _reconcile(self, start_id: str) -> dict[str, Any] | None:
        for _ in range(2):
            try:
                found = api.manager_call(self.url, "GET", f"{STARTS}/{start_id}")["reconciliation"]
            except api.FleetError:
                return None
            if found["state"] != "ACCEPTANCE_PENDING":
                return found["batch"]
            self._call("void", f"{STARTS}/{start_id}/void", {"void": "VOID_UNSTARTED_START"})
        return None

    def _why(self, batch_id: str) -> str | None:
        try:
            batch = api.manager_batch(self.url, batch_id)
        except api.FleetError:
            return None
        return ", ".join(sorted({u["reason"] for u in batch["units"] if u.get("reason")})) or batch.get("reason")

    def _call(self, what: str, route: str, body: dict[str, Any]) -> dict[str, Any] | None:
        try:
            return api.manager_call(self.url, "POST", route, body)
        except api.FleetError as exc:
            self.events.write(kind="refused", what=what, why=str(exc))
            return None
