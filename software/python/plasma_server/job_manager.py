from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from plasma_core.enums import JobState
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_core.models import JobAttemptResult, JobRequest, JobResult, iso_now
from plasma_core.protocol import PROTOCOL_VERSION


@dataclass(slots=True)
class JobRuntime:
    request: JobRequest
    future: asyncio.Future[JobResult]
    state: JobState = JobState.QUEUED
    created_at: str = ""
    started_at: str | None = None
    deadline_monotonic: float | None = None
    active_task: asyncio.Task[Any] | None = None
    cancel_requested: bool = False
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    result: JobResult | None = None
    stage: str | None = None
    stage_state: str | None = None
    stage_states: dict[str, str] = field(default_factory=dict)
    stage_events: list[dict[str, Any]] = field(default_factory=list)
    stage_session_id: str | None = field(default=None, repr=False)
    stage_sequence: int = field(default=0, repr=False)
    stage_progress_percent: float = 0.0
    progress_percent: float = 0.0
    bytes_done: int | None = None
    bytes_total: int | None = None
    attempt: int = 0
    # Observed, never assumed: no attempt of this Job asked for hardware access.
    hardware_untouched: bool = field(default=False, repr=False)
    attempt_history: list[JobAttemptResult] = field(default_factory=list)
    retry_exhausted: bool = False
    active_asset_set: dict[str, Any] | None = None
    # OFE-1B: PPU-verified Job Binding identity, echoed for the Manager receipt.
    job_binding: dict[str, Any] | None = None
    trusted_provider: Any | None = field(default=None, repr=False)
    # U8: checks the loaded FPGA identity against the Batch Reservation's pin.
    fpga_identity_guard: Any | None = field(default=None, repr=False)
    updated_at: str = ""
    # The Manager holds the evidence durably; Status no longer offers it.
    evidence_acknowledged: bool = field(default=False, repr=False)
    # Ends once the QUEUED state is durable and the Job is in its Site queue,
    # or the Job is refused and ``future`` carries the reason.
    admission: asyncio.Task[None] | None = field(default=None, repr=False)
    # The last state write before the outcome; it may outlive its attempt.
    checkpoint: asyncio.Task[None] | None = field(default=None, repr=False)
    # The outcome is being made durable: too late to cancel, not yet published.
    outcome_decided: bool = field(default=False, repr=False)
    # Ends this Job's part of the PPU execution lease, in the same step that
    # publishes the outcome: no one sees a finished Job that still holds it.
    release_lease: Callable[[], None] | None = field(default=None, repr=False)
    # Observation only: monotonic creation time and enqueue admission timing.
    created_monotonic: float = field(default_factory=time.monotonic, repr=False)
    admission_timing_ms: dict[str, float] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not self.created_at:
            self.created_at = iso_now()
        if not self.updated_at:
            self.updated_at = self.created_at

    def snapshot(self, protocol_version: str = PROTOCOL_VERSION) -> dict[str, Any]:
        if protocol_version != PROTOCOL_VERSION:
            raise PlasmaError(
                ErrorCode.PROTOCOL_VERSION_UNSUPPORTED,
                f"unsupported protocol version: {protocol_version!r}",
            )
        data: dict[str, Any] = {
            "job_id": self.request.job_id,
            "site_id": self.request.site_id,
            "operation": self.request.operation.value,
            "state": self.state.value,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "cancel_requested": self.cancel_requested,
            "stage": self.stage,
            "stage_state": self.stage_state,
            "stage_states": dict(self.stage_states),
            "stage_events": [dict(item) for item in self.stage_events],
            "stage_progress_percent": self.stage_progress_percent,
            "progress_percent": self.progress_percent,
            "bytes_done": self.bytes_done,
            "bytes_total": self.bytes_total,
            "attempt": self.attempt,
            "attempt_history": [item.to_dict(protocol_version) for item in self.attempt_history],
            "retry_exhausted": self.retry_exhausted,
            "active_asset_set": self.active_asset_set,
            "job_binding": self.job_binding,
            "updated_at": self.updated_at,
        }
        if self.result:
            data["result"] = self.result.to_dict(protocol_version)
        return data

    def verification_snapshot(self, protocol_version: str = PROTOCOL_VERSION) -> dict[str, Any]:
        """Bounded terminal fields needed by Manager verification, without telemetry history."""
        data = self.snapshot(protocol_version)
        return {key: data.get(key) for key in (
            "job_id", "site_id", "operation", "state", "attempt",
            "job_binding", "stage", "stage_state", "stage_states",
            "progress_percent", "bytes_done", "bytes_total", "result")}


class JobRegistry:
    def __init__(self) -> None:
        self._jobs: dict[str, JobRuntime] = {}
        #: Only ever grows: a change that is undone, such as a refused Job,
        #: never brings back an earlier value.
        self.changes = 0

    def create(self, request: JobRequest) -> JobRuntime:
        if request.job_id in self._jobs:
            raise PlasmaError(ErrorCode.DUPLICATE_JOB, f"job already exists: {request.job_id}")
        # Full Job outputs remain on disk for exact-ID recovery; RAM retains a
        # bounded recent window plus every in-flight Job.
        terminal = [job_id for job_id, runtime in self._jobs.items() if runtime.state.terminal]
        for job_id in terminal[:-128]:
            del self._jobs[job_id]
        self.changes += 1
        future: asyncio.Future[JobResult] = asyncio.get_running_loop().create_future()
        runtime = JobRuntime(request=request, future=future)
        self._jobs[request.job_id] = runtime
        return runtime

    def discard(self, job_id: str) -> None:
        """Remove a Job that failed before worker admission completed."""
        self._jobs.pop(job_id, None)

    def get(self, job_id: str) -> JobRuntime:
        try:
            return self._jobs[job_id]
        except KeyError as exc:
            raise PlasmaError(ErrorCode.JOB_NOT_FOUND, f"job not found: {job_id}") from exc

    def all(self) -> list[JobRuntime]:
        return list(self._jobs.values())
