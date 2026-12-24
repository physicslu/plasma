"""G1-B: Runtime status reuses the Receipt Index for ACKed Jobs.

An ACKed terminal Job is read from disk at most once; a Job without a valid
Manager ACK is verified on disk at every status and stays reported.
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

    def disk_checks(self):
        return mock.patch.object(OutputManager, "evidence_acknowledged", autospec=True,
                                 side_effect=OutputManager.evidence_acknowledged)

    async def test_acked_resident_jobs_are_read_once_then_served_from_the_index(self) -> None:
        client = await self.start_server()
        jobs = await self.finished_jobs(client, 3)
        for job_id in jobs:
            await self.ack(client, job_id)
        manager = self.server.manager
        with self.disk_checks() as checked:
            first = manager.status()
            second = manager.status()
            third = manager.status()
        reads = [call.args[1] for call in checked.call_args_list]
        self.assertEqual(sorted(reads), sorted(jobs))  # first status only, once each
        for status in (first, second, third):
            self.assertEqual(status["terminal_evidence"], [])
            self.assertEqual(status["terminal_evidence_overflow"], 0)
        self.assertTrue(set(jobs) <= set(manager.output._acked))

    async def test_unacked_evidence_is_verified_on_disk_at_every_status(self) -> None:
        client = await self.start_server()
        pending, acked = await self.finished_jobs(client, 2)
        await self.ack(client, acked)
        manager = self.server.manager
        with self.disk_checks() as checked:
            for _ in range(3):
                status = manager.status()
                self.assertEqual([j["job_id"] for j in status["terminal_evidence"]], [pending])
        reads = [call.args[1] for call in checked.call_args_list]
        self.assertGreaterEqual(reads.count(pending), 3)
        self.assertLessEqual(reads.count(acked), 1)
        self.assertNotIn(pending, manager.output._acked)
        await self.ack(client, pending)  # the ACK becomes visible at the next status
        self.assertEqual(manager.status()["terminal_evidence"], [])

    async def test_a_corrupt_ack_marker_stays_pending_and_unindexed(self) -> None:
        client = await self.start_server()
        (job_id,) = await self.finished_jobs(client, 1)
        output = self.server.manager.output
        (output.job_directory(job_id) / "manager-evidence-ack.json").write_text("{not json")
        for _ in range(2):
            status = self.server.manager.status()
            self.assertEqual([j["job_id"] for j in status["terminal_evidence"]], [job_id])
        self.assertFalse(output.receipt_acknowledged(job_id))
        self.assertNotIn(job_id, output._acked)

    async def test_a_retired_receipt_is_acknowledged_from_the_index(self) -> None:
        client = await self.start_server()
        (job_id,) = await self.finished_jobs(client, 1)
        output = self.server.manager.output
        output.pending_evidence_ids()  # build the index, as status does
        output._live.discard(job_id)  # retirement moves a receipt from live to retired
        output._retired[job_id] = 1
        with mock.patch.object(OutputManager, "evidence_acknowledged", autospec=True,
                               side_effect=AssertionError("retired receipt re-read")):
            self.assertTrue(output.receipt_acknowledged(job_id))
            self.assertEqual(self.server.manager.status()["terminal_evidence"], [])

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
        manager.output.maintain_receipts(admission=True)  # retires the ACKed one only
        self.assertIn(first, manager.output._retired)
        self.assertEqual(shown(), [second])
        await self.ack(client, second)
        self.assertEqual(shown(), [])

    async def test_an_identity_read_scans_no_evidence_and_never_reports_it_as_empty(self) -> None:
        client = await self.start_server()
        resident, evicted = await self.finished_jobs(client, 2)
        manager = self.server.manager
        manager.registry.discard(evicted)
        refuse = mock.Mock(side_effect=AssertionError("evidence scanned"))
        with mock.patch.multiple(OutputManager, receipt_acknowledged=refuse,
                                 pending_evidence_ids=refuse, terminal_receipt=refuse):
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

        def maintain():
            passes.append(1)
            if len(passes) < 3:
                raise OSError(28, "No space left on device")
            recovered.set()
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


class ReceiptIndexLifecycleTests(unittest.TestCase):
    """Absence from the cleanup index never means "not ACKed": it falls back
    to the on-disk check, which alone decides an unindexed Job."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "ppu"
        self.output = self.fresh()

    def fresh(self) -> OutputManager:  # a new instance = a Runtime restart
        return OutputManager(self.root, replay_guard=lambda: True)

    def receipt(self, job_id: str, *, ack: bool = True) -> None:
        state = {"job_id": job_id, "site_id": 1, "operation": "erase", "state": "success",
                 "finished_at": "2026-12-06T00:00:00+00:00", "job_binding": {"ppu_id": "ppu"}}
        self.output.write_state(job_id, state)
        atomic_write_json(self.output.job_directory(job_id) / "result.json", state)
        if ack:
            self.ack(job_id)

    def ack(self, job_id: str, digest: str = "d" * 64) -> str:
        return self.output.acknowledge_evidence("ppu", 1, job_id, verified_outcome="PASS",
                                                safe_off_verified=True, debug_evidence_sha256=digest)

    def no_disk(self):
        return mock.patch.object(OutputManager, "evidence_acknowledged", autospec=True,
                                 side_effect=AssertionError("indexed ACK re-read from disk"))

    def test_before_the_index_exists_the_disk_decides(self) -> None:
        self.receipt("acked")
        self.receipt("pending", ack=False)
        output = self.fresh()
        self.assertIsNone(output._live)
        self.assertTrue(output.receipt_acknowledged("acked"))
        self.assertFalse(output.receipt_acknowledged("pending"))
        self.assertEqual(output.pending_evidence_ids(), ["pending"])
        self.assertIn("acked", output._acked)  # survives the index build
        with self.no_disk():
            self.assertTrue(output.receipt_acknowledged("acked"))

    def test_a_failed_ack_write_stays_pending_and_unindexed(self) -> None:
        self.receipt("job", ack=False)
        with mock.patch("plasma_core.job_logging.atomic_write_json", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.ack("job")
        self.assertFalse(self.output.receipt_acknowledged("job"))
        self.assertNotIn("job", self.output._acked)
        self.assertEqual(self.output.pending_evidence_ids(), ["job"])
        self.assertEqual(self.ack("job"), "ACKNOWLEDGED")  # the retried (lost) ACK lands
        self.assertTrue(self.output.receipt_acknowledged("job"))

    def test_duplicate_ack_is_idempotent_and_a_conflict_is_refused(self) -> None:
        self.receipt("job")
        self.assertTrue(self.output.receipt_acknowledged("job"))
        self.assertEqual(self.ack("job"), "ACKNOWLEDGED")
        with self.assertRaises(ValueError):
            self.ack("job", digest="e" * 64)
        self.assertTrue(self.output.receipt_acknowledged("job"))

    def test_restart_rebuilds_from_disk(self) -> None:
        self.receipt("acked")
        self.receipt("pending", ack=False)
        self.assertTrue(self.output.receipt_acknowledged("acked"))
        output = self.fresh()
        self.assertEqual(output._acked, {})
        self.assertEqual(output.pending_evidence_ids(), ["pending"])
        self.assertTrue(output.receipt_acknowledged("acked"))
        self.assertFalse(output.receipt_acknowledged("pending"))

    def test_retirement_moves_an_ack_to_the_tombstone_index_and_keeps_pending(self) -> None:
        self.receipt("acked")
        self.receipt("pending", ack=False)
        self.output.max_receipts = 2  # admission of one more forces one retirement
        self.output.maintain_receipts(admission=True)
        directory = self.output.job_directory("acked")
        self.assertTrue((directory / "retired-receipt.json").is_file())
        self.assertNotIn("acked", self.output._acked)
        self.assertIn("acked", self.output._retired)
        self.assertTrue((self.output.job_directory("pending") / "result.json").is_file())
        with self.no_disk():
            self.assertTrue(self.output.receipt_acknowledged("acked"))
        self.assertFalse(self.output.receipt_acknowledged("pending"))
        self.assertEqual(self.output.pending_evidence_ids(), ["pending"])

    def test_a_removed_index_entry_falls_back_to_the_disk(self) -> None:
        self.receipt("acked")
        self.assertTrue(self.output.receipt_acknowledged("acked"))
        self.output._acked.pop("acked")
        self.assertTrue(self.output.receipt_acknowledged("acked"))  # re-verified, re-indexed
        self.assertIn("acked", self.output._acked)

    def test_replay_tombstone_without_index_is_read_and_a_corrupt_one_is_not_an_ack(self) -> None:
        for job_id in ("tomb", "bad-tomb"):
            self.receipt(job_id, ack=False)
            directory = self.output.job_directory(job_id)
            ack = {"ppu_id": "ppu", "site_id": 1, "job_id": job_id, "verified_outcome": "PASS",
                   "safe_off_verified": True, "debug_evidence_sha256": "d" * 64}
            atomic_write_json(directory / "retired-receipt.json", {"job_id": job_id, "ack": ack})
        (self.output.job_directory("bad-tomb") / "retired-receipt.json").write_text("{bad")
        output = self.fresh()
        self.assertTrue(output.receipt_acknowledged("tomb"))
        self.assertFalse(output.receipt_acknowledged("bad-tomb"))
        self.assertNotIn("bad-tomb", output._acked)

    def test_corrupt_or_missing_receipt_files_are_never_an_ack(self) -> None:
        self.receipt("no-marker", ack=False)
        self.receipt("bad-state")
        (self.output.job_directory("bad-state") / "job_state.json").write_text("{bad")
        output = self.fresh()
        self.assertFalse(output.receipt_acknowledged("no-marker"))
        self.assertFalse(output.receipt_acknowledged("bad-state"))
        self.assertFalse(output.receipt_acknowledged("never-existed"))
        self.assertEqual(output._acked, {})


if __name__ == "__main__":
    unittest.main()
