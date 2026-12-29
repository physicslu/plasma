"""One run: the orders of a scenario, one after the other, into one folder."""
from __future__ import annotations

import json
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from plasma_cli import api

from . import __version__, checks, modbus, rest, scenario
from .handler import Handler, Journal, RuleBroken


def targets(order: dict[str, Any], ppus: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """The PPUs and Sites an order uses; refused if the credential has not all of them."""
    names = order["ppus"] if isinstance(order["ppus"], list) else list(ppus)[:order["ppus"]]
    wanted = list(range(1, order["sites"] + 1))
    for name in names if isinstance(order["ppus"], list) else names + [""] * (order["ppus"] - len(names)):
        ppu = ppus.get(name)
        if ppu is None or not set(wanted) <= {s["site_id"] for s in ppu["sites"]}:
            raise rest.Refused(f"PPU {name or '(too few)'} with Sites {wanted} is not in the scope of the credential")
        if not ppu.get("execution_ready"):
            raise rest.Refused(f"PPU {name} is not ready")
    return [{"ppu_alias": name, "site_ids": wanted} for name in names]


def check(plan: dict[str, Any]) -> dict[str, Any]:
    """Everything that can be refused before the first request that writes."""
    ppus = rest.fleet(plan["controller"])
    orders = [targets(order, ppus) for order in plan["orders"]]
    if plan["transport"] != "rest":
        modbus.check(plan["transport"], sorted({t["ppu_alias"] for order in orders for t in order}))
    return {"simulator": __version__, "contract": rest.CONTRACT, "controller": plan["controller"],
            "transport": plan["transport"], "plan_sha256": scenario.plan_hash(plan), "mock_ppus": list(ppus),
            "orders": orders}


def run(plan: dict[str, Any], folder: Path, ppu_logs: Path | None = None) -> dict[str, Any]:
    """Run, or go on with a run that was killed; the report in the end."""
    head = check(plan)
    folder.mkdir(parents=True, exist_ok=True)
    kept = folder / "run.json"
    if kept.exists():
        first = json.loads(kept.read_text())
        if any(first.get(name) != head[name] for name in ("plan_sha256", "controller", "transport")):
            raise rest.Refused(f"{folder} belongs to another plan, Controller or transport")
    else:
        first = {**head, "run": f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{secrets.token_hex(3)}"}
        kept.write_text(json.dumps(first, indent=1))
        (folder / "scenario.json").write_text(json.dumps(plan, indent=1))
    events = Journal(folder / "events.jsonl")
    end = time.monotonic() + plan["limits"]["max_minutes"] * 60
    try:
        events.write(kind="start")
        for number, order in enumerate(plan["orders"]):
            if any(line["kind"] == "ended" and line["order"] == number for line in events.lines):
                continue
            if not _order(plan, number, order, first, folder, events, end):
                break
    finally:
        events.close()
    return checks.report(folder, ppu_logs)


def _order(plan: dict[str, Any], number: int, order: dict[str, Any], head: dict[str, Any],
           folder: Path, events: Journal, end: float) -> bool:
    """True when the order has ended and the machine has none of its ICs in a socket."""
    order_id = f"VF-{head['run']}-{number + 1}"
    mes = rest.Mes(plan["controller"], order_id, order, head["orders"][number], scenario.image(plan), events)
    book, setting = Journal(folder / f"ics-{number + 1}.jsonl"), plan["handler"]
    transport = rest.RestTransport(plan["controller"], order_id) if plan["transport"] == "rest" else (
        modbus.ModbusTransport(plan["transport"], order_id, [t["ppu_alias"] for t in head["orders"][number]]))
    machine = Handler(transport, book, events, arms=setting["arms"],
                      settle_s=setting["settle_s"],
                      seconds=lambda ic, movement: scenario.seconds(plan, number, ic, movement))
    stop, broken = threading.Event(), []

    def move() -> None:
        try:
            while not stop.wait(setting["poll_s"]):
                machine.step()
        except Exception as exc:  # noqa: BLE001 - a machine that stands still is a result, not a crash
            broken.append(exc)

    mes.submit()
    events.write(kind="order", order=number, id=order_id)
    hands = threading.Thread(target=move, daemon=True)
    hands.start()
    seen, since, why = None, time.monotonic(), None
    try:
        while mes.tick() or machine.sockets:
            now, state = time.monotonic(), (machine.moves, mes.view["counts"])
            if state != seen:
                seen, since = state, now
            why = (f"the machine stopped: {broken[0]}" if broken else "time is over" if now > end else
                   "nothing has changed for too long" if now - since > plan["limits"]["stall_minutes"] * 60 else None)
            if why:
                break
            time.sleep(1)
    except KeyboardInterrupt:
        why = "stopped by the user"
    finally:
        stop.set()
        hands.join(30)
        transport.close()
        book.close()
    if why:
        events.write(kind="incomplete", order=number, why=why, rule_broken=bool(broken) and isinstance(
            broken[0], RuleBroken), sites=[
                {k: s.get(k) for k in ("ppu_alias", "site_id", "state", "result", "reason")}
                for s in mes.view.get("sites", ()) if s["state"] != "EMPTY"],
            ppus={name: ppu["why"] for name, ppu in mes.ppus.items() if ppu["why"]})
        return False
    events.write(kind="ended", order=number, state=mes.view["state"])
    return True
