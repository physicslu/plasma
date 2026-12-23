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

        async def fail_after_first(frame, peer):
            nonlocal calls
            if frame.metadata.get("operation") == "jobs":
                return await dispatch(frame, peer)
            calls += 1
            if calls == 2:
                raise RuntimeError("fault after first Runtime admission")
            return await dispatch(frame, peer)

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

        async def fail_after_enqueue(frame, peer):
            result = await dispatch(frame, peer)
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
        self.assertFalse(output.evidence_acknowledged(request.job_id))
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
        self.assertEqual(output.terminal_receipt(request.job_id)["state"], "success")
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

    async def test_job_id_outside_admission_window_is_never_enqueued(self):
        import datetime
        client = await self.start_server(enabled_sites=1)
        now = datetime.datetime.now(datetime.timezone.utc)
        cases = {"EXPIRED": (now - datetime.timedelta(hours=1)).strftime("job-%Y%m%d-%H%M%S-0123abcd"),
                 "FUTURE": (now + datetime.timedelta(hours=1)).strftime("job-%Y%m%d-%H%M%S-0123abcd"),
                 "NON_CANONICAL": "job-1"}
        for reason, job_id in cases.items():
            request = reserved_request(self.server.manager, JobRequest(
                site_id=1, operation=Operation.ERASE, job_id=job_id))
            admission = (await client.start_many([request]))["admissions"][0]
            self.assertFalse(admission["accepted"])
            self.assertTrue(admission["not_enqueued"])
            self.assertEqual(admission["error"]["error_code"], ErrorCode.INVALID_ARGUMENT.value)
            self.assertEqual(admission["error"]["context"]["job_id_admission"], reason)
            self.assertFalse(self.server.manager.output.job_directory(job_id).exists())
        self.assertEqual(self.server.manager.registry.all(), [])

    async def test_receipt_cleanup_keeps_replay_protection_after_restart(self):
        import json
        import time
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
        output.maintain_receipts(now=time.time() + 8 * 86400)
        self.assertTrue((output.job_directory(request.job_id) / "retired-receipt.json").exists())
        await self.server.close()
        self.server = None
        client = await self.start_server(enabled_sites=1)
        repeated = JobRequest(site_id=1, operation=Operation.ERASE, job_id=request.job_id)
        response = await client.start_many([repeated])
        self.assertFalse(response["admissions"][0]["accepted"])
        self.assertEqual(response["admissions"][0]["error"]["error_code"], ErrorCode.DUPLICATE_JOB.value)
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
    def setUp(self):
        import datetime
        from plasma_core.job_logging import OutputManager
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        # The Runtime's durable rollback guard (CR01) is wired by SiteManager.
        self.output = OutputManager(Path(self.temporary.name) / "ppu", replay_guard=lambda: True)
        self.now = datetime.datetime(2026, 12, 6, tzinfo=datetime.timezone.utc).timestamp()

    def receipt(self, job_id, state="success", age=0, ack=True, safe=True, backed=True):
        import datetime
        from plasma_core.job_logging import atomic_write_json
        stamp = datetime.datetime.fromtimestamp(self.now - age * 86400,
                    tz=datetime.timezone.utc).isoformat()
        metadata = {"job_id": job_id, "site_id": 1, "operation": "programming",
                    "state": state, "finished_at": stamp, "job_binding": {"ppu_id": "ppu"}}
        self.output.write_state(job_id, metadata)
        atomic_write_json(self.output.job_directory(job_id) / "result.json", {
            **metadata, "details": {"safe_off": safe, "debug": "x" * 4096}})
        if ack:
            self.output.acknowledge_evidence("ppu", 1, job_id,
                verified_outcome="PASS" if state == "success" else "FAIL",
                safe_off_verified=True, debug_evidence_sha256="d" * 64)
            if not safe or not backed:
                path = self.output.job_directory(job_id) / "manager-evidence-ack.json"
                import json
                value = json.loads(path.read_text())
                if not safe:
                    value["safe_off_verified"] = False
                if not backed:
                    value["debug_evidence_sha256"] = ""
                atomic_write_json(path, value)
        return self.output.job_directory(job_id)

    def test_outcome_ttls_and_protected_receipts(self):
        expired = {"pass-old": "success", "fail-old": "failed",
                   "timeout-old": "timeout", "aborted-old": "aborted"}
        for job, state in expired.items():
            self.receipt(job, state, age=8 if state == "success" else 31)
        for job, state, age in (("pass-young", "success", 6), ("fail-young", "failed", 8)):
            self.receipt(job, state, age)
        self.receipt("unacknowledged", age=60, ack=False)
        self.receipt("active", state="running", age=60, ack=False)
        self.receipt("unknown", state="failed", age=60, ack=False)
        self.receipt("unsafe", state="failed", age=60, safe=False)
        self.receipt("not-backed-up", state="failed", age=60, backed=False)
        result = self.output.maintain_receipts(now=self.now)
        self.assertEqual(result["retired"], 4)
        for job in expired:
            self.assertTrue((self.output.job_directory(job) / "retired-receipt.json").exists())
            self.assertFalse((self.output.job_directory(job) / "result.json").exists())
            self.assertTrue(self.output.job_directory(job).exists())  # permanent replay guard
        for job in ("pass-young", "fail-young", "unacknowledged", "active", "unknown", "unsafe", "not-backed-up"):
            self.assertTrue((self.output.job_directory(job) / "result.json").exists())

    def test_job_events_follow_the_receipt_and_leave_with_a_confirmed_pass(self):
        import os
        from unittest.mock import patch
        from plasma_core.job_logging import JobEventLogger
        ack = {"safe_off_verified": True, "debug_evidence_sha256": "d" * 64}

        def job(job_id, state, verified=None, age=0, **env):
            directory = self.receipt(job_id, state, age=age, ack=False)
            JobEventLogger(directory, 1, job_id).event("job_started")
            if verified:
                with patch.dict(os.environ, {"PLASMA_M0_TIMING": "0", **env}):
                    self.output.acknowledge_evidence("ppu", 1, job_id,
                                                     verified_outcome=verified, **ack)
            return directory / "events.jsonl"

        self.assertFalse(job("pass", "success", "PASS").exists())
        self.assertTrue((self.output.root / "pass" / "result.json").exists())
        kept = [job("pass-unacknowledged", "success", age=60),
                job("running", "running", age=60),
                job("unknown", "failed", age=60),
                job("pass-not-confirmed", "success", "FAIL", age=29),
                job("fail-young", "failed", "FAIL", age=29),
                job("pass-diagnosed", "success", "PASS", age=6, PLASMA_M0_TIMING="1")]
        retired = [job("fail-old", "failed", "FAIL", age=31),
                   job("pass-diagnosed-old", "success", "PASS", age=8, PLASMA_M0_TIMING="1")]
        self.assertTrue(all(path.exists() for path in kept + retired))
        self.assertEqual(self.output.maintain_receipts(now=self.now)["retired"], len(retired))
        self.assertTrue(all(path.exists() for path in kept))
        self.assertFalse(any(path.exists() for path in retired))
        # An unremovable trail never fails a durable ACK.
        with patch.object(Path, "unlink", side_effect=OSError("read-only")):
            self.assertTrue(job("pass-stuck", "success", "PASS").exists())
        self.assertTrue(self.output.evidence_acknowledged("pass-stuck"))
        # The trail counts against the Receipt capacity.
        before = self.output.receipt_storage_bytes()
        JobEventLogger(self.output.root / "running", 1, "running").event("x", note="y" * 4096)
        self.assertGreater(self.output.receipt_storage_bytes(), before + 4096)

    def test_pressure_prefers_confirmed_pass_and_then_oldest(self):
        self.output.max_receipts = 2
        self.receipt("older-fail", "failed", age=20)
        self.receipt("older-pass", age=3)
        self.receipt("newer-pass", age=1)
        result = self.output.maintain_receipts(admission=True, now=self.now)
        self.assertEqual(result["retired"], 2)
        self.assertTrue((self.output.job_directory("older-fail") / "result.json").exists())
        self.assertFalse((self.output.job_directory("older-pass") / "result.json").exists())
        self.assertFalse((self.output.job_directory("newer-pass") / "result.json").exists())

    def test_storage_pressure_and_replay_metadata_backpressure(self):
        self.receipt("confirmed", age=1)
        used = self.output.receipt_storage_bytes()
        self.output.max_storage_bytes = used - 1024
        result = self.output.maintain_receipts(admission=True, now=self.now)
        self.assertEqual(result["retired"], 1)
        self.assertLessEqual(result["storage_bytes"], self.output.max_storage_bytes)
        self.output.max_storage_bytes = self.output.receipt_storage_bytes()
        with self.assertRaises(PlasmaError) as caught:
            self.output.maintain_receipts(admission=True, required_bytes=1, now=self.now)
        self.assertEqual(caught.exception.code, ErrorCode.PPU_BUSY)
        self.assertTrue(self.output.job_directory("confirmed").exists())

    def test_no_safe_candidate_backpressures_without_deleting_evidence(self):
        self.output.max_receipts = 1
        path = self.receipt("pending", state="failed", age=60, ack=False)
        before = (path / "result.json").read_bytes()
        with self.assertRaises(PlasmaError):
            self.output.maintain_receipts(admission=True, now=self.now)
        self.assertEqual((path / "result.json").read_bytes(), before)

    def test_receipt_admission_only_recounts_after_cleanup(self):
        from unittest.mock import patch
        from plasma_core.job_logging import OutputManager

        self.receipt("confirmed", age=1)
        self.receipt("pending", ack=False)
        self.output.maintain_receipts(now=self.now)
        counts = []
        lookup = OutputManager.receipt_storage_bytes

        def counted(output):
            used = lookup(output)
            counts.append(used)
            return used

        with patch.object(OutputManager, "receipt_storage_bytes", counted):
            normal = self.output.maintain_receipts(admission=True, now=self.now)
            self.assertEqual(counts, [normal["storage_bytes"]])
            self.assertEqual(normal["retired"], 0)
            self.output.max_receipts = 2
            counts.clear()
            under_pressure = self.output.maintain_receipts(admission=True, now=self.now)
            self.assertEqual(len(counts), 2)
            self.assertGreater(counts[0], counts[1])
            self.assertEqual(counts[1], under_pressure["storage_bytes"])
            self.assertEqual(under_pressure["retired"], 1)
        self.assertTrue((self.output.job_directory("pending") / "result.json").is_file())
        self.assertFalse((self.output.job_directory("confirmed") / "result.json").exists())

    def test_admission_cost_is_bounded_by_live_receipts_not_history(self):
        from unittest.mock import patch
        from plasma_core.job_logging import OutputManager
        self.output.max_receipts = 4
        for index in range(40):
            self.receipt(f"hist-{index:03d}", age=1)
            self.output.maintain_receipts(admission=True, now=self.now)
        retired = {p.parent.name for p in self.output.root.glob("*/retired-receipt.json")}
        self.assertGreaterEqual(len(retired), 36)
        self.receipt("pending", state="failed", ack=False)
        reads = []
        original = OutputManager.evidence_acknowledged
        def counted(output, job_id):
            reads.append(job_id)
            return original(output, job_id)
        with patch.object(OutputManager, "evidence_acknowledged", counted):
            self.output.maintain_receipts(admission=True, now=self.now)
            self.assertEqual(self.output.pending_evidence_ids(), ["pending"])
        self.assertFalse(set(reads) & retired)  # tombstones are never re-read
        # Restart rebuilds the same accounting and keeps every replay guard.
        restarted = OutputManager(self.output.root, max_receipts=4)
        self.assertEqual(restarted.receipt_storage_bytes(), self.output.receipt_storage_bytes())
        self.assertEqual(restarted.pending_evidence_ids(), ["pending"])
        self.assertTrue(all(restarted.job_directory(job).exists() for job in retired))
        # A corrupt tombstone is counted but never cleaned.
        (self.output.job_directory("pending") / "retired-receipt.json").write_text("{")
        restarted.maintain_receipts(now=self.now)
        self.assertTrue((restarted.job_directory("pending") / "result.json").exists())

    def test_crash_during_cleanup_recovers_from_durable_replay_marker(self):
        from unittest.mock import patch
        self.receipt("crash", age=8)
        original = Path.unlink
        def fail(path, *args, **kwargs):
            if path.name == "result.json":
                raise OSError("power-loss boundary")
            return original(path, *args, **kwargs)
        with patch.object(Path, "unlink", fail):
            with self.assertRaises(OSError):
                self.output.maintain_receipts(now=self.now)
        from plasma_core.job_logging import OutputManager
        restarted = OutputManager(self.output.root)
        restarted.maintain_receipts(now=self.now)
        self.assertEqual([p.name for p in restarted.job_directory("crash").iterdir()], ["retired-receipt.json"])
        restarted.acknowledge_evidence("ppu", 1, "crash", verified_outcome="PASS",
            safe_off_verified=True, debug_evidence_sha256="d" * 64)

    # --- PERF-04-03: bounded timestamp replay protection -------------------

    def cid(self, offset_s=0, suffix="0123abcd", at=None):
        import datetime
        stamp = datetime.datetime.fromtimestamp((self.now if at is None else at) + offset_s,
                                                tz=datetime.timezone.utc)
        return stamp.strftime("job-%Y%m%d-%H%M%S-") + suffix

    def rejected(self, job_id, **kwargs):
        with self.assertRaises(PlasmaError) as caught:
            self.output.check_job_admission(job_id, **kwargs)
        self.assertEqual(caught.exception.code, ErrorCode.INVALID_ARGUMENT)
        return caught.exception.context["job_id_admission"]

    def test_admission_window_expired_future_midnight_and_legacy(self):
        import datetime
        from plasma_core.models import new_job_id, job_id_timestamp
        admit = self.output.check_job_admission
        for offset in (0, -899, 299):
            admit(self.cid(offset), now=self.now)
        self.assertEqual(self.rejected(self.cid(-901), now=self.now), "EXPIRED")
        self.assertEqual(self.rejected(self.cid(301), now=self.now), "FUTURE")
        # Same second, distinct random suffix: both admissible (exact IDs differ).
        admit(self.cid(0, "aaaaaaaa"), now=self.now)
        admit(self.cid(0, "bbbbbbbb"), now=self.now)
        # Midnight: the full UTC timestamp is compared, never a day bucket.
        midnight = datetime.datetime(2026, 12, 7, tzinfo=datetime.timezone.utc).timestamp()
        admit(self.cid(-1, at=midnight), now=midnight + 5)
        admit(self.cid(+1, at=midnight), now=midnight - 5)
        self.assertEqual(self.rejected(self.cid(-1, at=midnight), now=midnight + 901), "EXPIRED")
        # Non-canonical IDs: only the trusted root Package Action keeps them.
        for legacy in ("job-1", "0" * 32, "job-20261340-000000-0123abcd",
                       "job-20261206-000000-0123ABCD", "job-٢٠٢٦١٢٠٦-000000-0123abcd"):
            self.assertEqual(self.rejected(legacy, now=self.now), "NON_CANONICAL")
        admit("0" * 32, legacy=True, now=self.now)
        produced = new_job_id()
        self.assertEqual(len(produced), 28)
        self.assertIsNotNone(job_id_timestamp(produced))

    def test_floor_prunes_only_confirmed_records_across_rollback_and_restart(self):
        import json
        from plasma_core.job_logging import OutputManager, REPLAY_FLOOR_FILE, replay_expired
        old, unacked, pressured = self.cid(-8 * 86400, "00000001"), self.cid(-8 * 86400, "00000002"), self.cid(-100, "00000003")
        self.receipt(old, age=8)
        self.receipt(unacked, state="failed", age=60, ack=False)
        self.receipt("legacy-old", age=8)
        self.receipt(pressured, age=0)
        self.output.max_receipts = 2
        self.output.maintain_receipts(admission=True, now=self.now)  # pressure: tombstone in window
        self.assertTrue((self.output.root / pressured / "retired-receipt.json").exists())
        self.output.check_job_admission(self.cid(0, "00000004"), now=self.now)
        self.receipt(self.cid(0, "00000004"), age=0, ack=False)  # newest durably admitted ID
        self.output.maintain_receipts(now=self.now)
        floor = json.loads((self.output.root / REPLAY_FLOOR_FILE).read_text())["replay_floor_utc"]
        self.assertEqual(floor, int(self.now) - 900)
        self.assertFalse((self.output.root / old).exists())  # ACKed + below floor: gone
        self.assertTrue((self.output.root / pressured / "retired-receipt.json").exists())  # in window
        self.assertTrue((self.output.root / unacked / "result.json").exists())  # protected evidence
        self.assertTrue((self.output.root / "legacy-old" / "retired-receipt.json").exists())  # permanent
        # Historical replay, then PPU clock rollback and restart: never re-admitted.
        self.assertEqual(self.rejected(old, now=self.now), "BELOW_REPLAY_FLOOR")
        restarted = OutputManager(self.output.root, replay_guard=lambda: True)
        restarted.maintain_receipts(now=self.now - 8 * 86400)  # rollback never lowers the floor
        with self.assertRaises(PlasmaError) as caught:
            restarted.check_job_admission(old, now=self.now - 8 * 86400)
        self.assertEqual(caught.exception.context["job_id_admission"], "BELOW_REPLAY_FLOOR")
        self.assertEqual(restarted.replay_floor(), floor)
        # Status/Receipt/ACK of the pruned ID stay coherent: 410, and a lost-ACK
        # retry ends as EXPIRED (unverifiable), never as a verified ACK.
        self.assertTrue(replay_expired(restarted.root, old))
        with self.assertRaisesRegex(ValueError, "expired"):
            restarted.terminal_receipt(old)
        self.assertEqual(restarted.acknowledge_evidence("ppu", 1, old, verified_outcome="PASS",
            safe_off_verified=True, debug_evidence_sha256="d" * 64), "EXPIRED")
        self.assertFalse((restarted.root / old).exists())
        self.assertFalse(replay_expired(restarted.root, unacked))
        # Window passes the pressured tombstone: it is pruned after its ACK.
        restarted.check_job_admission(self.cid(1000, "00000005"), now=self.now + 1000)
        restarted.write_state(self.cid(1000, "00000005"), {"job_id": self.cid(1000, "00000005")})
        restarted.maintain_receipts(now=self.now + 1000)
        self.assertFalse((restarted.root / pressured).exists())
        self.assertTrue((restarted.root / unacked / "result.json").exists())

    def test_lone_clock_jump_or_corrupt_floor_cannot_reopen_or_poison(self):
        from plasma_core.job_logging import REPLAY_FLOOR_FILE
        self.receipt(self.cid(0, "00000001"), age=0)
        self.output.maintain_receipts(now=self.now + 365 * 86400)  # PPU-only forward jump
        self.assertEqual(self.output.replay_floor(), int(self.now) - 900)
        self.output.check_job_admission(self.cid(0, "00000002"), now=self.now)  # recovers
        (self.output.root / REPLAY_FLOOR_FILE).write_text("{")
        from plasma_core.job_logging import OutputManager
        with self.assertRaises(PlasmaError) as caught:
            OutputManager(self.output.root).check_job_admission(self.cid(0, "00000003"), now=self.now)
        self.assertEqual(caught.exception.code, ErrorCode.INTERNAL_ERROR)  # fails closed

    def test_crash_during_prune_resumes_and_keeps_rejecting(self):
        import shutil
        from unittest.mock import patch
        from plasma_core.job_logging import OutputManager
        old = self.cid(-8 * 86400)
        self.receipt(old, age=8)
        self.receipt(self.cid(0, "00000002"), age=0, ack=False)
        with patch.object(shutil, "rmtree", side_effect=OSError("power loss")):
            with self.assertRaises(OSError):
                self.output.maintain_receipts(now=self.now)
        self.assertTrue((self.output.root / (".pruned-" + old)).exists())
        restarted = OutputManager(self.output.root, replay_guard=lambda: True)
        restarted.maintain_receipts(now=self.now)
        self.assertEqual(sorted(p.name for p in restarted.root.iterdir()),
                         [self.cid(0, "00000002"), "replay-floor.json"])
        with self.assertRaises(PlasmaError):
            restarted.check_job_admission(old, now=self.now)

    def test_long_term_production_replay_storage_is_bounded(self):
        """RP09: 14 simulated days of ACKed production; storage plateaus."""
        self.output.pass_ttl_days = 1
        self.output.max_receipts = 40  # capacity pressure creates in-window tombstones too
        peak_dirs = peak_bytes = 0
        admitted, base = [], self.now
        for hour in range(14 * 24):
            now = self.now = base + hour * 3600
            for index in range(4):
                job_id = self.cid(index, f"{hour:04x}{index:04x}", at=now)
                self.output.check_job_admission(job_id, now=now)
                self.output.maintain_receipts(admission=True, now=now)
                self.receipt(job_id, age=0)
                admitted.append(job_id)
            self.output.maintain_receipts(now=now + 60)  # periodic maintenance
            peak_dirs = max(peak_dirs, sum(1 for p in self.output.root.iterdir() if p.is_dir()))
            if hour >= 48:
                peak_bytes = max(peak_bytes, self.output.receipt_storage_bytes())
        self.assertEqual(len(admitted), 1344)
        self.assertLessEqual(peak_dirs, 44)  # live cap + one window of tombstones
        self.assertLess(peak_bytes, 44 * 16384)
        for job_id in admitted[:-44]:  # every forgotten ID is still refused
            self.assertIn(self.rejected(job_id, now=base + 14 * 86400),
                          {"BELOW_REPLAY_FLOOR", "EXPIRED"})

    # --- PERF-04-03R review findings ---------------------------------------

    def test_cr04_only_durably_admitted_ids_move_the_floor(self):
        """A window-passing ID that is then rejected, an unpersisted state and a
        looked-up empty directory never advance the floor; restart and clock
        rollback never lower it."""
        from unittest.mock import patch
        from plasma_core import job_logging
        from plasma_core.job_logging import OutputManager, REPLAY_FLOOR_FILE
        rejected = self.cid(0, "0000000a")
        self.output.check_job_admission(rejected, now=self.now)  # later refused
        self.output.maintain_receipts(now=self.now + 3600)
        self.assertEqual(self.output.replay_floor(), 0)
        with patch.object(job_logging, "atomic_write_json", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.output.write_state(self.cid(0, "0000000b"), {"job_id": "x"})
        (self.output.root / self.cid(0, "0000000c")).mkdir(parents=True)  # crash leftover
        self.output.maintain_receipts(now=self.now + 3600)
        restarted = OutputManager(self.output.root, replay_guard=lambda: True)
        restarted.maintain_receipts(now=self.now + 3600)
        self.assertEqual(restarted.replay_floor(), 0)
        self.assertFalse((self.output.root / REPLAY_FLOOR_FILE).exists())
        self.receipt(self.cid(0, "0000000d"), age=0, ack=False)  # durably admitted
        self.output.maintain_receipts(now=self.now + 3600)
        self.assertEqual(self.output.replay_floor(), int(self.now) - 900)
        rolled = OutputManager(self.output.root, replay_guard=lambda: True)
        rolled.maintain_receipts(now=self.now - 86400)  # restart + clock rollback
        self.assertEqual(rolled.replay_floor(), int(self.now) - 900)
        self.output = rolled
        self.assertEqual(self.rejected(self.cid(-901, "0000000e"), now=self.now),
                         "BELOW_REPLAY_FLOOR")

    def test_cr04_floor_persist_failure_prunes_nothing(self):
        from unittest.mock import patch
        from plasma_core import job_logging
        old = self.cid(-8 * 86400, "00000001")
        self.receipt(old, age=8)
        self.receipt(self.cid(0, "00000002"), age=0, ack=False)
        with patch.object(job_logging, "atomic_write_json", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.output.maintain_receipts(now=self.now)
        self.assertEqual(self.output.replay_floor(), 0)
        self.assertTrue((self.output.root / old / "result.json").exists())

    def test_cr01_no_prune_without_durable_rollback_guard(self):
        """Without the Runtime's durable guard the floor keeps tombstones
        (pre-#1667 behaviour); the guard is requested only when a prune is due."""
        calls = []
        self.output.replay_guard = lambda: calls.append(1) or False
        self.receipt(self.cid(0, "00000002"), age=0, ack=False)
        self.output.maintain_receipts(now=self.now)
        self.assertEqual(calls, [])  # nothing below the floor: no guard needed
        old = self.cid(-8 * 86400, "00000001")
        self.receipt(old, age=8)
        self.output.maintain_receipts(now=self.now)
        self.assertEqual(calls, [1])
        self.assertTrue((self.output.root / old / "retired-receipt.json").exists())
        self.output.replay_guard = None
        self.output.maintain_receipts(now=self.now)
        self.assertTrue((self.output.root / old / "retired-receipt.json").exists())
        self.output.replay_guard = lambda: True
        self.output.maintain_receipts(now=self.now)
        self.assertFalse((self.output.root / old).exists())

    def test_cr02_expired_ack_is_not_a_verified_ack(self):
        from plasma_core.job_logging import replay_expired
        ack = dict(verified_outcome="PASS", safe_off_verified=True, debug_evidence_sha256="d" * 64)
        live = self.cid(0, "00000002")
        self.receipt(live, age=0, ack=False)
        self.output.maintain_receipts(now=self.now)
        never = self.cid(-86400, "deadbeef")  # never submitted to this PPU
        self.assertTrue(replay_expired(self.output.root, never))
        self.assertEqual(self.output.acknowledge_evidence("ppu", 1, never, **ack), "EXPIRED")
        self.assertFalse((self.output.root / never).exists())  # nothing recorded
        self.assertEqual(self.output.acknowledge_evidence("ppu", 1, live, **ack), "ACKNOWLEDGED")
        self.assertEqual(self.output.acknowledge_evidence("ppu", 1, live, **ack), "ACKNOWLEDGED")
        with self.assertRaises(ValueError):  # a conflicting ACK is still refused
            self.output.acknowledge_evidence("ppu", 1, live, **{**ack, "debug_evidence_sha256": "e" * 64})

    def test_cr03_legacy_package_action_tombstone_is_never_pruned(self):
        legacy = "0123456789abcdef0123456789abcdef"  # trusted root Package Action ID
        self.receipt(legacy, age=400)
        self.receipt(self.cid(0, "00000002"), age=0, ack=False)
        for _ in range(2):
            self.output.maintain_receipts(now=self.now)
        self.assertGreater(self.output.replay_floor(), 0)
        self.assertEqual([p.name for p in (self.output.root / legacy).iterdir()],
                         ["retired-receipt.json"])
        self.output.check_job_admission(legacy, legacy=True, now=self.now)  # window n/a
        self.assertTrue(self.output.job_directory(legacy).exists())  # exact-ID DUPLICATE guard
