from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import tempfile
import time
import unittest
from pathlib import Path

from plasma_client.client import PlasmaClient
from plasma_core.enums import JobState, Operation
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_core.models import JobRequest
from plasma_core.protocol import PROTOCOL_VERSION, Frame, encode_frame
from plasma_server.server import PlasmaServer
from plasma_server.site_manager import SiteManager

from tests.helpers import cid, make_config, reserved_client
from tests.test_mock_programming_operations import reserved_request


class ClientServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)
        self.server: PlasmaServer | None = None

    async def asyncTearDown(self) -> None:
        if self.server:
            await self.server.close()

    async def start_server(self, **options: object) -> PlasmaClient:
        config = make_config(self.root, **options)
        manager = SiteManager(config)
        self.server = PlasmaServer(config, manager)
        await self.server.start()
        return reserved_client(manager, *self.server.address, response_timeout_s=2.0)

    async def test_status_lists_enabled_and_disabled_sites(self) -> None:
        client = await self.start_server(enabled_sites=2)
        response = await client.status()
        self.assertTrue(response["ok"])
        self.assertEqual(response["protocol_version"], PROTOCOL_VERSION)
        self.assertEqual(len(response["sites"]), 8)
        self.assertEqual([item["site_id"] for item in response["sites"] if item["enabled"]], [1, 2])

    async def test_slow_windows_mock_status_reports_resource_stage_without_changing_verdict(self):
        client = await self.start_server(enabled_sites=2)
        self.server.manager._observe_mock_status = True

        def unavailable_resource():
            time.sleep(0.26)
            raise RuntimeError("unavailable test fixture")

        self.server.manager._active_resource_resolver = unavailable_resource
        with contextlib.redirect_stdout(io.StringIO()) as output:
            response = await client.status()
        self.assertEqual(response["ppu"]["active_resources"], {"state": "UNAVAILABLE"})
        line = next(line for line in output.getvalue().splitlines()
                    if line.startswith("windows_mock_runtime_slow_status "))
        sample = json.loads(line.split(" ", 1)[1])
        self.assertGreaterEqual(sample["resources_ms"], 250)
        self.assertGreaterEqual(sample["evidence_ms"], 0)
        self.assertGreaterEqual(sample["summary_ms"], 0)

    async def test_program_end_to_end_uses_image_fields(self) -> None:
        client = await self.start_server(enabled_sites=2)
        image = b"network-image"
        response = await client.program(1, image, image_name="network.bin")
        result = response["result"]
        self.assertEqual(result["site_id"], 1)
        self.assertEqual(result["state"], "success")
        self.assertEqual(result["image_name"], "network.bin")
        self.assertEqual(result["image_sha256"], hashlib.sha256(image).hexdigest())
        self.assertEqual(result["image_size"], len(image))

    async def test_two_network_jobs_are_isolated_and_parallel(self) -> None:
        client = await self.start_server(
            enabled_sites=2,
            max_concurrent_jobs=2,
            site_options={
                1: {
                    "mock": {
                        "failures": {"program": 1},
                        "failure_recoverable": False,
                        "default_delay_s": 0.01,
                    }
                },
                2: {"mock": {"default_delay_s": 0.01}},
            },
        )
        first, second = await asyncio.gather(
            client.program(1, b"A" * 16),
            client.program(2, b"B" * 16),
        )
        self.assertEqual(first["result"]["state"], "failed")
        self.assertEqual(first["result"]["error"]["error_code"], ErrorCode.PROGRAM_FAILED.value)
        self.assertEqual(second["result"]["state"], "success")

    async def test_ppu_command_partially_admits_independent_sites(self) -> None:
        client = await self.start_server(enabled_sites=2, max_concurrent_jobs=2)
        first = reserved_request(self.server.manager, JobRequest(site_id=1, operation=Operation.ERASE))
        disabled = reserved_request(self.server.manager, JobRequest(site_id=8, operation=Operation.ERASE))

        response = await client.start_many([first, disabled])

        self.assertEqual([row["site_id"] for row in response["admissions"]], [1, 8])
        self.assertEqual([row["accepted"] for row in response["admissions"]], [True, False], response)
        self.assertEqual(response["admissions"][0]["job_id"], first.job_id)
        self.assertEqual(response["admissions"][1]["job_id"], disabled.job_id)
        self.assertEqual(response["admissions"][1]["error"]["error_code"],
                         ErrorCode.SITE_DISABLED.value)
        self.assertTrue(response["admissions"][1]["not_enqueued"])
        self.assertNotIn(disabled.job_id, self.server.manager.registry._jobs)
        self.assertFalse(any(item.parent.name == disabled.job_id for item in
                             self.server.manager.output.root.rglob("job_state.json")))
        result = await client.wait_for_job(first.job_id, poll_interval_s=0.01, timeout_s=2)
        self.assertEqual(result["result"]["state"], "success")

    async def test_ppu_command_all_rejected_before_worker_queue(self) -> None:
        client = await self.start_server(enabled_sites=1)
        jobs = [JobRequest(site_id=site, operation=Operation.ERASE) for site in (7, 8)]
        response = await client.start_many(jobs)
        self.assertEqual([row["accepted"] for row in response["admissions"]], [False, False])
        self.assertTrue(all(row["not_enqueued"] for row in response["admissions"]))
        self.assertFalse(any(job.job_id in self.server.manager.registry._jobs for job in jobs))

    async def test_runtime_exception_after_first_admission_keeps_accepted_job(self) -> None:
        client = await self.start_server(enabled_sites=2, max_concurrent_jobs=2)
        first, second = [reserved_request(self.server.manager,
                         JobRequest(site_id=site, operation=Operation.ERASE)) for site in (1, 2)]
        dispatch = self.server._dispatch
        calls = 0

        async def fail_after_first(frame, peer, **shared):
            nonlocal calls
            if frame.metadata.get("operation") == "jobs":
                return await dispatch(frame, peer)
            calls += 1
            if calls == 2:
                raise RuntimeError("fault after first Runtime admission")
            return await dispatch(frame, peer, **shared)

        self.server._dispatch = fail_after_first
        with self.assertRaises(PlasmaError):
            await client.start_many([first, second])
        self.assertIn(first.job_id, self.server.manager.registry._jobs)
        self.assertNotIn(second.job_id, self.server.manager.registry._jobs)
        result = await client.wait_for_job(first.job_id, timeout_s=2)
        self.assertEqual(result["result"]["state"], "success")

    async def test_post_enqueue_error_is_reported_as_accepted(self) -> None:
        client = await self.start_server(enabled_sites=1)
        job = reserved_request(self.server.manager,
                               JobRequest(site_id=1, operation=Operation.ERASE))
        dispatch = self.server._dispatch

        async def fail_after_enqueue(frame, peer, **shared):
            result = await dispatch(frame, peer, **shared)
            if frame.metadata.get("operation") == "erase":
                raise PlasmaError(ErrorCode.INTERNAL_ERROR, "injected after enqueue")
            return result

        self.server._dispatch = fail_after_enqueue
        response = await client.start_many([job])
        self.assertTrue(response["admissions"][0]["accepted"])
        self.assertIn(job.job_id, self.server.manager.registry._jobs)
        result = await client.wait_for_job(job.job_id, timeout_s=2)
        self.assertEqual(result["result"]["state"], "success")

    async def test_ppu_command_rejects_duplicate_sites_before_enqueue(self) -> None:
        client = await self.start_server(enabled_sites=2)
        first = JobRequest(site_id=1, operation=Operation.ERASE)
        second = JobRequest(site_id=1, operation=Operation.ERASE)
        with self.assertRaises(PlasmaError) as caught:
            await client.start_many([first, second])
        self.assertEqual(caught.exception.code, ErrorCode.INVALID_ARGUMENT)
        with self.assertRaises(PlasmaError) as missing:
            await client.status(job_id=first.job_id)
        self.assertEqual(missing.exception.code, ErrorCode.JOB_NOT_FOUND)

    async def test_ppu_command_shares_one_image_and_keeps_site_jobs_independent(self) -> None:
        client = await self.start_server(enabled_sites=2, max_concurrent_jobs=2)
        image = b"one-ppu-image"
        jobs = [reserved_request(self.server.manager,
                                 JobRequest(site_id=site, operation=Operation.PROGRAM,
                                            image=image)) for site in (1, 2)]

        response = await client.start_many(jobs)

        self.assertTrue(all(row["accepted"] for row in response["admissions"]), response)
        self.assertEqual([row["job_id"] for row in response["admissions"]],
                         [job.job_id for job in jobs])
        results = await asyncio.gather(*(client.wait_for_job(job.job_id, timeout_s=2)
                                         for job in jobs))
        self.assertEqual([item["result"]["state"] for item in results],
                         ["success", "success"])

    async def test_terminal_evidence_survives_next_job_on_same_site(self) -> None:
        client = await self.start_server(enabled_sites=1)
        first = reserved_request(self.server.manager,
                                 JobRequest(site_id=1, operation=Operation.ERASE))
        await client.start_many([first])
        await client.wait_for_job(first.job_id, timeout_s=2)
        second = reserved_request(self.server.manager,
                                  JobRequest(site_id=1, operation=Operation.ERASE))
        await client.start_many([second])
        status = await client.status()
        evidence = {item["job_id"]: item for item in status["terminal_evidence"]}
        self.assertIn(first.job_id, evidence)
        self.assertEqual(evidence[first.job_id]["state"], "success")
        self.assertEqual(evidence[first.job_id]["site_id"], 1)
        self.assertIn("stage_states", evidence[first.job_id])
        self.assertIn("progress_percent", evidence[first.job_id])
        self.assertNotIn("stage_events", evidence[first.job_id])

    async def test_pending_evidence_survives_eviction_restart_and_idempotent_ack(self):
        import json
        client = await self.start_server(enabled_sites=1)
        request = reserved_request(self.server.manager,
                                   JobRequest(site_id=1, operation=Operation.ERASE))
        await client.start_many([request])
        await client.wait_for_job(request.job_id, timeout_s=2)
        output = self.server.manager.output
        path = output.job_directory(request.job_id) / "job_state.json"
        state = json.loads(path.read_text())
        state["job_binding"] = {"ppu_id": self.server.config.ppu.id}
        output.write_state(request.job_id, state)
        self.server.manager.registry.discard(request.job_id)
        status = await client.status()
        self.assertIn(request.job_id, [j["job_id"] for j in status["terminal_evidence"]])
        with self.assertRaises(ValueError):
            output.acknowledge_evidence("wrong-ppu", 1, request.job_id,
                verified_outcome="PASS", safe_off_verified=True, debug_evidence_sha256="d" * 64)
        self.assertEqual(output.pending_evidence_ids(), [request.job_id])
        await self.server.close()
        self.server = None
        client = await self.start_server(enabled_sites=1)
        output = self.server.manager.output
        self.assertIn(request.job_id, [j["job_id"] for j in
                                      (await client.status())["terminal_evidence"]])
        for _ in range(2):
            await client.acknowledge_terminal_evidence(self.server.config.ppu.id, 1, request.job_id,
                verified_outcome="PASS", safe_off_verified=True, debug_evidence_sha256="d" * 64)
        self.assertNotIn(request.job_id, [j["job_id"] for j in
                                         (await client.status())["terminal_evidence"]])
        self.assertFalse((output.root / request.job_id).exists())
        await self.server.close()
        self.server = None
        client = await self.start_server(enabled_sites=1)
        self.assertNotIn(request.job_id, [j["job_id"] for j in
                                         (await client.status())["terminal_evidence"]])

    async def test_pending_disk_evidence_pages_until_ack_without_receipt_deletion(self):
        import json
        client = await self.start_server(enabled_sites=1)
        output = self.server.manager.output
        ppu_id = self.server.config.ppu.id
        expected = {f"pending-{number}" for number in range(40)}
        for job_id in expected:
            state = {"job_id": job_id, "site_id": 1, "operation": "erase",
                     "state": "failed", "job_binding": {"ppu_id": ppu_id}}
            output.write_state(job_id, state)
            (output.job_directory(job_id) / "result.json").write_text(json.dumps({
                "job_id": job_id, "site_id": 1, "operation": "erase", "state": "failed"}))
        seen = set()
        for _ in range(3):
            sample = self.server.manager.status()
            page = sample["terminal_evidence"]
            self.assertLessEqual(len(page), 16)
            self.assertEqual(sample["terminal_evidence_overflow"], len(expected - seen) - len(page))
            self.assertFalse(seen.intersection(j["job_id"] for j in page))
            for job in page:
                await client.acknowledge_terminal_evidence(ppu_id, 1, job["job_id"],
                    verified_outcome="FAIL", safe_off_verified=True, debug_evidence_sha256="d" * 64)
                seen.add(job["job_id"])
        self.assertEqual(seen, expected)
        self.assertEqual((await client.status())["terminal_evidence"], [])
        self.assertEqual(len(list(output.root.glob("*/result.json"))), 40)

    async def test_ppu_receipt_backpressure_refuses_before_enqueue(self):
        client = await self.start_server(enabled_sites=1)
        self.server.manager.output.max_receipts = 1
        first = reserved_request(self.server.manager,
                                 JobRequest(site_id=1, operation=Operation.ERASE))
        await client.start_many([first])
        await client.wait_for_job(first.job_id, timeout_s=2)
        second = reserved_request(self.server.manager,
                                  JobRequest(site_id=1, operation=Operation.ERASE))
        response = await client.start_many([second])
        admission = response["admissions"][0]
        self.assertFalse(admission["accepted"])
        self.assertTrue(admission["not_enqueued"])
        self.assertTrue(admission["error"]["context"]["receipt_backpressure"])
        self.assertFalse(self.server.manager.output.job_directory(second.job_id).exists())
        self.assertEqual(len(self.server.manager.registry.all()), 1)

    async def test_non_canonical_job_id_is_never_enqueued(self):
        client = await self.start_server(enabled_sites=1)
        for job_id in ("job-1", "0" * 32, "job-20261340-000000-0123abcd",
                       "job-20261206-000000-0123ABCD", "job-٢٠٢٦١٢٠٦-000000-0123abcd"):
            request = reserved_request(self.server.manager, JobRequest(
                site_id=1, operation=Operation.ERASE, job_id=job_id)) if job_id.isascii() else None
            if request is None:
                with self.assertRaises(PlasmaError):
                    JobRequest(site_id=1, operation=Operation.ERASE, job_id=job_id)
                continue
            admission = (await client.start_many([request]))["admissions"][0]
            self.assertFalse(admission["accepted"])
            self.assertTrue(admission["not_enqueued"])
            self.assertEqual(admission["error"]["error_code"], ErrorCode.INVALID_ARGUMENT.value)
            self.assertEqual(admission["error"]["context"]["job_id_admission"], "NON_CANONICAL")
            self.assertFalse(self.server.manager.output.job_directory(job_id).exists())
        self.assertEqual(self.server.manager.registry.all(), [])

    async def test_an_acknowledged_job_is_refused_before_and_after_restart(self):
        import json
        client = await self.start_server(enabled_sites=1)
        request = reserved_request(self.server.manager,
                                   JobRequest(site_id=1, operation=Operation.ERASE))
        await client.start_many([request])
        await client.wait_for_job(request.job_id, timeout_s=2)
        output = self.server.manager.output
        path = output.job_directory(request.job_id) / "job_state.json"
        state = json.loads(path.read_text())
        state["job_binding"] = {"ppu_id": self.server.config.ppu.id}
        output.write_state(request.job_id, state)
        await client.acknowledge_terminal_evidence(self.server.config.ppu.id, 1, request.job_id,
            verified_outcome="PASS", safe_off_verified=True, debug_evidence_sha256="d" * 64)
        self.assertFalse((output.root / request.job_id).exists())
        self.server.manager.registry.discard(request.job_id)
        refusal = (await client.start_many([request]))["admissions"][0]
        self.assertFalse(refusal["accepted"])
        self.assertEqual(refusal["error"]["error_code"], ErrorCode.DUPLICATE_JOB.value)
        await self.server.close()
        self.server = None
        # The same bytes again: their token died with the earlier Runtime.
        config = make_config(self.root, enabled_sites=1)
        self.server = PlasmaServer(config, SiteManager(config))
        await self.server.start()
        raw = PlasmaClient(*self.server.address, response_timeout_s=2.0)
        refusal = (await raw.start_many([request]))["admissions"][0]
        self.assertFalse(refusal["accepted"])
        self.assertEqual(refusal["error"]["error_code"], ErrorCode.PPU_BUSY.value)
        self.assertEqual(self.server.manager.registry.all(), [])

    async def test_ppu_restart_refuses_persisted_duplicate_job_id(self) -> None:
        client = await self.start_server(enabled_sites=1)
        first = reserved_request(self.server.manager,
                                 JobRequest(site_id=1, operation=Operation.ERASE))
        await client.start_many([first])
        await client.wait_for_job(first.job_id, timeout_s=2)
        await self.server.close()
        self.server = None

        restarted = await self.start_server(enabled_sites=1)
        repeated = JobRequest(site_id=1, operation=Operation.ERASE,
                              job_id=first.job_id)
        response = await restarted.start_many([repeated])

        self.assertFalse(response["admissions"][0]["accepted"])
        self.assertEqual(response["admissions"][0]["error"]["error_code"],
                         ErrorCode.DUPLICATE_JOB.value)

    async def test_disabled_site_returns_structured_remote_error(self) -> None:
        client = await self.start_server(enabled_sites=2)
        with self.assertRaises(PlasmaError) as caught:
            await client.erase(8)
        self.assertEqual(caught.exception.code, ErrorCode.SITE_DISABLED)

    async def test_bad_image_checksum_is_rejected_before_job_creation(self) -> None:
        client = await self.start_server(enabled_sites=1)
        with self.assertRaises(PlasmaError) as caught:
            await client.send(
                Frame(
                    metadata={
                        "protocol_version": PROTOCOL_VERSION,
                        "operation": "program",
                        "site_id": 1,
                        "image_size": 4,
                        "image_sha256": "0" * 64,
                    },
                    binary=b"data",
                )
            )
        self.assertEqual(caught.exception.code, ErrorCode.PROTOCOL_CHECKSUM_MISMATCH)

    async def test_invalid_retry_number_is_invalid_argument(self) -> None:
        client = await self.start_server(enabled_sites=1)
        with self.assertRaises(PlasmaError) as caught:
            await client.send(
                Frame(
                    metadata={
                        "protocol_version": PROTOCOL_VERSION,
                        "operation": "erase",
                        "site_id": 1,
                        "timeout_s": "not-a-number",
                    }
                )
            )
        self.assertEqual(caught.exception.code, ErrorCode.INVALID_ARGUMENT)

    async def test_site_id_requires_json_integer_without_coercion(self) -> None:
        client = await self.start_server(enabled_sites=1)
        for value in (True, 1.0, 1.5, "1"):
            with self.subTest(site_id=value):
                with self.assertRaises(PlasmaError) as caught:
                    await client.send(
                        Frame(
                            metadata={
                                "protocol_version": PROTOCOL_VERSION,
                                "operation": "erase",
                                "site_id": value,
                            }
                        )
                    )
                self.assertEqual(caught.exception.code, ErrorCode.INVALID_ARGUMENT)

    async def test_wait_for_completion_must_be_boolean(self) -> None:
        client = await self.start_server(enabled_sites=1)
        with self.assertRaises(PlasmaError) as caught:
            await client.send(
                Frame(
                    metadata={
                        "protocol_version": PROTOCOL_VERSION,
                        "operation": "erase",
                        "site_id": 1,
                        "wait_for_completion": "false",
                    }
                )
            )
        self.assertEqual(caught.exception.code, ErrorCode.INVALID_ARGUMENT)

    def test_retired_protocol_versions_are_not_supported(self) -> None:
        for version in ("3.1", "3.2"):
            with self.subTest(version=version):
                with self.assertRaises(ValueError):
                    PlasmaClient(protocol_version=version)
                with self.assertRaises(PlasmaError) as caught:
                    encode_frame(Frame(metadata={"protocol_version": version, "operation": "status"}))
                self.assertEqual(caught.exception.code, ErrorCode.PROTOCOL_VERSION_UNSUPPORTED)

    async def test_server_survives_truncated_connection(self) -> None:
        client = await self.start_server(enabled_sites=1)
        assert self.server is not None
        _reader, writer = await asyncio.open_connection(*self.server.address)
        writer.write(b"PLAS")
        await writer.drain()
        writer.close()
        with contextlib.suppress(ConnectionError):
            await writer.wait_closed()
        await asyncio.sleep(0.02)
        response = await client.status()
        self.assertTrue(response["ok"])

    async def test_cancel_through_second_connection(self) -> None:
        client = await self.start_server(
            enabled_sites=1,
            site_options={1: {"mock": {"default_delay_s": 0.2}}},
        )
        assert self.server is not None
        request = JobRequest(
            site_id=1,
            operation=Operation.ERASE,
            job_id=cid("network-cancel-job"),
        )
        submission = asyncio.create_task(client.submit(request))
        for _ in range(100):
            try:
                runtime = self.server.manager.registry.get(request.job_id)
            except PlasmaError:
                await asyncio.sleep(0.002)
                continue
            if runtime.state is JobState.RUNNING:
                break
            await asyncio.sleep(0.002)
        cancel_response = await client.cancel(request.job_id)
        completed = await submission
        self.assertTrue(cancel_response["accepted"])
        self.assertEqual(completed["result"]["state"], "cancelled")

    async def test_job_status_by_id(self) -> None:
        client = await self.start_server(enabled_sites=1)
        request = JobRequest(site_id=1, operation=Operation.ERASE, job_id=cid("status-job"))
        await client.submit(request)
        response = await client.status(job_id=cid("status-job"))
        self.assertEqual(response["job"]["job_id"], cid("status-job"))
        self.assertEqual(response["job"]["site_id"], 1)
        self.assertEqual(response["job"]["state"], "success")

    async def test_connection_failure_is_classified(self) -> None:
        client = await self.start_server(enabled_sites=1)
        host, port = client.host, client.port
        assert self.server is not None
        await self.server.close()
        self.server = None
        disconnected = PlasmaClient(host, port, connect_timeout_s=0.1)
        with self.assertRaises(PlasmaError) as caught:
            await disconnected.status()
        self.assertEqual(caught.exception.code, ErrorCode.CONNECTION_FAILED)


