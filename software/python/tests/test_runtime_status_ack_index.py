"""Runtime status offers every terminal Job until the Manager acknowledges it.

An acknowledged Job costs no disk access; one without a valid ACK stays
reported, resident or not, across a restart.
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from plasma_core.enums import Operation
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_core.job_logging import OutputManager, atomic_write_json
from plasma_core.models import JobRequest
from plasma_server.server import PlasmaServer
from plasma_server.site_manager import SiteManager

from tests.helpers import make_config, reserved_client
from tests.test_mock_programming_operations import reserved_request


class RuntimeStatusAckIndexTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.server: PlasmaServer | None = None

    async def asyncTearDown(self) -> None:
        if self.server is not None:
            await self.server.close()
        self.temp.cleanup()

    async def start_server(self):
        config = make_config(self.root, enabled_sites=1)
        manager = SiteManager(config)
        self.server = PlasmaServer(config, manager)
        await self.server.start()
        return reserved_client(manager, *self.server.address, response_timeout_s=2.0)

    async def finished_jobs(self, client, count: int) -> list[str]:
        manager, ids = self.server.manager, []
        for _ in range(count):
            request = reserved_request(manager, JobRequest(site_id=1, operation=Operation.ERASE))
            await client.start_many([request])
            await client.wait_for_job(request.job_id, timeout_s=2)
            state_path = manager.output.job_directory(request.job_id) / "job_state.json"
            state = json.loads(state_path.read_text())
            state["job_binding"] = {"ppu_id": self.server.config.ppu.id}
            manager.output.write_state(request.job_id, state)
            # A plain Mock Erase reports no SAFE_OFF; the next Job needs it.
            manager._safe_off_settled.add(request.job_id)
            ids.append(request.job_id)
        return ids

    async def ack(self, client, job_id: str) -> None:
        await client.acknowledge_terminal_evidence(
            self.server.config.ppu.id, 1, job_id, verified_outcome="PASS",
            safe_off_verified=True, debug_evidence_sha256="d" * 64)

    async def test_acknowledged_resident_jobs_cost_no_disk_access(self) -> None:
        client = await self.start_server()
        jobs = await self.finished_jobs(client, 3)
        for job_id in jobs:
            await self.ack(client, job_id)
        manager = self.server.manager
        refuse = mock.Mock(side_effect=AssertionError("Receipt read"))
        with mock.patch.multiple(OutputManager, terminal_receipt=refuse, has_record=refuse):
            for _ in range(3):
                status = manager.status()
                self.assertEqual(status["terminal_evidence"], [])
                self.assertEqual(status["terminal_evidence_overflow"], 0)

    async def test_a_refused_ack_or_an_ack_file_alone_changes_nothing(self) -> None:
        client = await self.start_server()
        pending, acked = await self.finished_jobs(client, 2)
        await self.ack(client, acked)
        manager = self.server.manager
        shown = lambda: [j["job_id"] for j in manager.status()["terminal_evidence"]]
        with self.assertRaises(PlasmaError):
            await client.acknowledge_terminal_evidence(
                self.server.config.ppu.id, 2, pending, verified_outcome="PASS",
                safe_off_verified=True, debug_evidence_sha256="d" * 64)
        marker = manager.output.job_directory(pending) / "manager-evidence-ack.json"
        for content in ("{not json", json.dumps({"job_id": pending})):
            marker.write_text(content)
            manager.output.maintain_receipts()
            self.assertEqual(shown(), [pending])
        await self.ack(client, pending)
        self.assertEqual(shown(), [])

    async def test_evicted_pending_evidence_stays_reported_and_evicted_acked_does_not(self) -> None:
        client = await self.start_server()
        pending, acked = await self.finished_jobs(client, 2)
        await self.ack(client, acked)
        manager = self.server.manager
        for job_id in (pending, acked):
            manager.registry.discard(job_id)
        for _ in range(2):
            self.assertEqual([j["job_id"] for j in manager.status()["terminal_evidence"]], [pending])

    async def test_status_interleaved_with_ack_and_retirement_stays_consistent(self) -> None:
        # Status, ACK frames and receipt retention all run on the Runtime event
        # loop; each step below is one of them, in an order the loop allows.
        client = await self.start_server()
        first, second = await self.finished_jobs(client, 2)
        manager = self.server.manager
        shown = lambda: sorted(j["job_id"] for j in manager.status()["terminal_evidence"])
        self.assertEqual(shown(), sorted([first, second]))
        await self.ack(client, first)
        self.assertEqual(shown(), [second])
        manager.output.max_receipts = 2
        manager.output.maintain_receipts(admission=True)
        self.assertEqual(shown(), [second])
        await self.ack(client, second)
        self.assertEqual(shown(), [])

    async def test_an_identity_read_scans_no_evidence_and_never_reports_it_as_empty(self) -> None:
        client = await self.start_server()
        resident, evicted = await self.finished_jobs(client, 2)
        manager = self.server.manager
        manager.registry.discard(evicted)
        refuse = mock.Mock(side_effect=AssertionError("evidence scanned"))
        with mock.patch.multiple(OutputManager, pending_evidence_ids=refuse,
                                 terminal_receipt=refuse):
            local = manager.status(resolve_resources=False)
            wire = await client.status(resolve_resources=False)
        self.assertIsNone(local["terminal_evidence"])
        self.assertIsNone(local["terminal_evidence_overflow"])
        self.assertNotIn("terminal_evidence", wire)
        self.assertEqual(wire["ppu"]["ppu_id"], self.server.config.ppu.id)
        self.assertEqual(sorted(j["job_id"] for j in manager.status()["terminal_evidence"]),
                         sorted([resident, evicted]))

    async def test_receipt_maintenance_survives_a_disk_that_also_refuses_the_log(self) -> None:
        await self.start_server()
        manager, passes, recovered = self.server.manager, [], asyncio.Event()
        loop = asyncio.get_running_loop()  # the pass itself runs in a thread

        def maintain():
            passes.append(1)
            if len(passes) < 3:
                raise OSError(28, "No space left on device")
            loop.call_soon_threadsafe(recovered.set)
        settings = mock.Mock(**{"server.receipt_maintenance_interval_s": 0})
        log = mock.Mock(side_effect=PlasmaError(ErrorCode.OUTPUT_WRITE_FAILED, "log refused"))
        with mock.patch.object(manager, "config", settings), \
                mock.patch.object(OutputManager, "maintain_receipts", lambda _self: maintain()), \
                mock.patch.object(type(manager.server_log), "event", log):
            task = asyncio.create_task(manager._maintain_receipts())
            try:
                await asyncio.wait_for(recovered.wait(), 5)
                self.assertFalse(task.done())
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(log.call_count, 2)  # each failure is still offered to the log

    async def test_acked_jobs_do_not_consume_the_bounded_evidence_page(self) -> None:
        client = await self.start_server()
        jobs = await self.finished_jobs(client, 20)
        for job_id in jobs[:10]:
            await self.ack(client, job_id)
        status = self.server.manager.status()
        self.assertEqual(sorted(j["job_id"] for j in status["terminal_evidence"]), sorted(jobs[10:]))
        self.assertEqual(status["terminal_evidence_overflow"], 0)
        for job_id in jobs[10:]:
            await self.ack(client, job_id)
        self.assertEqual(self.server.manager.status()["terminal_evidence"], [])


class ReceiptLifecycleTests(unittest.TestCase):
    """Only a completed ACK ends a Receipt; the disk decides after a restart."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "ppu"
        self.output = OutputManager(self.root)

    def receipt(self, job_id: str) -> None:
        state = {"job_id": job_id, "site_id": 1, "operation": "erase", "state": "success",
                 "job_binding": {"ppu_id": "ppu"}}
        self.output.write_state(job_id, state)
        atomic_write_json(self.output.job_directory(job_id) / "result.json", state)

    def ack(self, job_id: str) -> str:
        return self.output.acknowledge_evidence("ppu", 1, job_id, verified_outcome="PASS",
                                                safe_off_verified=True, debug_evidence_sha256="d" * 64)

    def test_restart_offers_exactly_the_unacknowledged(self) -> None:
        for job_id in ("acked", "pending"):
            self.receipt(job_id)
        self.ack("acked")
        self.assertEqual(self.output.pending_evidence_ids(), ["pending"])
        self.output = OutputManager(self.root)
        self.assertEqual(self.output.pending_evidence_ids(), ["pending"])
        self.assertEqual(self.ack("acked"), "EXPIRED")
        self.assertEqual(self.ack("pending"), "ACKNOWLEDGED")
        self.assertEqual(OutputManager(self.root).pending_evidence_ids(), [])

    def test_a_failed_ack_stays_pending_and_the_repeated_one_lands(self) -> None:
        self.receipt("job")
        with mock.patch("os.rename", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.ack("job")
        self.assertEqual(self.output.pending_evidence_ids(), ["job"])
        self.assertEqual(self.output.terminal_receipt("job")["state"], "success")
        self.assertEqual(self.ack("job"), "ACKNOWLEDGED")

    def test_corrupt_or_missing_receipt_files_are_never_acknowledged(self) -> None:
        for job_id in ("bad-state", "no-result"):
            self.receipt(job_id)
        (self.root / "bad-state" / "job_state.json").write_text("{bad")
        (self.root / "no-result" / "result.json").unlink()
        for job_id in ("bad-state", "no-result"):
            with self.assertRaises((OSError, ValueError)):
                self.ack(job_id)
            self.assertTrue(self.output.has_record(job_id))


if __name__ == "__main__":
    unittest.main()
