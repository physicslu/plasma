"""#1912: Windows ran short of local TCP ports; the Gateway must not waste or reuse them badly."""
from __future__ import annotations

import asyncio
import socket
import threading
import unittest
from unittest import mock

from plasma_client import client as client_module
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_web import gateway_base


class LocalPortTests(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(self._close_idle_loops)

    @staticmethod
    def _close_idle_loops() -> None:
        while not gateway_base._IDLE_LOOPS.empty():
            gateway_base._IDLE_LOOPS.get_nowait().close()

    def test_windows_connects_without_a_local_port_chosen_before(self) -> None:
        bound = []

        class Recording(socket.socket):
            def bind(self, address):
                bound.append(address)
                super().bind(address)

        async def exchange() -> bytes:
            async def answer(reader, writer):
                writer.write(await reader.readexactly(4))
                await writer.drain()
                writer.close()
            server = await asyncio.start_server(answer, "127.0.0.1", 0)
            async with server:
                port = server.sockets[0].getsockname()[1]
                loop = asyncio.get_running_loop()
                with mock.patch.object(client_module.sys, "platform", "win32"), \
                        mock.patch.object(client_module.socket, "socket", Recording), \
                        mock.patch.object(loop, "sock_connect", side_effect=AssertionError("asyncio must not connect")):
                    reader, writer = await client_module._open_connection("127.0.0.1", port, 5.0)
                writer.write(b"ping")
                echoed = await reader.readexactly(4)
                writer.close()
                await writer.wait_closed()
                return echoed

        self.assertEqual(asyncio.run(exchange()), b"ping")
        self.assertEqual(bound, [])

    def test_a_refused_connection_on_windows_is_still_a_connection_failure(self) -> None:
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            client = client_module.PlasmaClient("127.0.0.1", free.getsockname()[1])
            with mock.patch.object(client_module.sys, "platform", "win32"), \
                    self.assertRaises(PlasmaError) as raised:
                asyncio.run(client.status())
        self.assertEqual(raised.exception.code, ErrorCode.CONNECTION_FAILED)

    def test_finished_loops_are_used_again(self) -> None:
        async def current():
            return asyncio.get_running_loop()
        first = gateway_base._run_on_idle_loop(current())
        self.assertIs(gateway_base._run_on_idle_loop(current()), first)

    def test_two_requests_at_once_never_share_a_loop(self) -> None:
        barrier, loops = threading.Barrier(2, timeout=10), []

        async def current():
            loops.append(asyncio.get_running_loop())
            await asyncio.to_thread(barrier.wait)
        threads = [threading.Thread(target=gateway_base._run_on_idle_loop, args=(current(),)) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(len(set(map(id, loops))), 2)

    def test_an_error_keeps_the_loop_but_a_left_over_task_ends_it(self) -> None:
        seen = []

        async def fail():
            seen.append(asyncio.get_running_loop())
            raise OSError("no")

        async def leave_a_task():
            seen.append(asyncio.get_running_loop())
            seen.append(asyncio.ensure_future(asyncio.sleep(3600)))
        with self.assertRaises(OSError):
            gateway_base._run_on_idle_loop(fail())
        gateway_base._run_on_idle_loop(leave_a_task())
        self.assertIs(seen[0], seen[1])
        self.assertTrue(seen[2].cancelled())
        self.assertTrue(seen[1].is_closed())
        self.assertTrue(gateway_base._IDLE_LOOPS.empty())


if __name__ == "__main__":
    unittest.main()
