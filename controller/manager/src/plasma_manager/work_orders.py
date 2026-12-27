"""Work Order rules (AF-02): what an order is, and when it may use one more unit.

Plain functions over one record. The Batch coordinator owns the records, calls
these under its own lock and writes them to the production log.
"""
from __future__ import annotations

import re
from typing import Any, Mapping

from .machine_auth import _ORDER as ID
from .programming import ProgrammingError

MAX_QUANTITY = 10_000_000
#: A new revision may change these and nothing else.
QUANTITY = ("target_quantity", "max_makeup")
#: What the client states. A different binding is a different Work Order.
BINDING = ("work_order_id", "lot", "icpn", "operations", "target_finalization", "profile",
           "source_sha256", "targets")
REQUIRED = {"work_order_id", "revision", "lot", "icpn", "operations", "source_sha256",
            "targets", "target_quantity"}
COUNTS = ("pass", "fail", "unknown", "blocked", "attempts")
RESULT = BINDING + QUANTITY + (
    "revision", "state", "ppu_class", "profile_snapshot_sha256", "resource_set_sha256",
    "counts", "load_seq", "submitted_by", "created_at", "ended_at")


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
            "max_makeup", "target_finalization", "profile"}:
        raise ProgrammingError(400, "invalid_request",
                               "a Work Order requires " + ", ".join(sorted(REQUIRED)))
    order = {"max_makeup": 0, "target_finalization": "NO_RESET", "profile": None, **body,
             "targets": targets}
    operations, profile = order["operations"], order["profile"]
    if not (type(order["work_order_id"]) is str and re.fullmatch(ID, order["work_order_id"])
            and _text(order["lot"], 64) and _text(order["icpn"], 96)
            and type(order["source_sha256"]) is str
            and re.fullmatch(r"[0-9a-f]{64}", order["source_sha256"])
            and _text(order["target_finalization"], 64)
            and _count(order["revision"], 1) and _count(order["target_quantity"], 1)
            and _count(order["max_makeup"], 0)
            and (profile is None or (profile and isinstance(profile, Mapping)))):
        raise ProgrammingError(400, "invalid_request", "a Work Order field is invalid")
    # PASS counts a good unit only if the unit was written and read back.
    if operations not in (["program", "verify"], ["erase", "program", "verify"]):
        raise ProgrammingError(400, "invalid_request",
                               "a Work Order programs and verifies (with or without erase)")
    return order


def same_binding(order: Mapping[str, Any], stated: Mapping[str, Any]) -> bool:
    return all(order[name] == stated[name] for name in BINDING)


def same_revision(order: Mapping[str, Any], stated: Mapping[str, Any]) -> bool:
    return same_binding(order, stated) and all(
        order[name] == stated[name] for name in QUANTITY + ("revision",))


def quota_block(order: Mapping[str, Any], running: int, unresolved: int) -> str | None:
    """Why one more unit may not start now. ``running`` units and UNKNOWN ones
    that nobody acknowledged (``unresolved``) could each still be a good unit."""
    counts = order["counts"]
    if order["state"] != "OPEN":
        return "WORK_ORDER_ENDED"
    if counts["pass"] + running + unresolved >= order["target_quantity"]:
        return "WORK_ORDER_QUOTA_RESERVED"
    # An UNKNOWN unit used its IC once, whether or not it is acknowledged.
    if (counts["pass"] + counts["fail"] + counts["unknown"] + running
            >= order["target_quantity"] + order["max_makeup"]):
        return "WORK_ORDER_MAKEUP_EXHAUSTED"
    return None


def count(order: dict[str, Any], results: list[str], attempts: int) -> None:
    """Add the final results of one Batch, once."""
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