class OutcomeRetentionTests(unittest.TestCase):
    """What the PPU keeps after a Job, and for how long."""

    def setUp(self):
        import datetime
        from plasma_core.job_logging import OutputManager
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.output = OutputManager(Path(self.temporary.name) / "ppu")
        self.now = datetime.datetime(2026, 12, 6, tzinfo=datetime.timezone.utc).timestamp()

    ACK = {"safe_off_verified": True, "debug_evidence_sha256": "d" * 64}

    def receipt(self, job_id, state="success", age=0, ack=True, events=False):
        """A finished Job; its directory is ``age`` days old when acknowledged."""
        import os
        from plasma_core.job_logging import JobEventLogger, atomic_write_json
        metadata = {"job_id": job_id, "site_id": 1, "operation": "programming",
                    "state": state, "job_binding": {"ppu_id": "ppu"}}
        self.output.write_state(job_id, metadata)
        directory = self.output.root / job_id
        atomic_write_json(directory / "result.json", {**metadata, "details": {"debug": "x" * 4096}})
        if events:
            JobEventLogger(directory, 1, job_id).event("job_started")
        os.utime(directory, (self.now - age * 86400,) * 2)
        if ack:
            self.assertEqual(self.ack(job_id, "PASS" if state == "success" else "FAIL"), "ACKNOWLEDGED")
        return directory

    def ack(self, job_id, outcome="PASS", **change):
        return self.output.acknowledge_evidence("ppu", 1, job_id, verified_outcome=outcome,
                                                **{**self.ACK, **change})

    def kept(self, job_id):
        return self.output.root / (".diag-" + job_id)

    def names(self):
        return sorted(p.name for p in self.output.root.iterdir())

    def test_outcome_ttls_and_protected_receipts(self):
        self.receipt("pass")
        for state in ("failed", "timeout", "aborted"):
            self.receipt(state + "-old", state, age=31)
            self.receipt(state + "-young", state, age=29)
        for job, state in (("unacknowledged", "success"), ("active", "running"), ("unknown", "failed")):
            self.receipt(job, state, age=60, ack=False)
        for outcome, change in (("FAIL", {"debug_evidence_sha256": ""}), ("OUTCOME_UNKNOWN", {}),
                                *(("FAIL", {"safe_off_verified": value}) for value in (None, 0, 1, "false"))):
            with self.assertRaises(ValueError):
                self.ack("unknown", outcome, **change)
        with self.assertRaises(ValueError):  # a PASS needs the proof
            self.ack("unacknowledged", "PASS", safe_off_verified=False)
        with self.assertRaises(ValueError):  # and a Job that has ended
            self.ack("active", "FAIL", safe_off_verified=False)
        self.assertEqual(self.output.maintain_receipts(now=self.now)["retired"], 3)
        self.assertEqual(self.names(), sorted(["unacknowledged", "active", "unknown"] + [
            f".diag-{state}-young" for state in ("failed", "timeout", "aborted")]))
        # No clock reading, however wrong, deletes evidence without an ACK.
        for years in (-5, 5):
            self.output.maintain_receipts(now=self.now + years * 365 * 86400)
        self.assertLessEqual({"unacknowledged", "active", "unknown"}, set(self.names()))

    def test_repeated_unproven_fails_never_become_open_receipts_again(self):
        """#1987: the ACK hands the evidence over; what stays is a bounded diagnostic."""
        import os
        from plasma_core.job_logging import OutputManager
        from unittest.mock import patch
        old = [self.receipt(f"old-{index}", "failed", age=60, ack=False) for index in range(3)]
        before = [(path / "result.json").read_bytes() for path in old]
        self.output.max_receipts = 30
        for index in range(60):
            job = f"fault-{index:03d}"
            self.receipt(job, "failed" if index % 2 else "error", ack=False, events=True)
            outcome = "FAIL" if index % 3 else "BLOCKED"
            self.assertEqual(self.ack(job, outcome, safe_off_verified=False), "ACKNOWLEDGED")
            self.assertEqual(self.ack(job, outcome, safe_off_verified=False), "EXPIRED")
            self.assertTrue((self.kept(job) / "events.jsonl").is_file())
            self.output.maintain_receipts(admission=True, now=self.now)
        for output in (self.output, OutputManager(self.output.root, max_receipts=30)):  # and after a restart
            output.maintain_receipts(now=self.now)
            looked, real = [], os.scandir
            with patch.object(os, "scandir", lambda path=".": looked.append(Path(path).name) or real(path)):
                use = output.measure_receipts()
            self.assertEqual(use.names, {"old-0", "old-1", "old-2"})
            self.assertLessEqual(len(use.names) + use.diagnostics, 30)
            self.assertEqual(set(looked), use.names)  # no look at any diagnostic
        self.assertEqual([(path / "result.json").read_bytes() for path in old], before)

    def test_job_events_leave_with_a_confirmed_pass_and_stay_with_a_fail(self):
        import os
        from unittest.mock import patch
        self.receipt("pass", events=True)
        self.receipt("fail", "failed", events=True)
        self.receipt("pass-not-confirmed", ack=False)
        self.ack("pass-not-confirmed", "FAIL")
        with patch.dict(os.environ, {"PLASMA_M0_TIMING": "1"}):
            self.receipt("pass-diagnosed", events=True)
        self.assertEqual(self.names(), [".diag-fail", ".diag-pass-diagnosed", ".diag-pass-not-confirmed"])
        for job in ("fail", "pass-diagnosed"):
            self.assertTrue((self.kept(job) / "events.jsonl").is_file())
        # The trail counts against the capacity.
        before = self.output.maintain_receipts(now=self.now)["storage_bytes"]
        self.receipt("open", ack=False)
        without = self.output.maintain_receipts(now=self.now)["storage_bytes"]
        (self.output.root / "open" / "events.jsonl").write_text("y" * 4096)
        self.assertGreater(without, before + 4096)
        self.assertGreaterEqual(self.output.maintain_receipts(now=self.now)["storage_bytes"], without + 4096)

    def test_pressure_gives_up_the_oldest_diagnostics_first(self):
        self.output.max_receipts = 2
        for job, age in (("newer", 1), ("oldest", 20), ("middle", 3)):
            self.receipt(job, "failed", age=age)
        self.assertEqual(self.output.maintain_receipts(admission=True, now=self.now)["retired"], 2)
        self.assertEqual(self.names(), [".diag-newer"])

    def test_storage_pressure_and_backpressure_account_the_real_bytes(self):
        from plasma_core.job_logging import OutputManager
        self.receipt("confirmed", "failed", age=1)
        self.receipt("pending", ack=False)
        used = self.output.maintain_receipts(now=self.now)["storage_bytes"]
        self.output.max_storage_bytes = used - 1024
        result = self.output.maintain_receipts(admission=True, now=self.now)
        self.assertEqual(result["retired"], 1)
        self.assertLess(result["storage_bytes"], used - 4096)
        recount = OutputManager(self.output.root).maintain_receipts(now=self.now)["storage_bytes"]
        self.assertLessEqual(abs(recount - result["storage_bytes"]), 4096)  # the root entry itself
        with self.assertRaises(PlasmaError) as caught:
            self.output.maintain_receipts(admission=True, required_bytes=used, now=self.now)
        self.assertEqual(caught.exception.code, ErrorCode.PPU_BUSY)
        self.assertEqual(self.names(), ["pending"])

    def test_no_safe_candidate_backpressures_without_deleting_evidence(self):
        self.output.max_receipts = 1
        path = self.receipt("pending", state="failed", age=60, ack=False)
        before = (path / "result.json").read_bytes()
        with self.assertRaises(PlasmaError):
            self.output.maintain_receipts(admission=True, now=self.now)
        self.assertEqual((path / "result.json").read_bytes(), before)

    def test_admission_cost_is_bounded_by_live_receipts_not_history(self):
        import os
        from unittest.mock import patch
        self.output.maintain_receipts(now=self.now)
        for index in range(40):
            self.receipt(f"hist-{index:03d}", "failed" if index % 4 == 0 else "success")
        self.receipt("pending", ack=False)
        scanned, real = [], os.scandir

        def counted(path="."):
            scanned.append(Path(path).name)
            return real(path)
        with patch.object(os, "scandir", counted):
            self.output.maintain_receipts(admission=True, now=self.now)
            self.assertEqual(self.output.pending_evidence_ids(), ["pending"])
        self.assertLessEqual(set(scanned), {"pending"})  # neither the store nor any history

    def test_long_term_production_storage_is_bounded(self):
        """14 simulated days: only FAIL diagnostics stay, within the capacity."""
        self.output.max_receipts = 40
        base, peak = self.now, 0
        for hour in range(14 * 24):
            self.now = base + hour * 3600
            for index in range(4):
                self.output.maintain_receipts(admission=True, now=self.now)
                self.receipt(f"job-{hour:04d}-{index}", "failed" if index == 0 else "success")
            self.output.maintain_receipts(now=self.now + 60)
            peak = max(peak, len(self.names()))
        self.assertTrue(30 < peak <= 40, peak)
        self.assertTrue(all(name.startswith(".diag-") for name in self.names()))

    def test_expired_ack_is_not_a_verified_ack(self):
        self.receipt("live", ack=False)
        self.assertEqual(self.ack("never-here"), "EXPIRED")
        self.assertEqual(self.names(), ["live"])  # nothing recorded
        with self.assertRaises(ValueError):
            self.output.acknowledge_evidence("other-ppu", 1, "live", verified_outcome="PASS", **self.ACK)
        self.assertEqual(self.ack("live"), "ACKNOWLEDGED")
        self.assertEqual(self.ack("live"), "EXPIRED")

    def test_package_action_tombstone_of_an_earlier_release_is_never_removed(self):
        from plasma_core.job_logging import atomic_write_json
        legacy = "0123456789abcdef0123456789abcdef"  # trusted root Package Action ID
        marker = self.output.root / legacy / "retired-receipt.json"
        atomic_write_json(marker, {"job_id": legacy, "ack": {
            "ppu_id": "ppu", "site_id": 1, "job_id": legacy, "verified_outcome": "PASS", **self.ACK}})
        before = marker.read_bytes()
        for _ in range(2):
            self.output.maintain_receipts(now=self.now + 400 * 86400)
        self.assertEqual(marker.read_bytes(), before)
        self.assertTrue(self.output.has_record(legacy))  # exact-ID DUPLICATE guard
