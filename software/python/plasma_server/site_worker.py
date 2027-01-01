from __future__ import annotations

import asyncio
import contextlib
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from plasma_core.config import SiteConfig
from plasma_core.enums import JobState, SiteState
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_core.failure_policy import terminal_state_for_error
from plasma_core import job_timing
from plasma_core.job_logging import JobEventLogger, OutputManager
from plasma_core.models import ErrorDetail, ExecutionOutput, JobAttemptResult, JobResult, iso_now
from plasma_handlers.base import BaseHandler
from plasma_interfaces.runtime_context import RuntimeJobContext
from plasma_opf.site_safety import before_session_context

from .job_manager import JobRuntime


def _terminal_log_event(state: JobState) -> tuple[str, str]:
    """Return the structured log event and level for a terminal job state."""
    events = {
        JobState.SUCCESS: ("job_completed", "INFO"),
        JobState.CANCELLED: ("job_cancelled", "WARNING"),
        JobState.TIMEOUT: ("job_timeout", "ERROR"),
        JobState.ABORTED: ("job_aborted", "ERROR"),
        JobState.FAILED: ("job_failed", "ERROR"),
        JobState.ERROR: ("job_error", "ERROR"),
    }
    try:
        return events[state]
    except KeyError as exc:
        raise ValueError(f"job state is not terminal: {state.value}") from exc


