"""Work Order rules (AF-02): what an order is, and when it may use one more unit.

Plain functions over one record. The Batch coordinator owns the records, calls
these under its own lock and writes them to the production log.
"""
from __future__ import annotations

import re
import secrets
from datetime import datetime, timezone
from typing import Any, Mapping

from .machine_auth import _ID, _ORDER as ID, Machine, owned
from .programming import ProgrammingError

MAX_QUANTITY = 10_000_000
#: A new revision may change these and nothing else.
QUANTITY = ("target_quantity", "max_makeup")
#: What the client states. A different binding is a different Work Order.
BINDING = ("work_order_id", "lot", "icpn", "operations", "target_finalization", "profile",
           "route_id", "source_sha256", "targets")
REQUIRED = {"work_order_id", "revision", "lot", "icpn", "operations", "source_sha256",
            "targets", "target_quantity"}
#: Handler orders (AF-03). A Site of such an order is EMPTY, LOADED, TERMINAL (the
#: load has its result and the proof for it) or HELD (it has no proof: only the
#: Owner may clear it). Everything else a Handler reads is calculated.
READY, UNLOADED = "PresentationReady", "UnloadAcknowledged"
EVENTS = {READY: "PRESENTATION_READY", UNLOADED: "UNLOAD_ACKNOWLEDGED"}
NOT_PROCESSED = "NOT_PROCESSED"
COUNTS = ("pass", "fail", "unknown", "blocked", "attempts")
RESULT = BINDING + QUANTITY + (
    "revision", "state", "ppu_class", "profile_snapshot_sha256", "route_sha256",
    "resource_set_sha256", "counts", "load_seq", "handler", "submitted_by", "created_at", "ended_at")


QUOTA_BLOCKS = ("WORK_ORDER_QUOTA_RESERVED", "WORK_ORDER_MAKEUP_EXHAUSTED")


def refused(code: str, message: str, status: int = 409) -> ProgrammingError:
    return ProgrammingError(status, code, f"{message}; nothing was started")


def _text(value: Any, limit: int) -> bool:
    return (type(value) is str and 0 < len(value) <= limit and value.isascii()
            and value.isprintable() and value == value.strip())


def _count(value: Any, least: int) -> bool:
    return type(value) is int and least <= value <= MAX_QUANTITY


def parse(body: Any, targets: list[dict[str, Any]]) -> dict[str, Any]:
    """The client's statement of one revision, complete and in one form."""
    if not isinstance(body, Mapping) or not REQUIRED <= set(body) <= REQUIRED | {
            "max_makeup", "target_finalization", "profile", "route_id", "handler"}:
        raise ProgrammingError(400, "invalid_request",
                               "a Work Order requires " + ", ".join(sorted(REQUIRED)))
    order = {"max_makeup": 0, "target_finalization": "NO_RESET", "profile": None,
             "route_id": None, **body, "targets": targets}
    operations, profile = order["operations"], order["profile"]
    if not (type(order["work_order_id"]) is str and re.fullmatch(ID, order["work_order_id"])
            and _text(order["lot"], 64) and _text(order["icpn"], 96)
            and type(order["source_sha256"]) is str
            and re.fullmatch(r"[0-9a-f]{64}", order["source_sha256"])
            and _text(order["target_finalization"], 64)
            and _count(order["revision"], 1) and _count(order["target_quantity"], 1)
            and _count(order["max_makeup"], 0)
            and (profile is None or (profile and isinstance(profile, Mapping)))
            and (order["route_id"] is None or _text(order["route_id"], 64))
            and ("handler" not in order or type(order["handler"]) is str
                 and re.fullmatch(_ID, order["handler"]))):
        raise ProgrammingError(400, "invalid_request", "a Work Order field is invalid")
    # PASS counts a good unit only if the unit was written and read back.
    if operations not in (["program", "verify"], ["erase", "program", "verify"]):
        raise ProgrammingError(400, "invalid_request",
                               "a Work Order programs and verifies (with or without erase)")
    return order


