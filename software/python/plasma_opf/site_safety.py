"""Structured C-3 Site Worker safety evidence: the ONE judgment.

``ps/runtime/ppu_site_worker.py`` (``_safety``) states what happened to a Site
when a Job ended without a PASS (docs/architecture/site-safety-evidence-v1.md).
The Runtime states it for a Job that it refused before it asked for a Session.
The PPU Runtime (``plasma_server.site_manager``, Reservation release) and the
Manager (``plasma_manager.programming``, Receipt) judge that statement with
this function, so the two can never disagree about which statement is trusted.
"""
from __future__ import annotations

from typing import Any

SITE_SAFETY_SCHEMA = "plasma.ppu.site-safety.v1"
PRE_HARDWARE_DENIED = "PRE_HARDWARE_DENIED"
FAILED_SAFE_OFF_VERIFIED = "FAILED_SAFE_OFF_VERIFIED"
_SITE_SAFETY_PREFIX = {PRE_HARDWARE_DENIED: "TRANSPORT_DENIED:",
                       FAILED_SAFE_OFF_VERIFIED: "OPERATION_FAILED_SAFE:"}
#: Stage of the Runtime's own statement (#2107); it is always PRE_HARDWARE_DENIED.
BEFORE_SESSION = "before_session"
_RUNTIME_PREFIX = "RUNTIME_DENIED:"


def before_session_context(*, job_id: str, site_id: int, operation: str,
                           code: str) -> dict[str, Any]:
    """Error context of a Job whose only attempt ended by itself before the
    Runtime asked the Worker for a Session. Only ``SiteWorker`` can know that."""
    return {"job_id": job_id, "site_id": site_id, "operation": operation,
            "outcome_unknown": False, "site_worker_stage": BEFORE_SESSION,
            "site_worker_code": _RUNTIME_PREFIX + code,
            "site_worker_safety": {
                "schema": SITE_SAFETY_SCHEMA, "class": PRE_HARDWARE_DENIED,
                "job_id": job_id, "site": site_id, "operation": operation,
                "stage": BEFORE_SESSION, "code": code,
                "hardware_touched": False, "safe_off": None}}


def closed_session_context(closed: Any, *, job_id: str, site_id: int,
                           operation: str) -> dict[str, Any]:
    """Error context of a Job that ended before its ``run`` answered (cancel,
    timeout), from the Worker's close reply; ``{}`` if that proves nothing."""
    statements = closed.get("safety") if isinstance(closed, dict) else None
    for safety in statements if isinstance(statements, list) else ():
        kind = safety.get("class") if isinstance(safety, dict) else None
        if type(kind) is str and kind in _SITE_SAFETY_PREFIX:
            context = {"job_id": job_id, "site_id": site_id, "operation": operation,
                       "outcome_unknown": False, "site_worker_stage": "run",
                       "site_worker_code": _SITE_SAFETY_PREFIX[kind] + str(safety.get("code")),
                       "site_worker_safety": safety}
            if site_safety_class(context, job_id=job_id, site_id=site_id, operation=operation):
                return context
    return {}


def site_safety_class(context: Any, *, job_id: Any, site_id: Any,
                      operation: Any) -> str | None:
    """PRE_HARDWARE_DENIED / FAILED_SAFE_OFF_VERIFIED, or None (unproven).

    Trusted only when the structured statement names exactly this Job, Site,
    operation and the ``run`` stage of the Worker (or ``before_session`` of the
    Runtime, PRE_HARDWARE_DENIED only), the outcome is explicitly known, and
    the refusal code matches the statement's class. A code text alone (e.g.
    ``TRANSPORT_DENIED:``) proves nothing.
    """
    if not isinstance(context, dict) or context.get("outcome_unknown") is not False:
        return None
    safety = context.get("site_worker_safety")
    if not isinstance(safety, dict) or safety.get("schema") != SITE_SAFETY_SCHEMA:
        return None
    kind, code = safety.get("class"), safety.get("code")
    prefix, stage = _SITE_SAFETY_PREFIX.get(kind) if type(kind) is str else None, "run"
    if kind == PRE_HARDWARE_DENIED and safety.get("stage") == BEFORE_SESSION:
        prefix, stage = _RUNTIME_PREFIX, BEFORE_SESSION
    if (prefix is None or type(code) is not str or not code
            or context.get("site_worker_code") != prefix + code):
        return None
    if context.get("site_worker_stage") != stage or safety.get("stage") != stage:
        return None
    if (type(job_id) is not str or safety.get("job_id") != job_id
            or context.get("job_id") != job_id):
        return None
    if (type(site_id) is not int or type(safety.get("site")) is not int
            or safety.get("site") != site_id or context.get("site_id") != site_id):
        return None
    if (type(operation) is not str or safety.get("operation") != operation
            or context.get("operation") != operation):
        return None
    touched, safe_off = safety.get("hardware_touched"), safety.get("safe_off")
    if kind == PRE_HARDWARE_DENIED:
        return kind if touched is False and safe_off is None else None
    return kind if touched is True and safe_off is True else None