class SiteWorker:
    """Execute queued jobs for one Programming Site inside a PPU."""

    def __init__(
        self,
        config: SiteConfig,
        handler: BaseHandler,
        output: OutputManager,
        concurrency: asyncio.Semaphore,
        queue_depth: int,
    ) -> None:
        self.config = config
        self.handler = handler
        self.output = output
        self.concurrency = concurrency
        self.queue: asyncio.Queue[JobRuntime | None] = asyncio.Queue(maxsize=queue_depth)
        self.state = SiteState.IDLE
        self.current: JobRuntime | None = None
        self._runner: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._runner is None:
            self._runner = asyncio.create_task(self._run(), name=f"plasma-SITE{self.config.id}")

    async def stop(self) -> None:
        if self._runner is None:
            return
        if self.current and self.current.active_task and not self.current.active_task.done():
            self.current.cancel_requested = True
            self.current.active_task.cancel()
        await self.queue.put(None)
        await self._runner
        self._runner = None
        self.state = SiteState.STOPPED

    def enqueue(self, runtime: JobRuntime) -> None:
        try:
            self.queue.put_nowait(runtime)
        except asyncio.QueueFull as exc:
            raise PlasmaError(
                ErrorCode.SITE_BUSY,
                f"SITE{self.config.id} queue is full",
                recoverable=True,
            ) from exc
        if self.state is SiteState.IDLE:
            self.state = SiteState.QUEUED

    def cancel(self, runtime: JobRuntime) -> None:
        if runtime.state.terminal:
            return
        if not runtime.cancel_requested:
            runtime.cancelled_at = time.monotonic()
        runtime.cancel_requested = True
        runtime.cancel_event.set()
        if runtime.active_task and not runtime.active_task.done():
            runtime.active_task.cancel()

    @asynccontextmanager
    async def _concurrency_slot(self, runtime: JobRuntime):
        """Acquire the global slot while still allowing an immediate queued cancel."""
        acquire_task = asyncio.create_task(self.concurrency.acquire())
        cancel_task = asyncio.create_task(runtime.cancel_event.wait())
        acquired = False
        released = False
        try:
            await asyncio.wait({acquire_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED)
            if acquire_task.done() and not acquire_task.cancelled():
                acquire_task.result()
                acquired = True
            if runtime.cancel_requested:
                if not acquire_task.done():
                    acquire_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await acquire_task
                elif not acquired:
                    acquire_task.result()
                if acquired:
                    self.concurrency.release()
                    acquired = False
                    released = True
                yield False
                return
            if not acquired:
                await acquire_task
                acquired = True
            yield True
        finally:
            cancel_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await cancel_task
            if not acquire_task.done():
                acquire_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await acquire_task
            elif (
                not acquired
                and not released
                and not acquire_task.cancelled()
                and acquire_task.exception() is None
            ):
                self.concurrency.release()
            if acquired:
                self.concurrency.release()

    async def _run(self) -> None:
        while True:
            runtime = await self.queue.get()
            if runtime is None:
                self.queue.task_done()
                break
            self.current = runtime
            try:
                try:
                    await self._process(runtime)
                except Exception as exc:
                    await self._emergency_failure(runtime, exc)
            finally:
                self.current = None
                self.state = SiteState.QUEUED if not self.queue.empty() else SiteState.IDLE
                self.queue.task_done()

    async def _emergency_failure(self, runtime: JobRuntime, failure: Exception) -> None:
        """Resolve the Job even if logging/output/plugin infrastructure fails."""
        request = runtime.request
        if isinstance(failure, PlasmaError):
            error = failure
        elif isinstance(failure, OSError):
            error = PlasmaError(
                ErrorCode.OUTPUT_WRITE_FAILED,
                "job infrastructure write failed",
                original_exception=failure,
            )
        else:
            error = PlasmaError(
                ErrorCode.INTERNAL_ERROR,
                "site worker failed outside the handler boundary",
                original_exception=failure,
            )
        try:
            selected_interface = (
                self.handler.interface_for(request)
                if callable(getattr(self.handler, "interface_for", None))
                else self.handler.interface
            )
            await selected_interface.safe_shutdown()
        except Exception as exc:
            shutdown_error = (
                exc
                if isinstance(exc, PlasmaError)
                else PlasmaError(
                    ErrorCode.INTERFACE_FAILURE,
                    "interface safe shutdown failed during emergency recovery",
                    original_exception=exc,
                )
            )
            shutdown_error.context.setdefault("phase", "emergency_safe_shutdown")
            shutdown_error.context.setdefault("prior_error_code", error.code.value)
            shutdown_error.context.setdefault("prior_error_message", error.message)
            error = shutdown_error
        detail = ErrorDetail.from_exception(
            error,
            site_id=request.site_id,
            job_id=request.job_id,
            operation=request.operation,
        )
        state = terminal_state_for_error(error)
        if state not in {JobState.ERROR, JobState.TIMEOUT, JobState.CANCELLED}:
            # An exception escaping _process is an execution-infrastructure
            # failure even if the originating code used a generic error code.
            state = JobState.ERROR
        result = JobResult(
            job_id=request.job_id,
            site_id=request.site_id,
            operation=request.operation,
            state=state,
            created_at=runtime.created_at,
            started_at=runtime.started_at,
            finished_at=iso_now(),
            elapsed_ms=0,
            attempts=runtime.attempt,
            retry_exhausted=runtime.retry_exhausted,
            attempt_history=list(runtime.attempt_history),
            image_name=request.metadata.get("image_name"),
            image_size=request.image_size,
            image_sha256=request.image_sha256 if request.has_image else None,
            error=detail,
        )
        with contextlib.suppress(Exception):
            await self._write_terminal(runtime, result, detail)
        self._publish_terminal(runtime, result)

    async def _write_terminal(self, runtime: JobRuntime, result: JobResult,
                              error: ErrorDetail | None) -> None:
        """Make the outcome durable while the Job still counts as running."""
        runtime.outcome_decided = True
        runtime.updated_at = iso_now()
        await self.output.write_terminal_off_loop(
            {**self._state_payload(runtime, error), "state": result.state.value}, result)

    async def _finish(self, runtime: JobRuntime, logger: JobEventLogger,
                      result: JobResult, **fields: Any) -> None:
        """The trail, then the outcome, then its publication. A trail that cannot
        be kept turns a success into an error before anything is durable; the
        details, and with them the SAFE_OFF proof, stay. Any other outcome keeps
        its own error."""
        runtime.outcome_decided = True  # too late to cancel, as in _write_terminal
        event, level = _terminal_log_event(result.state)
        try:
            logger.event(event, level=level, state=result.state.value, **fields)
            await logger.written()
        except PlasmaError as exc:
            if result.state is JobState.SUCCESS:
                result.state = JobState.ERROR
                result.error = ErrorDetail.from_exception(
                    exc, site_id=result.site_id, job_id=result.job_id,
                    operation=result.operation)
        try:
            await self._write_terminal(runtime, result, result.error)
        except Exception as exc:
            with contextlib.suppress(PlasmaError):  # the trail named an outcome that is not durable
                logger.event("terminal_write_failed", level="ERROR", error=str(exc))
                await logger.written()
            raise
        self._publish_terminal(runtime, result)

    @staticmethod
    def _publish_terminal(runtime: JobRuntime, result: JobResult) -> None:
        runtime.state = result.state
        runtime.result = result
        if runtime.release_lease is not None:
            with contextlib.suppress(PlasmaError):  # only its log line can fail
                runtime.release_lease()
        if not runtime.future.done():
            runtime.future.set_result(result)

    def _state_payload(self, runtime: JobRuntime, error: ErrorDetail | None = None) -> dict[str, Any]:
        request = runtime.request
        return {
            "job_id": request.job_id,
            "site_id": request.site_id,
            "operation": request.operation.value,
            "state": runtime.state.value,
            "created_at": runtime.created_at,
            "started_at": runtime.started_at,
            "updated_at": runtime.updated_at,
            "client_id": request.client_id,
            "target": request.target,
            "image_size": request.image_size,
            "image_sha256": request.image_sha256 if request.has_image else None,
            # The PPU-verified binding survives a Runtime restart alongside the
            # terminal result; detailed recovery reads never infer it from PASS.
            "job_binding": runtime.job_binding,
            "original_job_binding": request.metadata.get("job_binding"),
            "active_asset_set": runtime.active_asset_set,
            "stage": runtime.stage,
            "stage_state": runtime.stage_state,
            "stage_states": dict(runtime.stage_states),
            "stage_events": [dict(item) for item in runtime.stage_events],
            "stage_progress_percent": runtime.stage_progress_percent,
            "progress_percent": runtime.progress_percent,
            "bytes_done": runtime.bytes_done,
            "bytes_total": runtime.bytes_total,
            "attempt": runtime.attempt,
            "attempt_history": [item.to_dict() for item in runtime.attempt_history],
            "retry_exhausted": runtime.retry_exhausted,
            "cancel_requested": runtime.cancel_requested,
            "error": error.to_dict() if error else None,
        }

    async def _process(self, runtime: JobRuntime) -> None:
        # The Job timing sink is bound only while this Job is processed.
        token = job_timing.bind(None)
        try:
            await self._process_job(runtime)
        finally:
            job_timing.unbind(token)

    async def _process_job(self, runtime: JobRuntime) -> None:
        request = runtime.request
        logger = JobEventLogger(
            self.output.job_directory(request.job_id), request.site_id, request.job_id)
        if runtime.cancel_requested:
            await self._finish_cancelled(runtime, logger, started=False)
            return

        async with self._concurrency_slot(runtime) as acquired:
            if not acquired:
                await self._finish_cancelled(runtime, logger, started=False)
                return
            if runtime.cancel_requested:
                await self._finish_cancelled(runtime, logger, started=False)
                return
            runtime.state = JobState.RUNNING
            runtime.started_at = iso_now()
            runtime.updated_at = runtime.started_at
            self.state = SiteState.RUNNING
            await self.output.write_state_off_loop(request.job_id, self._state_payload(runtime))
            if runtime.cancel_requested:  # cancelled during the write: nothing has run
                await self._finish_cancelled(runtime, logger, started=True)
                return
            logger.event(
                "job_started",
                operation=request.operation.value,
                target=request.target,
                client_id=request.client_id,
                image_size=request.image_size,
                image_sha256=request.image_sha256 if request.has_image else None,
                image_reference_scheme=request.image_ref.scheme if request.image_ref else None,
            )
            await logger.written()  # a trail that cannot be kept runs nothing
            if runtime.cancel_requested:  # cancelled during that wait
                await self._finish_cancelled(runtime, logger, started=True)
                return
            started_monotonic = time.monotonic()

            def timing_sink(phase: str, **fields: Any) -> None:
                logger.event("stage_timing", phase=phase,
                             t_ms=round((time.monotonic() - started_monotonic) * 1000.0, 1),
                             **fields)

            job_timing.bind(timing_sink)
            job_timing.mark("job_admission", **(runtime.admission_timing_ms or {}))
            job_timing.mark("queued", duration_ms=round(
                (started_monotonic - runtime.created_monotonic) * 1000.0, 1))
            # One Job budget includes every attempt, cleanup, and retry delay.
            job_deadline = started_monotonic + request.timeout_s
            runtime.deadline_monotonic = job_deadline
            attempts = 0
            output = ExecutionOutput()
            final_error: PlasmaError | None = None
            cancelled = False

            async def stage_callback(name: str, event: str, fields: dict[str, Any]) -> None:
                if "session_id" in fields:
                    binding = runtime.job_binding or request.metadata.get("job_binding") or {}
                    session = fields.get("session_id")
                    sequence = fields.get("sequence")
                    if (fields.get("job_id") != request.job_id
                            or fields.get("site_id") != request.site_id
                            or fields.get("attempt") != runtime.attempt
                            or type(session) is not str or not session
                            or type(sequence) is not int or sequence != runtime.stage_sequence + 1
                            or name not in binding.get("operations", ())
                            or event not in ("started", "completed", "failed")
                            or (runtime.stage_session_id is not None
                                and runtime.stage_session_id != session)):
                        return
                    previous = runtime.stage_states.get(name)
                    if ((event == "started" and previous is not None)
                            or (event in ("completed", "failed") and previous != "started")):
                        return
                    runtime.stage_session_id = session
                    runtime.stage_sequence = sequence
                    runtime.stage_events.append({"job_id": request.job_id,
                        "site_id": request.site_id, "session_id": session,
                        "attempt": runtime.attempt, "sequence": sequence,
                        "stage": name, "state": event, "at": iso_now()})
                level = "ERROR" if event == "failed" else "INFO"
                runtime.stage = name
                runtime.stage_state = event
                if name in ("erase", "program", "verify"):
                    runtime.stage_states[name] = event
                runtime.stage_progress_percent = float(
                    fields.get("stage_progress_percent", runtime.stage_progress_percent)
                )
                runtime.progress_percent = float(
                    fields.get("progress_percent", runtime.progress_percent)
                )
                if "bytes_done" in fields:
                    runtime.bytes_done = int(fields["bytes_done"])
                elif event == "started":
                    runtime.bytes_done = None
                if "bytes_total" in fields:
                    runtime.bytes_total = int(fields["bytes_total"])
                elif event == "started":
                    runtime.bytes_total = None
                runtime.updated_at = iso_now()
                # Live progress is served from the Runtime. The admitted/running
                # state and native operation guard survive a crash; the observed
                # trace is persisted with the outcome.
                logger.event(f"stage_{event}", level=level, stage=name, **fields)

            # Job-scoped Provider selection; same SiteWorker and PPU lease.
            selected_interface = (
                self.handler.interface_for(request)
                if callable(getattr(self.handler, "interface_for", None))
                else self.handler.interface
            )
            while attempts <= request.max_retries:
                attempts += 1
                runtime.attempt = attempts
                runtime.stage_states = {}
                runtime.stage_session_id = None
                runtime.stage_sequence = 0
                runtime.updated_at = iso_now()
                attempt_started_at = iso_now()
                attempt_started_monotonic = time.monotonic()
                logger.event("attempt_started", attempt=attempts)
                untouched = attempts == 1 or runtime.hardware_untouched
                runtime.hardware_untouched = untouched  # binding is not hardware access
                # Every interface is bound through the same trusted context,
                # rebuilt for each attempt. SiteWorker never decides which
                # authorization an interface may use: the context carries at
                # most one, and the interface refuses what it cannot consume.
                selected_interface.bind_runtime_job(RuntimeJobContext(
                    job_id=request.job_id,
                    site_id=request.site_id,
                    attempt=attempts,
                    deadline_monotonic=job_deadline,
                    active_asset_set=runtime.active_asset_set,
                    admitted_job_binding=runtime.job_binding,
                    trusted_provider=runtime.trusted_provider,
                    fpga_identity_guard=runtime.fpga_identity_guard,
                ))
                runtime.hardware_untouched = False
                runtime.active_task = asyncio.create_task(
                    self.handler.execute(request, stage_callback),
                    name=f"{request.job_id}-attempt-{attempts}",
                )
                try:
                    output = await asyncio.wait_for(
                        runtime.active_task, timeout=max(0.0, job_deadline - time.monotonic()))
                    final_error = None
                except TimeoutError as exc:
                    # A cancel accepted in time stays one, however long the clean-up took.
                    cancelled = (runtime.cancelled_at is not None
                                 and runtime.cancelled_at < job_deadline)
                    final_error = PlasmaError(
                        ErrorCode.OPERATION_CANCELLED, "job was cancelled",
                        original_exception=exc,
                        context=dict(selected_interface.closed_context),
                    ) if cancelled else PlasmaError(
                        ErrorCode.OPERATION_TIMEOUT,
                        f"operation exceeded {request.timeout_s:.3f} seconds",
                        recoverable=True,
                        original_exception=exc,
                        context=dict(selected_interface.closed_context),
                    )
                except asyncio.CancelledError:
                    cancelled = True
                    final_error = PlasmaError(
                        ErrorCode.OPERATION_CANCELLED,
                        "job was cancelled",
                        original_exception="asyncio.CancelledError",
                        context=dict(selected_interface.closed_context),
                    )
                except PlasmaError as exc:
                    final_error = exc
                    # The attempt ended by itself, so nothing of it still runs.
                    # After a timeout or cancel a thread may: never a proof.
                    runtime.hardware_untouched = (
                        untouched and not runtime.active_task.cancelling()
                        and not selected_interface.hardware_requested)
                    if runtime.hardware_untouched and attempts == 1:
                        # Say it in the result too, or the Manager cannot know (#2107).
                        final_error.context.update(before_session_context(
                            job_id=request.job_id, site_id=request.site_id,
                            operation=request.operation.value, code=final_error.message))
                except Exception as exc:
                    final_error = PlasmaError(
                        ErrorCode.INTERNAL_ERROR,
                        "unexpected handler exception",
                        original_exception=exc,
                    )
                finally:
                    runtime.active_task = None
                may_retry = (final_error is not None and final_error.recoverable
                             and attempts <= request.max_retries)
                runtime.outcome_decided = not may_retry  # then too late to cancel
                try:
                    await logger.written()
                except PlasmaError as exc:
                    # Storage that fails ends the Job: no success, no further
                    # attempt. An earlier error stays, with its SAFE_OFF proof.
                    if may_retry:
                        final_error.context["retry_stopped_by"] = exc.code.value
                    may_retry, runtime.outcome_decided = False, True
                    final_error = final_error or exc

                if final_error is None:
                    runtime.attempt_history.append(
                        JobAttemptResult(
                            attempt=attempts,
                            state=JobState.SUCCESS,
                            started_at=attempt_started_at,
                            finished_at=iso_now(),
                            elapsed_ms=round((time.monotonic() - attempt_started_monotonic) * 1000),
                        )
                    )
                    break

                retry_eligible = not cancelled and may_retry
                retry_scheduled = retry_eligible and time.monotonic() < job_deadline
                attempt_error = ErrorDetail.from_exception(
                    final_error,
                    site_id=request.site_id,
                    job_id=request.job_id,
                    operation=request.operation,
                    retry_count=max(0, attempts - 1),
                )
                runtime.attempt_history.append(
                    JobAttemptResult(
                        attempt=attempts,
                        state=terminal_state_for_error(final_error),
                        started_at=attempt_started_at,
                        finished_at=iso_now(),
                        elapsed_ms=round((time.monotonic() - attempt_started_monotonic) * 1000),
                        retry_scheduled=retry_scheduled,
                        error=attempt_error,
                    )
                )
                runtime.updated_at = iso_now()

                if cancelled:
                    break
                if retry_scheduled:
                    logger.event(
                        "job_retry",
                        level="WARNING",
                        attempt=attempts,
                        error_code=final_error.code.value,
                        failure_source=attempt_error.failure_source,
                        message=final_error.message,
                        backoff_s=request.retry_backoff_s,
                    )
                    try:
                        await selected_interface.safe_shutdown()
                    except Exception as exc:
                        runtime.attempt_history[-1].retry_scheduled = False
                        final_error = (
                            exc
                            if isinstance(exc, PlasmaError)
                            else PlasmaError(
                                ErrorCode.INTERFACE_FAILURE,
                                "interface safe shutdown failed before retry",
                                original_exception=exc,
                                context={"phase": "retry_safe_shutdown"},
                            )
                        )
                        break
                    if request.retry_backoff_s > 0:
                        try:
                            await asyncio.wait_for(
                                runtime.cancel_event.wait(),
                                timeout=min(request.retry_backoff_s,
                                            max(0.0, job_deadline - time.monotonic())),
                            )
                        except TimeoutError:
                            pass
                    if runtime.cancel_requested:
                        runtime.attempt_history[-1].retry_scheduled = False
                        cancelled = True
                        final_error = PlasmaError(
                            ErrorCode.OPERATION_CANCELLED,
                            "job was cancelled during retry backoff",
                            context=dict(selected_interface.closed_context),
                        )
                        break
                    continue
                # A late handler exception can win over wait_for's timeout.
                # Preserve the attempt error, but report why no retry can run.
                if retry_eligible and final_error.code is not ErrorCode.OPERATION_TIMEOUT:
                    final_error = PlasmaError(
                        ErrorCode.OPERATION_TIMEOUT,
                        f"operation exceeded {request.timeout_s:.3f} seconds",
                        recoverable=True,
                        original_exception=final_error,
                        context=dict(selected_interface.closed_context),
                    )
                runtime.retry_exhausted = bool(
                    final_error.recoverable and attempts > request.max_retries
                )
                break

            elapsed_ms = round((time.monotonic() - started_monotonic) * 1000)
            shutdown_error: PlasmaError | None = None
            try:
                await selected_interface.safe_shutdown()
            except Exception as exc:
                logger.event("safe_shutdown_failed", level="ERROR", error=str(exc))
                shutdown_error = (
                    exc
                    if isinstance(exc, PlasmaError)
                    else PlasmaError(
                        ErrorCode.INTERFACE_FAILURE,
                        "interface safe shutdown failed",
                        original_exception=exc,
                        context={"phase": "safe_shutdown"},
                    )
                )

            if shutdown_error is not None:
                if final_error is not None:
                    shutdown_error.context.setdefault("prior_error_code", final_error.code.value)
                    shutdown_error.context.setdefault("prior_error_message", final_error.message)
                final_error = shutdown_error

            if cancelled:
                state = JobState.CANCELLED
                runtime.stage_state = "cancelled"
            elif final_error:
                state = terminal_state_for_error(final_error)
                runtime.stage_state = "error" if state is JobState.ERROR else state.value
            else:
                state = JobState.SUCCESS
                runtime.stage_state = "completed"
                runtime.stage_progress_percent = 100.0
                runtime.progress_percent = 100.0

            if (state is not JobState.SUCCESS and runtime.stage_session_id is not None
                    and runtime.stage in runtime.stage_states
                    and runtime.stage_states[runtime.stage] == "started"):
                runtime.stage_states[runtime.stage] = "failed"
                runtime.stage_state = "failed"
                if runtime.stage_session_id is not None:
                    runtime.stage_sequence += 1
                    runtime.stage_events.append({"job_id": request.job_id,
                        "site_id": request.site_id, "session_id": runtime.stage_session_id,
                        "attempt": runtime.attempt, "sequence": runtime.stage_sequence,
                        "stage": runtime.stage, "state": "failed", "at": iso_now(),
                        "source": "runtime_terminal"})

            error_detail = (
                ErrorDetail.from_exception(
                    final_error,
                    site_id=request.site_id,
                    job_id=request.job_id,
                    operation=request.operation,
                    retry_count=max(0, attempts - 1),
                )
                if final_error
                else None
            )

            result = JobResult(
                job_id=request.job_id,
                site_id=request.site_id,
                operation=request.operation,
                state=state,
                created_at=runtime.created_at,
                started_at=runtime.started_at,
                finished_at=iso_now(),
                elapsed_ms=elapsed_ms,
                attempts=attempts,
                retry_exhausted=runtime.retry_exhausted,
                attempt_history=list(runtime.attempt_history),
                image_name=request.metadata.get("image_name"),
                image_size=request.image_size,
                image_sha256=request.image_sha256 if request.has_image else None,
                error=error_detail,
                details=output.details,
            )

            if state is JobState.SUCCESS and output.read_sections:
                runtime.outcome_decided = True  # too late to cancel, as in _write_terminal
                try:
                    paths = await asyncio.to_thread(
                        self.output.write_read_sections,
                        request.job_id,
                        request.site_id,
                        output.read_sections,
                    )
                    result.output_files = [str(path) for path in paths]
                except PlasmaError as exc:
                    result.state = JobState.ERROR
                    result.error = ErrorDetail.from_exception(
                        exc,
                        site_id=request.site_id,
                        job_id=request.job_id,
                        operation=request.operation,
                    )

            await self._finish(
                runtime, logger, result,
                elapsed_ms=result.elapsed_ms,
                attempts=result.attempts,
                retry_exhausted=result.retry_exhausted,
                error_code=result.error.error_code if result.error else None,
                failure_source=result.error.failure_source if result.error else None,
                output_files=result.output_files,
            )

    async def _finish_cancelled(
        self,
        runtime: JobRuntime,
        logger: JobEventLogger,
        *,
        started: bool,
    ) -> None:
        request = runtime.request
        error = PlasmaError(ErrorCode.OPERATION_CANCELLED, "job was cancelled before execution")
        detail = ErrorDetail.from_exception(
            error,
            site_id=request.site_id,
            job_id=request.job_id,
            operation=request.operation,
        )
        result = JobResult(
            job_id=request.job_id,
            site_id=request.site_id,
            operation=request.operation,
            state=JobState.CANCELLED,
            created_at=runtime.created_at,
            started_at=runtime.started_at if started else None,
            finished_at=iso_now(),
            elapsed_ms=0,
            attempts=0,
            retry_exhausted=False,
            attempt_history=list(runtime.attempt_history),
            image_name=request.metadata.get("image_name"),
            image_size=request.image_size,
            image_sha256=request.image_sha256 if request.has_image else None,
            error=detail,
        )
        runtime.stage_state = "cancelled"
        await self._finish(runtime, logger, result)