def readable(order: Mapping[str, Any], caller: Machine | None) -> bool:
    """Whoever submitted an order reads it, and so does the Handler it names."""
    return owned(order, caller) or caller.credential_id == order.get("handler")


def same_binding(order: Mapping[str, Any], stated: Mapping[str, Any]) -> bool:
    # ``get``: an order of an older version has no route_id.
    return (all(order.get(name) == stated[name] for name in BINDING)
            and order.get("handler") == stated.get("handler"))


def same_revision(order: Mapping[str, Any], stated: Mapping[str, Any]) -> bool:
    return same_binding(order, stated) and all(
        order[name] == stated[name] for name in QUANTITY + ("revision",))


def quota_block(order: Mapping[str, Any], running: int, unresolved: int) -> str | None:
    """Why one more unit may not start now. ``running`` units and UNKNOWN ones
    that nobody acknowledged (``unresolved``) could each still be a good unit."""
    counts = order["counts"]
    if counts["pass"] + running + unresolved >= order["target_quantity"]:
        return "WORK_ORDER_QUOTA_RESERVED"
    # An UNKNOWN unit used its IC once, whether or not it is acknowledged.
    if (counts["pass"] + counts["fail"] + counts["unknown"] + running
            >= order["target_quantity"] + order["max_makeup"]):
        return "WORK_ORDER_MAKEUP_EXHAUSTED"
    return None


def count(order: dict[str, Any], results: list[str], attempts: int) -> None:
    """Add final results of units, each once."""
    counts = {**order["counts"], "attempts": order["counts"]["attempts"] + attempts}
    for name in results:
        counts[name] += 1
    order["counts"] = counts


def view(order: Mapping[str, Any], running: int, unresolved: int) -> dict[str, Any]:
    counts = order["counts"]
    block = quota_block(order, running, unresolved)
    status = order["state"]
    if status == "OPEN" and not running:
        if unresolved and block is not None:
            status = "UNKNOWN_UNRESOLVED"
        elif block == "WORK_ORDER_MAKEUP_EXHAUSTED":
            status = "SHORTAGE"
    return {**{name: order[name] for name in RESULT if name in order}, "status": status,
            "processed": counts["pass"] + counts["fail"],
            "missing": max(0, order["target_quantity"] - counts["pass"]),
            "running": running, "unknown_unresolved": unresolved}


# ------------------------------------------------------------ Handler (AF-03)
def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def site_key(alias: str, site: int) -> str:
    return f"site:{alias}#{site}"


def site_keys(order: Mapping[str, Any]) -> list[str]:
    return [site_key(t["ppu_alias"], site) for t in order["targets"] for site in t["site_ids"]
            ] if order.get("handler") else []


def empty_site(site: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """An empty socket and the one-time number of its next load."""
    return {"state": "EMPTY", "cycle_id": secrets.token_hex(16), "since": _now(),
            "load_seq": site["load_seq"] if site else 0,
            "previous": site["cycle_id"] if site else None}


def parse_site_message(body: Any, order: Mapping[str, Any], extra: Mapping[str, type]
                       ) -> tuple[str, dict[str, Any]]:
    """The Site a message is about; every field is stated and nothing else."""
    kinds = {"ppu_alias": str, "site_id": int, "cycle_id": str, **extra}
    if (not isinstance(body, Mapping) or set(body) != set(kinds)
            or any(type(body[name]) is not kind for name, kind in kinds.items())):
        raise ProgrammingError(400, "invalid_request",
                               "this message requires exactly " + ", ".join(sorted(kinds)))
    key = site_key(body["ppu_alias"], body["site_id"])
    if key not in order:  # nor does one of an order that is only a record now
        raise refused("work_order_site_mismatch", "a Site does not belong to the Work Order")
    return key, order[key]


def stale(site: Mapping[str, Any]) -> ProgrammingError:
    return refused("handler_event_stale", "this is not the current load of the Site, which is "
                   f"{site['state']}; read the Work Order")
