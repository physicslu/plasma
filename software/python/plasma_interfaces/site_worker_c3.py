"""Runtime-side client of the local Stage C-3 Site Worker (control socket).

plasma-server (the trusted Runtime, identified by the Worker through its
systemd MainPID) runs one REST Site Job through C-3 as:

  stage Job-owned Normalized Image -> open_job_session(profile)
  -> bind_image(image identity) -> run(programming) -> close_session -> remove staged image

A ``programming`` Job runs its ordered erase / program / verify ``operations``
list in ONE session: a list with program or verify binds its Image the same
way; an erase-only list and an independent ``read`` Job carry no Image and bind
their exact Job range with ``bind_range`` (``run_job_operations``).

The Worker owns Site admission, PS-local OpenOCD, SAFE_OFF verification and
sealing. The verified Bundle Flash profile is pinned once at Session open;
bind_image sends SHA256, size and the verified Job Binding ``load_address``,
never a second Geometry declaration; the Worker re-derives the erase window from
the session Profile. Wire protocol: ``plasma.ppu.site-worker.v3`` (one JSON line).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import socket
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

from plasma_core import job_timing
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_opf import bundle_v3
from plasma_opf.bundle_v3 import COMPLETION_POLICIES
from plasma_opf.site_safety import closed_session_context

PROTOCOL = "plasma.ppu.site-worker.v3"
DEFAULT_IMAGE_ROOT = Path("/run/plasma-server/normalized-images")


class SiteWorkerRefused(Exception):
    def __init__(self, code: str, safety: Mapping[str, Any] | None = None) -> None:
        super().__init__(code)
        self.code = code
        # The Worker's structured safety statement (``ppu_site_worker._safety``),
        # carried verbatim; judged by its consumers, never trusted here.
        self.safety = dict(safety) if isinstance(safety, Mapping) else None


class SiteWorkerControlClient:
    def __init__(self, socket_path: Path, timeout_s: float = 30.0) -> None:
        self.socket_path = Path(socket_path)
        self.timeout_s = timeout_s
        # Set before any operation other than the read-only ``status`` is sent.
        self.session_requested = False
        # What the Worker proved when it closed the last Job's Session.
        self.closed_context: dict[str, Any] = {}

    def call(self, op: str, *, timeout_s: float | None = None,
             stage_event: Callable[[dict[str, Any]], None] | None = None,
             **fields: Any) -> dict[str, Any]:
        if op != "status":
            self.session_requested = True
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(self.timeout_s if timeout_s is None else timeout_s)
                sock.connect(str(self.socket_path))
                sock.sendall((json.dumps({"protocol": PROTOCOL, "op": op, **fields}) + "\n").encode())
                data = b""
                reply = None
                while reply is None:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                    while b"\n" in data:
                        line, data = data.split(b"\n", 1)
                        item = json.loads(line.decode("utf-8"))
                        event = item.get("stage_event") if isinstance(item, dict) else None
                        if event is not None:
                            if stage_event is not None and isinstance(event, dict):
                                try:
                                    stage_event(event)
                                except Exception:
                                    pass  # Observation never changes the run result.
                        else:
                            reply = item
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise SiteWorkerRefused("SITE_WORKER_UNREACHABLE:" + type(exc).__name__) from exc
        return self._result(reply)

    async def wait(self, op: str, *, timeout_s: float | None = None,
                   stage_event: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
                   **fields: Any) -> dict[str, Any]:
        """``call`` for the long operations: waits on the event loop, so a
        running Job holds no thread that a cancel or STATUS needs."""
        self.session_requested = True
        limit_s = self.timeout_s if timeout_s is None else timeout_s
        reply = writer = None
        try:
            async with asyncio.timeout(limit_s):
                # No line limit, as in ``call``: a read returns its bytes in one line.
                reader, writer = await asyncio.open_unix_connection(
                    str(self.socket_path), limit=sys.maxsize // 2)
                writer.write((json.dumps({"protocol": PROTOCOL, "op": op, **fields}) + "\n").encode())
                await writer.drain()
            while reply is None:
                async with asyncio.timeout(limit_s):
                    line = await reader.readline()
                if not line.endswith(b"\n"):
                    break
                item = json.loads(line.decode("utf-8"))
                event = item.get("stage_event") if isinstance(item, dict) else None
                if event is None:
                    reply = item
                elif stage_event is not None and isinstance(event, dict):
                    try:
                        await stage_event(event)
                    except Exception:
                        pass  # Observation never changes the run result.
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise SiteWorkerRefused("SITE_WORKER_UNREACHABLE:" + type(exc).__name__) from exc
        finally:
            if writer is not None:
                writer.close()
        return self._result(reply)

    @staticmethod
    def _result(reply: Any) -> dict[str, Any]:
        if not isinstance(reply, dict):
            raise SiteWorkerRefused("SITE_WORKER_REPLY_INVALID")
        if not reply.get("ok"):
            raise SiteWorkerRefused(str(reply.get("error")), reply.get("safety"))
        result = reply.get("result")
        if not isinstance(result, dict):
            raise SiteWorkerRefused("SITE_WORKER_REPLY_INVALID")
        return result

    def open_job_session(self, *, job_id: str, sites: list[int], max_runtime_s: int,
                         provider_route: Mapping[str, Any], deadline_monotonic: float,
                         profile: Mapping[str, Any] | None = None,
                         expected_engine_selection_sha256: str | None = None,
                         ) -> dict[str, Any]:
        fields = {"provider_route": dict(provider_route),
                  "deadline_monotonic": deadline_monotonic}
        if profile is not None:
            fields["profile"] = dict(profile)
        if expected_engine_selection_sha256 is not None:
            fields["expected_engine_selection_sha256"] = expected_engine_selection_sha256
        return self.call("open_job_session", job_id=job_id, sites=sites,
                         max_runtime_s=max_runtime_s, **fields)


def stage_image(image_root: Path, job_id: str, image: bytes) -> Path:
    """Write the Job-owned Normalized Image exactly once (never reuse a file)."""
    image_root = Path(image_root)
    path = image_root / f"{job_id}.bin"
    if path.parent != image_root or "/" in job_id or job_id in {".", ".."}:
        raise PlasmaError(ErrorCode.INVALID_ARGUMENT, "job_id cannot name a staged image")
    image_root.mkdir(mode=0o750, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
    try:
        view = memoryview(image)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    return path


def _refusal(stage: str, exc: SiteWorkerRefused, **context: Any) -> PlasmaError:
    code = exc.code
    unknown = code.startswith("OUTCOME_UNKNOWN")
    safe_failure = code.startswith("OPERATION_FAILED_SAFE:")
    not_ready = code.startswith(("ENGINE_NOT_READY", "WORKER_ENGINE_",
                                 "SITE_WORKER_UNREACHABLE"))
    return PlasmaError(
        ErrorCode.INTERFACE_NOT_CONFIGURED if not_ready else ErrorCode.INTERFACE_FAILURE,
        f"C-3 Site Worker {stage} refused: {code}",
        recoverable=safe_failure,
        context={"site_worker_stage": stage, "site_worker_code": code,
                 "outcome_unknown": unknown, **context,
                 **({"site_worker_safety": exc.safety}
                    if exc.safety is not None and not unknown else {})},
    )




async def _open_session(session_factory: Callable[[], Mapping[str, Any]], context: Mapping[str, Any],
                        ) -> tuple[Mapping[str, Any], asyncio.CancelledError | None]:
    """A cancel or the Job limit never loses a Session: the open that a thread has
    begun is waited for, and the caller closes the Session before it raises the cancel."""
    started = ended = False

    def open_session() -> Mapping[str, Any]:
        nonlocal started
        started = True
        if ended:
            raise SiteWorkerRefused("JOB_ENDED_BEFORE_OPEN")
        return session_factory()

    opening = asyncio.ensure_future(job_timing.in_thread("open_session", open_session))
    try:
        return await asyncio.shield(opening), None
    except asyncio.CancelledError as cancel:
        ended = True
        if not started:  # no thread was free: nothing is sent any more
            opening.cancel()
        while not opening.done():
            with suppress(asyncio.CancelledError):
                await asyncio.wait({opening})
        error = None if opening.cancelled() else opening.exception()
        if isinstance(error, SiteWorkerRefused) and error.code.startswith("SITE_WORKER_"):
            # No valid answer: the Session may exist.
            raise PlasmaError(
                ErrorCode.INTERFACE_FAILURE,
                "C-3 Site Worker open was not confirmed after the Job ended",
                context={**context, "site_worker_stage": "open", "site_worker_code": error.code,
                         "outcome_unknown": True}) from None
        if opening.cancelled() or error is not None:
            raise
        return opening.result(), cancel


async def _close_quietly(client: SiteWorkerControlClient,
                         session_id: str) -> Mapping[str, Any] | None:
    try:
        return await client.wait("close_session", session_id=session_id)
    except SiteWorkerRefused:
        return None


PROGRAMMING = "programming"
SEQUENCE_OPERATIONS = ("erase", "program", "verify")
FINALIZATIONS = COMPLETION_POLICIES


def _steps_error(operations: tuple[str, ...], result: Mapping[str, Any], *, address: int,
                 length: int, erase_range: tuple[int, int] | None,
                 digest: str | None, icpn: str,
                 hex_image: Mapping[str, Any] | None = None) -> str | None:
    """Runtime-side re-check of the Worker ``programming`` receipt (None: proven)."""
    steps = result.get("steps")
    if hex_image is not None:
        plan = result.get("image_plan")
        try:
            plan_sha = bundle_v3.check_image_plan(
                plan, image_sha256=str(digest), icpn=icpn,
                resource_set_sha256=hex_image["resource_set_sha256"],
                window=(address, length), erase_unit=hex_image["erase_unit"])
        except bundle_v3.BundleBuildError as exc:
            return str(exc)
        return None if (
            result.get("operations") == list(operations)
            and hex_image["truncation_approval"] == (plan_sha if plan["dropped"] else None)
            and steps == bundle_v3.image_plan_steps(plan, operations)) else "HEX plan"
    if (result.get("operations") != list(operations) or not isinstance(steps, dict)
            or set(steps) != set(operations)
            or not all(isinstance(steps[op], dict) for op in operations)):
        return "operations"
    if "erase" in operations:
        erase = steps["erase"]
        if ((erase.get("erase_address"), erase.get("erase_length")) != erase_range
                or (operations == ("erase",) and (erase.get("blank_verified") is not True
                                                  or erase.get("bytes_verified") != length))):
            return "erase"
    if "program" in operations:
        program = steps["program"]
        if program.get("write_address") != address or program.get("bytes_written") != length:
            return "program"
    if "verify" in operations:
        verify = steps["verify"]
        if (verify.get("verify_address") != address or verify.get("bytes_verified") != length
                or verify.get("readback_sha256") != digest):
            return "verify"
    return None


async def run_job_operations(
    client: SiteWorkerControlClient,
    *,
    operation: str,
    operations: tuple[str, ...] | None,
    job_id: str,
    site_id: int,
    icpn: str,
    image: bytes | None,
    image_root: Path,
    max_runtime_s: int,
    session_factory: Callable[[], Mapping[str, Any]],
    address: int,
    length: int,
    erase_range: tuple[int, int] | None = None,
    attempt: int = 1,
    stage_event: Callable[[str, str, dict[str, Any]], Awaitable[None]] | None = None,
    finalization: str = "NO_RESET",
    hex_image: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """One ``programming`` Job (ordered erase / program / verify list) or one
    independent ``read`` Job, in ONE C-3 session.

    ``finalization`` is the PPU-admitted Completion Policy of a programming
    Job (Programming Profile v2); the Worker runs it only after every listed
    operation succeeded. A ``read`` is always NO_RESET.

    The session, cancellation, close and SAFE_OFF contract is shared by all
    supported Jobs. A list containing program or verify binds the exact
    Job Image; erase-only and read bind the exact Job range and stage nothing.
    A ``read`` returns its bytes under ``data`` only after length and SHA256
    are proven.

    ``hex_image`` (``resource_set_sha256``, ``truncation_approval``, ``erase_unit``): the Image
    is an Intel HEX file and address / length are the window it may write.
    """
    if operation == PROGRAMMING:
        steps = tuple(operations or ())
        if (not steps or steps != tuple(op for op in SEQUENCE_OPERATIONS if op in steps)
                or steps == ("erase", "verify")):
            raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED,
                              "C-3 programming operations list is not supported")
    elif operation == "read" and operations is None:
        steps = ("read",)
    else:
        raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED,
                          f"C-3 has no {operation} Job operation")
    if finalization not in FINALIZATIONS or (operation == "read" and finalization != "NO_RESET"):
        raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED,
                          f"C-3 {operation} cannot finalize with {finalization}")
    image_operation = "program" in steps or "verify" in steps
    if image_operation != bool(image) or (
            image_operation and hex_image is None and len(image) != length):
        raise PlasmaError(ErrorCode.INVALID_ARGUMENT,
                          f"C-3 {operation} Image does not match the Job range")
    writes = "erase" in steps or "program" in steps
    digest = hashlib.sha256(image).hexdigest() if image_operation else None
    context = {"job_id": job_id, "site_id": site_id, "icpn": icpn, "operation": operation,
               "operations": list(steps), "address": address, "length": length}
    # Staging stays synchronous: a cancelled await must never orphan a
    # half-written Job image outside the cleanup below.
    with job_timing.span("stage_image"):
        staged = stage_image(image_root, job_id, image) if image_operation else None
    session_id: str | None = None
    try:
        try:
            opened, cancel = await _open_session(session_factory, context)
            session_id = str(opened["session_id"])
            if cancel is not None:
                raise cancel
            if image_operation:
                bound = await job_timing.in_thread(
                    "bind_image", client.call, "bind_image", session_id=session_id,
                    image_sha256=digest, image_size=len(image), load_address=address,
                    **({} if hex_image is None else {
                        "hex_image": {
                        "window": length,
                        "resource_set_sha256": hex_image["resource_set_sha256"],
                        "truncation_approval": hex_image["truncation_approval"]}}))
                bound_ok = (bound.get("load_address") == address
                            and bound.get("image_size") == len(image)
                            and bound.get("image_sha256") == digest
                            and (erase_range is None
                                 or (bound.get("erase_address"), bound.get("erase_length"))
                                 == erase_range))
            else:
                bound = await job_timing.in_thread(
                    "bind_range", client.call, "bind_range", session_id=session_id,
                    address=address, length=length)
                bound_ok = (bound.get("address") == address and bound.get("length") == length
                            and bound.get("operation") == steps[0])
            if not bound_ok:
                raise PlasmaError(
                    ErrorCode.INTERFACE_FAILURE,
                    "C-3 Site Worker bound a different range than the Job Binding",
                    context={**context, "site_worker_stage": "bind",
                             "site_worker_bind": dict(bound)},
                )
            last_sequence = 0
            async def relay(event: dict[str, Any]) -> None:
                nonlocal last_sequence
                if stage_event is None:
                    return
                sequence = event.get("sequence")
                if (event.get("job_id") != job_id or event.get("site_id") != site_id
                        or event.get("session_id") != session_id
                        or type(sequence) is not int or sequence != last_sequence + 1
                        or event.get("stage") not in steps
                        or event.get("state") not in ("started", "completed", "failed")):
                    return
                last_sequence = sequence
                fields = {"job_id": job_id, "site_id": site_id,
                          "session_id": session_id, "attempt": attempt,
                          "sequence": sequence}
                await stage_event(event["stage"], event["state"], fields)
            with job_timing.span("worker_run"):
                result = await client.wait(
                    "run", timeout_s=max_runtime_s + 30.0,
                    **({"stage_event": relay, "observe_stages": True}
                       if stage_event is not None and opened.get("stage_events") is True else {}),
                    session_id=session_id, site=site_id, operation=operation,
                    **({"finalization": finalization} if operation == PROGRAMMING else {}))
            if isinstance(result.get("timing_ms"), dict):
                # Site Worker admission / OpenOCD / revoke timing for this run.
                job_timing.mark("site_worker", **result["timing_ms"])
        except SiteWorkerRefused as exc:
            stage = "open" if session_id is None else "run"
            raise _refusal(stage, exc, **context) from None
        if result.get("result") != "PASS":
            raise PlasmaError(
                ErrorCode.INTERFACE_FAILURE,
                f"C-3 {operation} failed: {result.get('code', 'FAIL')}",
                recoverable=result.get("safe_off") is True,
                context={**context, "site_worker_result": result},
            )
        data = None
        if operation == "read":
            try:
                data = base64.b64decode(result.get("data_base64") or "", validate=True)
            except ValueError:
                data = b""
            result = {k: v for k, v in result.items() if k != "data_base64"}
            mismatch = (None if (len(data) == length
                                 and hashlib.sha256(data).hexdigest() == result.get("sha256")
                                 and result.get("read_address") == address
                                 and result.get("read_length") == length
                                 and result.get("bytes_read") == length) else "read")
        else:
            mismatch = _steps_error(
                steps, result, address=address, length=length,
                erase_range=erase_range if image_operation else (address, length),
                digest=digest, icpn=icpn, hex_image=hex_image)
        final = result.get("finalization") if isinstance(result.get("finalization"), dict) else {}
        if mismatch is None and (
                final.get("requested") != finalization
                or final.get("execution") != ("NOT_REQUESTED" if finalization == "NO_RESET"
                                              else "SUCCEEDED")):
            # A PASS must carry the Completion Policy it was asked to apply.
            mismatch = "finalization"
        if mismatch is not None:
            raise PlasmaError(
                ErrorCode.INTERFACE_FAILURE,
                f"C-3 {operation} evidence ({mismatch}) does not match the Job Binding",
                context={**context, "site_worker_result": result,
                         "outcome_unknown": writes},
            )
        evidence = {**result, "session_id": session_id}
        if digest is not None:
            evidence["image_sha256"] = digest
        if data is not None:
            evidence["data"] = data
        return evidence
    finally:
        try:
            if session_id is not None:
                closed = await asyncio.shield(_close_quietly(client, session_id))
                if closed is None or not closed.get("closed") or closed.get("sealed_sites"):
                    raise PlasmaError(
                        ErrorCode.INTERFACE_FAILURE,
                        "C-3 Site Worker close did not confirm hardware release",
                        context={**context, "site_worker_stage": "close",
                                 "outcome_unknown": True},
                    )
                client.closed_context = closed_session_context(
                    closed, job_id=job_id, site_id=site_id, operation=operation)
        finally:
            if staged is not None:
                try:
                    staged.unlink()
                except FileNotFoundError:
                    pass
