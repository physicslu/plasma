"""#1912: Windows ran short of local TCP ports; the Gateway must not waste or reuse them badly."""
from __future__ import annotations

import asyncio
import socket
import threading
import unittest
from unittest import mock

from plasma_client import client as client_module
from plasma_core import idle_loops
from plasma_core.errors import ErrorCode, PlasmaError
from plasma_server.mock_ppu import _windows_pipe
from plasma_web import gateway_base


class LocalPortTests(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(self._close_idle_loops)

    @staticmethod
    def _close_idle_loops() -> None:
        while not idle_loops._IDLE.empty():
            idle_loops._IDLE.get_nowait().close()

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
        first = idle_loops.run(current())
        self.assertIs(idle_loops.run(current()), first)

    def test_two_requests_at_once_never_share_a_loop(self) -> None:
        barrier, loops = threading.Barrier(2, timeout=10), []

        async def current():
            loops.append(asyncio.get_running_loop())
            await asyncio.to_thread(barrier.wait)
        threads = [threading.Thread(target=idle_loops.run, args=(current(),)) for _ in range(2)]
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
            idle_loops.run(fail())
        idle_loops.run(leave_a_task())
        self.assertIs(seen[0], seen[1])
        self.assertTrue(seen[2].cancelled())
        self.assertTrue(seen[1].is_closed())
        self.assertTrue(idle_loops._IDLE.empty())

    def test_only_windows_uses_loops_again(self) -> None:
        async def current():
            return asyncio.get_running_loop()
        with mock.patch.object(gateway_base.sys, "platform", "linux"):
            self.assertTrue(gateway_base._run(current()).is_closed())
        self.assertTrue(idle_loops._IDLE.empty())
        with mock.patch.object(gateway_base.sys, "platform", "win32"):
            self.assertFalse(gateway_base._run(current()).is_closed())


class PipeClientLoopTests(unittest.TestCase):
    """The loop rules of the Mock pipe client; a socket pair stands in for the pipe."""

    def setUp(self) -> None:
        self.addCleanup(LocalPortTests._close_idle_loops)
        self.peers: list[socket.socket] = []
        self.addCleanup(lambda: [peer.close() for peer in self.peers])

        async def open_pair(_connection):
            ours, theirs = socket.socketpair()
            theirs.settimeout(10)
            self.peers.append(theirs)
            return await asyncio.open_connection(sock=ours)
        for patch in (mock.patch.object(_windows_pipe.sys, "platform", "win32"),
                      mock.patch.object(_windows_pipe.MockPipeConnection, "_open", open_pair)):
            patch.start()
            self.addCleanup(patch.stop)

    def connect(self, timeout_s: float = 10):
        return _windows_pipe.MockPipeConnection("0" * 32, "runtime", timeout_s=timeout_s)

    def exchange(self, connection) -> bytes:
        self.peers[-1].sendall(b"{}\n")
        return connection.exchange(b"ask\n", 100)

    def test_a_closed_connection_leaves_its_loop_to_the_next_one(self) -> None:
        first = self.connect()
        loop = first._loop
        self.assertEqual(self.exchange(first), b"{}\n")
        first.close()
        self.assertEqual(self.peers[0].recv(100), b"ask\n")
        self.assertEqual(self.peers[0].recv(100), b"")  # the server sees the end at once
        second = self.connect()
        self.assertIs(second._loop, loop)
        self.assertEqual(self.exchange(second), b"{}\n")
        second.close()

    def test_an_open_connection_never_shares_its_loop(self) -> None:
        held, other = self.connect(), self.connect()
        self.assertIsNot(held._loop, other._loop)
        other.close()
        self.assertIsNot(self.connect()._loop, held._loop)

    def test_a_second_close_cannot_touch_the_next_user(self) -> None:
        first = self.connect()
        first.close()
        second = self.connect()
        first.close()
        with self.assertRaises(OSError):
            first.exchange(b"late\n", 100)
        self.assertTrue(idle_loops._IDLE.empty())
        self.assertEqual(self.exchange(second), b"{}\n")
        second.close()

    def test_a_failed_connection_does_not_keep_its_loop(self) -> None:
        silent = self.connect(timeout_s=0.05)
        loop = silent._loop
        with self.assertRaises(TimeoutError):
            silent.exchange(b"ask\n", 100)
        silent.close()
        self.assertEqual(self.peers[0].recv(100), b"ask\n")  # sent once, never again
        self.assertEqual(self.peers[0].recv(100), b"")
        self.assertTrue(loop.is_closed())
        self.assertTrue(idle_loops._IDLE.empty())


if __name__ == "__main__":
    unittest.main()
