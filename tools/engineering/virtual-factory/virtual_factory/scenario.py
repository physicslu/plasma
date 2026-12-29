"""One scenario file and what follows from its seed."""
from __future__ import annotations

import hashlib
import json
import random
import re
from pathlib import Path
from typing import Any

SCHEMA = "plasma.virtual-factory.scenario/1"
#: Name -> default; None: must be stated.
TOP = {"schema": None, "name": None, "seed": None, "orders": None, "handler": {}, "limits": {},
       "controller": "http://127.0.0.1:18180", "transport": "rest", "image_bytes": 65536}
ORDER = {"target": None, "make_up": 0, "ppus": 8, "sites": 8, "ic": "STM32F103C8T6",
         "operations": ["erase", "program", "verify"]}
HANDLER = {"load_s": 0.5, "unload_s": 0.5, "arms": 0, "poll_s": 0.2, "settle_s": 5.0}
LIMITS = {"max_minutes": 60, "stall_minutes": 5}


class ScenarioError(ValueError):
    """The file is refused as a whole."""


def _filled(given: Any, known: dict[str, Any], where: str) -> dict[str, Any]:
    if not isinstance(given, dict) or not set(given) <= set(known):
        raise ScenarioError(f"{where}: unknown field {sorted(set(given) - set(known))}"
                            if isinstance(given, dict) else f"{where}: not an object")
    full = {**known, **given}
    if missing := [name for name, value in full.items() if value is None]:
        raise ScenarioError(f"{where}: {', '.join(missing)} missing")
    return full


def _number(value: Any, least: float, most: float, where: str, kind: type | tuple = (int, float)) -> None:
    if isinstance(value, bool) or not isinstance(value, kind) or not least <= value <= most:
        raise ScenarioError(f"{where}: a number from {least} to {most}")


def load(path: Path) -> dict[str, Any]:
    try:
        return parse(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ScenarioError(f"{path}: {exc}") from exc


def parse(given: Any) -> dict[str, Any]:
    plan = _filled(given, TOP, "scenario")
    if plan["schema"] != SCHEMA:
        raise ScenarioError(f"schema {plan['schema']!r}; this version reads {SCHEMA}")
    if plan["transport"] != "rest" and not re.fullmatch(r"modbus://[\w.-]+:[0-9]{1,5}", str(plan["transport"])):
        raise ScenarioError("transport: rest, or modbus://ADDRESS:PORT of the Modbus adapter")
    if not isinstance(plan["orders"], list) or not plan["orders"]:
        raise ScenarioError("orders: at least one")
    _number(plan["seed"], 0, 2 ** 63, "seed", int)
    _number(plan["image_bytes"], 1, 65536, "image_bytes", int)
    plan["orders"] = [_filled(order, ORDER, f"orders[{i}]") for i, order in enumerate(plan["orders"])]
    for i, order in enumerate(plan["orders"]):
        for name, least, most in (("target", 1, 10_000_000), ("make_up", 0, 10_000_000), ("sites", 1, 8)):
            _number(order[name], least, most, f"orders[{i}].{name}", int)
        ppus = order["ppus"]
        if not (isinstance(ppus, list) and ppus and all(isinstance(p, str) and p for p in ppus)
                and len(set(ppus)) == len(ppus)):
            _number(ppus, 1, 8, f"orders[{i}].ppus", int)
    plan["handler"] = handler = _filled(plan["handler"], HANDLER, "handler")
    plan["limits"] = limits = _filled(plan["limits"], LIMITS, "limits")
    for name in ("load_s", "unload_s"):
        span = handler[name] if isinstance(handler[name], list) else [handler[name]] * 2
        if len(span) != 2:
            raise ScenarioError(f"handler.{name}: seconds, or [least, most]")
        _number(span[0], 0, 3600, f"handler.{name}")
        _number(span[1], span[0], 3600, f"handler.{name}")
        handler[name] = span
    _number(handler["arms"], 0, 8, "handler.arms (0: one for each Site)", int)
    _number(handler["poll_s"], .05, 1, "handler.poll_s")
    _number(handler["settle_s"], 0, 60, "handler.settle_s")
    for name in LIMITS:
        _number(limits[name], .01, 100_000, f"limits.{name}")
    return plan


def plan_hash(plan: dict[str, Any]) -> str:
    """Of everything that decides what is done; not where, under which name and over which transport."""
    return hashlib.sha256(json.dumps({k: v for k, v in plan.items() if k not in (
        "name", "controller", "transport")},
                                     sort_keys=True).encode()).hexdigest()


def seconds(plan: dict[str, Any], order: int, ic: int, movement: str) -> float:
    """How long the hand needs for this IC: the same in every run of this seed."""
    return random.Random(f"{plan['seed']}/{order}/{ic}/{movement}").uniform(*plan["handler"][movement])


def image(plan: dict[str, Any]) -> bytes:
    return random.Random(f"{plan['seed']}/image").randbytes(plan["image_bytes"])
