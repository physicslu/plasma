from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from plasma_core import job_timing
from plasma_core.enums import Operation
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_core.models import JobRequest

from plasma_opf.profile_v2 import SINGLE_SESSION_PROCEDURES

from .base import BaseInterface, ProgressCallback
from .runtime_context import RuntimeJobContext, thaw
from .site_worker_c3 import (
    DEFAULT_IMAGE_ROOT,
    SiteWorkerControlClient,
)


class OpenOCDInterface(BaseInterface):
    """Per-Site OpenOCD interface for the Z2 C-3 Site Worker product path.

    Every Job runs through the local Stage C-3 Site Worker, which owns Site
    admission and the PS-local OpenOCD. ``programming`` runs the ordered
    erase / program / verify ``operations`` list of its SiteManager-admitted
    Job Binding as ONE Job in ONE C-3 session (Program never erases, Verify
    never writes); ``read`` is an independent Job on its bound range;
    Separate erase / program /
    verify Jobs are not offered. The target config and Flash geometry come
    from the selected verified Bundle Profile. There is no IC Catalog,
    exact-ICPN compiler or software-validation process path. Without a Site
    Worker socket the interface cannot execute anything.
    """

    OPERATIONS = frozenset({Operation.PROGRAMMING, Operation.READ})
    CONSUMES_JOB_BINDING = True
    # What the installed ABI-v5 C-3 Worker adapter executes: one OpenOCD
    # session per Job, E/P/V with NO_RESET (default) / RESET_HALT / RESET_RUN,
    # READ with NO_RESET only. No segmentation and no hardware actions.
    EXECUTION_PROCEDURES = SINGLE_SESSION_PROCEDURES

    def __init__(self, options: dict[str, Any]) -> None:
        socket_path = options.get("site_worker_socket")
        self._site_worker = (
            SiteWorkerControlClient(Path(str(socket_path))) if socket_path else None
        )
        self.normalized_image_root = Path(
            str(options.get("normalized_image_root", DEFAULT_IMAGE_ROOT))
        )
        self._request: JobRequest | None = None
        self._prepared_profile: dict[str, Any] | None = None
        # Installed by the trusted Runtime composition, never by Job metadata.
        self.opf_flash_executor: Callable[..., Awaitable[dict[str, Any]]] | None = None
        self.opf_flash_preflight: Callable[..., dict[str, Any]] | None = None
        self.opf_memory_executor: Callable[..., Awaitable[dict[str, Any]]] | None = None
        self._context: RuntimeJobContext | None = None
        # Worker receipt of the prepared ``read`` Job (bytes excluded).
        self.operation_evidence: dict[str, Any] | None = None
        self.stage_event: Callable[[str, str, dict[str, Any]], Awaitable[None]] | None = None

    def bind_runtime_job(self, context: RuntimeJobContext) -> None:
        """Pin the Runtime-admitted context for one Job attempt.

        Its ``admitted_job_binding`` is the SiteManager-verified Binding whose
        ``range.address`` is the write address; it is required for every
        programming or read Job. A trusted
        Provider Action is not an authorization this path accepts.
        """
        context = self._require_runtime_context(context)
        if context.trusted_provider is not None:
            raise PlasmaError(
                ErrorCode.OPERATION_UNSUPPORTED,
                "C-3 executes an admitted Job Binding, not a Provider Action",
                context={"job_id": context.job_id, "site_id": context.site_id},
            )
        self._context = context
        if self._site_worker is not None:
            self._site_worker.session_requested = False

    @property
    def hardware_requested(self) -> bool:
        """The Site Worker is this interface's only way to the hardware."""
        return self._site_worker is not None and self._site_worker.session_requested

    def wire_site_worker(self, socket_path: Path) -> None:
        """Use the trusted platform configuration, not per-Site operator YAML."""
        self._site_worker = SiteWorkerControlClient(socket_path)

    @property
    def site_worker_ready(self) -> bool:
        """Configured for the C-3 Site Worker product path."""
        return self._site_worker is not None

    def memory_execution_procedures(self, resource: Mapping[str, Any], site_id: int):
        """Only the installed, explicitly selected C-3 adapter advertises memory operations.

        The historical interface name is retained for existing SiteConfig
        compatibility; it does not authorize or load the OpenOCD engine.
        """
        from .site_worker_c3 import SiteWorkerRefused

        if self.opf_memory_executor is None or self._site_worker is None:
            return None
        provider = next(p["id"] for p in resource["packages"]
                        if p["kind"] == "platform-provider")
        abi = resource["abi"]
        try:
            status = self._site_worker.call("status", timeout_s=2.0)
            rows = [row for row in status.get("provider_adapters", ())
                    if (row.get("provider_package"), row.get("transport"), row.get("driver_abi"))
                    == (provider, abi["transport"], abi["driver_abi"])]
            if len(rows) != 1:
                return None
            row = rows[0]
            if (row.get("not_ready") or site_id not in row.get("supported_sites", ())
                    or row.get("platform") != resource["target"]
                    or site_id in status.get("sealed_sites", ())
                    or site_id in status.get("admission_record_sites", ())):
                return None
            return row["execution_procedures"]
        except (SiteWorkerRefused, KeyError, TypeError, ValueError, OSError):
            return None

    def _require_ready(self) -> None:
        if not self.site_worker_ready:
            raise PlasmaError(
                ErrorCode.INTERFACE_NOT_CONFIGURED,
                "OpenOCD runtime requires the C-3 Site Worker",
            )

    def _unsupported(self, operation: Operation) -> None:
        self._require_ready()
        raise PlasmaError(
            ErrorCode.OPERATION_UNSUPPORTED,
            "the C-3 Site Worker path offers programming (an operations list), "
            "read, not a separate " + operation.value + " Job",
            context={"operation": operation.value},
        )

    def _binding(self, operation: Operation) -> Mapping[str, Any]:
        """The admitted Job Binding of a programming / read Job (never a default)."""
        binding = self._context.admitted_job_binding if self._context is not None else None
        job_range = binding.get("range") if isinstance(binding, Mapping) else None
        if (not isinstance(binding, Mapping) or binding.get("operation") != operation.value
                or not isinstance(job_range, Mapping)
                or type(job_range.get("address")) is not int
                or type(job_range.get("length")) is not int):
            raise PlasmaError(
                ErrorCode.OPERATION_UNSUPPORTED,
                f"C-3 {operation.value} requires an admitted Job Binding",
                context={"operation": operation.value},
            )
        return binding

    def prepare_request(self, request: JobRequest) -> None:
        self._require_ready()
        if request.operation not in self.OPERATIONS:
            self._unsupported(request.operation)
        if self._context is None:
            raise PlasmaError(ErrorCode.INTERFACE_NOT_CONFIGURED, "OPF_RUNTIME_NOT_WIRED")
        if not self._context.matches(request.job_id, request.site_id):
            raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED,
                              "RUNTIME_CONTEXT_JOB_MISMATCH")
        binding = self._binding(request.operation)
        self._prepared_profile = None
        if binding.get("execution_backend") == "neutral-memory":
            if self.opf_memory_executor is None:
                raise PlasmaError(ErrorCode.INTERFACE_NOT_CONFIGURED, "OPF_MEMORY_NOT_WIRED")
            # The SiteManager admitted the exact Resource, Profile and Plan.
            # The neutral executor rechecks them before opening any Site session.
            self._request = request
            self.operation_evidence = None
            return
        if self.opf_flash_preflight is None:
            raise PlasmaError(ErrorCode.INTERFACE_NOT_CONFIGURED, "OPF_RUNTIME_NOT_WIRED")
        try:
            with job_timing.span("prepare_preflight"):
                # U4: the one Active-Set verification of this Job; execution
                # reuses it rather than verifying the same Set a second time.
                self._prepared_profile = self.opf_flash_preflight(
                    active_asset_set=thaw(self._context.active_asset_set), target=request.target,
                    site_id=request.site_id, image_size=request.image_size,
                    job_binding=thaw(self._context.admitted_job_binding),
                    provider=request.metadata.get("provider"), profile=request.metadata.get("profile"),
                    operation=request.operation.value)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            raise PlasmaError(ErrorCode.OPERATION_UNSUPPORTED,
                              "OPF_FLASH_DENIED:" + str(exc)) from exc
        self._request = request
        self.operation_evidence = None

    async def _execute(self, operation: Operation) -> dict[str, Any]:
        self._require_ready()
        request = self._request
        if request is None or request.operation is not operation:
            raise PlasmaError(
                ErrorCode.INTERFACE_NOT_CONFIGURED,
                "OpenOCD operation has no matching prepared Job",
            )
        assert self._site_worker is not None
        if (self._context is None
                or not self._context.matches(request.job_id, request.site_id)):
            raise PlasmaError(ErrorCode.INTERFACE_NOT_CONFIGURED,
                              "OPF_RUNTIME_NOT_WIRED")
        binding = self._binding(operation)
        if binding.get("execution_backend") == "neutral-memory":
            if self.opf_memory_executor is None:
                raise PlasmaError(ErrorCode.INTERFACE_NOT_CONFIGURED, "OPF_MEMORY_NOT_WIRED")
            return dict(await self.opf_memory_executor(
                self._site_worker, active_asset_set=thaw(self._context.active_asset_set),
                job_id=request.job_id, site_id=request.site_id, target=request.target,
                operation=operation.value, image=request.image,
                image_root=self.normalized_image_root,
                job_binding=thaw(binding),
                job_deadline_monotonic=self._context.deadline_monotonic,
                job_timeout_s=request.timeout_s, attempt=self._context.attempt,
                stage_event=self.stage_event,
                fpga_identity_guard=self._context.fpga_identity_guard))
        if self.opf_flash_executor is None:
            raise PlasmaError(ErrorCode.INTERFACE_NOT_CONFIGURED, "OPF_RUNTIME_NOT_WIRED")
        return dict(await self.opf_flash_executor(
            self._site_worker, request=request,
            active_asset_set=thaw(self._context.active_asset_set),
            job_deadline_monotonic=self._context.deadline_monotonic,
            image_root=self.normalized_image_root,
            job_binding=thaw(self._context.admitted_job_binding),
            stage_event=self.stage_event,
            attempt=self._context.attempt,
            pinned_profile=self._prepared_profile,
            fpga_identity_guard=self._context.fpga_identity_guard,
        ))

    async def run_operations(
        self,
        operations: tuple[str, ...],
        image: bytes,
        progress: ProgressCallback | None = None,
    ) -> dict[str, object]:
        """One ``programming`` Job: the Binding's ordered list in one C-3 session."""
        self._require_ready()
        request = self._request
        binding = self._binding(Operation.PROGRAMMING)
        if (request is None or tuple(operations) != tuple(binding.get("operations") or ())
                or image != request.image
                or bool(image) != ("program" in operations or "verify" in operations)):
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT,
                              "OpenOCD programming Job does not match its Job Binding")
        evidence = await self._execute(Operation.PROGRAMMING)
        if progress:
            total = len(image) or binding["range"]["length"]
            await progress(total, total)
        return evidence

    async def erase(self, progress: ProgressCallback | None = None) -> None:
        self._unsupported(Operation.ERASE)

    async def program(
        self,
        image: bytes,
        address: int = 0,
        progress: ProgressCallback | None = None,
    ) -> None:
        self._unsupported(Operation.PROGRAM)

    async def verify(
        self,
        image: bytes,
        address: int = 0,
        progress: ProgressCallback | None = None,
    ) -> None:
        self._unsupported(Operation.VERIFY)

    async def read(
        self,
        address: int,
        length: int,
        progress: ProgressCallback | None = None,
    ) -> bytes:
        self._require_ready()
        job_range = self._binding(Operation.READ)["range"]
        if address != job_range["address"] or length != job_range["length"]:
            raise PlasmaError(ErrorCode.INVALID_ARGUMENT,
                              "OpenOCD read range is not the Job Binding range")
        evidence = await self._execute(Operation.READ)
        data = evidence.pop("data", None)
        if type(data) is not bytes or len(data) != length:
            raise PlasmaError(ErrorCode.INTERFACE_FAILURE,
                              "C-3 read returned no verified data")
        # Read bytes go to the Job output file, never into the Job result.
        self.operation_evidence = evidence
        if progress:
            await progress(length, length)
        return data


    async def safe_shutdown(self) -> None:
        # The context never outlives the Job it was bound for.
        self._request = None
        self._prepared_profile = None
        self._context = None
        self.operation_evidence = None
