"""#1912 step 2: the Manager uses connections to the Windows Mock PPUs again, for reads only."""
from __future__ import annotations

import socket
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest import mock
from urllib.request import Request

from plasma_manager import kept_connections as kept
from plasma_manager.client import PPUHttpClient, PPUHTTPError, PPUTransportError
from plasma_server import mock_fleet_role
from plasma_server.mock_fleet_role.kept_reads import KeptReadsMixin
from plasma_web import gateway_base, gateway_phase3


class _Plain(BaseHTTPRequestHandler):
    """A Gateway without the offer, like the one of a real PPU."""

    def log_message(self, *_args):
        pass

    def setup(self):
        super().setup()
        self.server.opened.append(self.connection)

    def _reply(self):
        self.server.seen.append((self.command, self.path, self.connection))
        mode = self.server.mode.pop(0) if self.server.mode else "ok"
        if mode == "silent":
            self.server.release.wait(10)
            self.close_connection = True
            return
        if mode == "meet":
            self.server.barrier.wait(10)
        body = b'{"ok": true}'
        self.send_response(503 if mode == "503" else 200)
        self.send_header("Content-Length", str(len(body) + (5 if mode == "cut" else 0)))
        self.end_headers()
        self.wfile.write(body)
        if mode == "cut":
            self.close_connection = True

    do_GET = _reply

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self._reply()


class _Keeps(KeptReadsMixin, _Plain):
    pass


class KeptConnectionTests(unittest.TestCase):
    def setUp(self):
        windows = mock.patch.object(kept, "sys", SimpleNamespace(platform="win32"))
        windows.start()
        self.addCleanup(windows.stop)
        self.addCleanup(self._forget)
        self.server = self._serve(_Keeps)
        self.client = self._client(self.server)

    @staticmethod
    def _forget():
        for idle in kept._IDLE.values():
            for _since, connection in idle:
                connection.close()
        kept._IDLE.clear()

    @staticmethod
    def _idle():
        return sum(len(idle) for idle in kept._IDLE.values())

    def _serve(self, handler, port=0):
        server = ThreadingHTTPServer(("127.0.0.1", port), type("Handler", (handler,), {}))
        server.seen, server.opened, server.mode = [], [], []
        server.release, server.barrier = threading.Event(), threading.Barrier(2)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(self._stop, server, thread)
        return server

    @staticmethod
    def _stop(server, thread=None):
        server.release.set()
        server.shutdown()
        server.server_close()

    @staticmethod
    def _client(server, timeout_s=5.0):
        return PPUHttpClient(f"http://127.0.0.1:{server.server_port}", timeout_s=timeout_s)

    def _get(self, **kwargs):
        return self.client.relay("GET", "/api/status", headers={}, body=None,
                                 **{"timeout_s": 5.0, "max_response_bytes": 1024, **kwargs})

    def test_reads_share_one_connection_one_after_the_other(self):
        for _ in range(5):
            self.assertEqual(self.client.status(), (200, {"ok": True}))
            self.assertEqual(self._get()[0], 200)
        self.assertEqual((len(self.server.seen), len(self.server.opened)), (10, 1))

    def test_every_write_has_its_own_connection_and_is_sent_once(self):
        self._get()
        for _ in range(3):
            self.client.relay("POST", "/api/jobs", headers={}, body=b"{}", timeout_s=5.0,
                              max_response_bytes=1024)
        self._get()
        writes = [seen[2] for seen in self.server.seen if seen[0] == "POST"]
        reads = {seen[2] for seen in self.server.seen if seen[0] == "GET"}
        self.assertEqual((len(writes), len(set(writes)), len(reads)), (3, 3, 1))
        self.assertFalse(reads & set(writes))

    def test_a_ppu_that_does_not_offer_it_works_as_before(self):
        server = self._serve(_Plain)
        client = self._client(server)
        for _ in range(3):
            self.assertEqual(client.status()[0], 200)
        self.assertEqual(len(server.opened), 3)
        self.assertEqual(self._idle(), 0)

    def test_it_applies_only_to_reads_on_the_same_windows_computer(self):
        url = "http://127.0.80.1:18080/api/status"
        self.assertTrue(kept.applies(Request(url)))
        for other in (Request(url, method="POST"), Request(url, data=b"{}", method="GET"),
                      Request("http://192.168.1.20:18080/api/status"),
                      Request("http://plasma-z2:18080/api/status"),
                      Request("https://127.0.0.1/api/status")):
            self.assertFalse(kept.applies(other), other.full_url)
        for system in ("linux", "darwin"):
            with mock.patch.object(kept, "sys", SimpleNamespace(platform=system)):
                self.assertFalse(kept.applies(Request(url)))

    def test_a_restarted_ppu_is_noticed_before_anything_is_sent(self):
        self._get()
        port = self.server.server_port
        self._stop(self.server)
        for connection in self.server.opened:
            connection.shutdown(socket.SHUT_RDWR)
        time.sleep(0.1)
        new = self._serve(_Keeps, port)
        self.assertEqual(self._get()[0], 200)
        self.assertEqual((len(self.server.seen), len(new.seen)), (1, 1))

    def test_a_silent_ppu_ends_in_the_time_limit_and_is_not_asked_again(self):
        self._get()
        self.server.mode = ["silent"]
        started = time.monotonic()
        with self.assertLogs("plasma_manager.client", level="WARNING"), \
                self.assertRaises(PPUTransportError):
            self._get(timeout_s=0.3)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(len(self.server.seen), 2)
        self.assertEqual(self._idle(), 0)
        self._get()
        self.assertEqual((len(self.server.seen), len(self.server.opened)), (3, 2))

    def test_a_cut_answer_is_an_error_and_the_connection_is_dropped(self):
        self._get()
        self.server.mode = ["cut", "ok", "cut"]
        with self.assertRaises(PPUHTTPError):
            self.client.status()
        self.assertEqual((len(self.server.seen), self._idle()), (2, 0))
        self._get()
        self._get()  # a relay passes on what it got, as before
        self.assertEqual((len(self.server.seen), self._idle()), (4, 0))

    def test_an_answer_that_is_not_read_to_its_end_is_not_kept(self):
        with self.assertRaisesRegex(PPUHTTPError, "exceeds"):
            self._get(max_response_bytes=3)
        self.assertEqual(self._idle(), 0)

    def test_an_error_status_is_passed_on_unchanged(self):
        self.server.mode = ["503"]
        self.assertEqual((self._get()[0], self._get()[0]), (503, 200))
        self.assertEqual(len(self.server.opened), 1)

    def test_a_refused_connection_is_still_a_transport_error(self):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            client = PPUHttpClient(f"http://127.0.0.1:{free.getsockname()[1]}", timeout_s=1.0)
            with self.assertRaisesRegex(PPUTransportError, "urlopen error"):
                client.status()

    def test_two_reads_at_once_never_share_a_connection(self):
        self._get()
        self.server.mode, answers = ["meet", "meet"], []
        threads = [threading.Thread(target=lambda: answers.append(self._get()[0])) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(answers, [200, 200])
        self.assertEqual(len({seen[2] for seen in self.server.seen[1:]}), 2)

    def test_old_and_surplus_connections_are_closed(self):
        self._get()
        with mock.patch.object(kept, "IDLE_LIMIT_S", 0.0):
            self._get()
        self.assertEqual(len(self.server.opened), 2)
        self.assertEqual(self._idle(), 0)
        with mock.patch.object(kept, "MAX_IDLE_PER_PPU", 1):
            self.server.mode = ["meet", "meet"]
            threads = [threading.Thread(target=self._get) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
        self.assertEqual(self._idle(), 1)


class MockGatewayTests(unittest.TestCase):
    """The offer itself, with the real Gateway handler behind it."""

    def setUp(self):
        self.handler = type("Gateway", (KeptReadsMixin, gateway_base.PlasmaWebHandler), {})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02},
                         daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def _open(self):
        connection = socket.create_connection(self.server.server_address, timeout=5)
        self.addCleanup(connection.close)
        return connection

    @staticmethod
    def _ask(connection, head, body=b""):
        """Send one request; return (head of the answer, is the connection still open)."""
        connection.sendall(head.encode() + b"\r\n\r\n" + body)
        raw = b""
        while b"\r\n\r\n" not in raw:
            raw += connection.recv(4096)
        answer, rest = raw.split(b"\r\n\r\n", 1)
        length = next(int(line.split(b":")[1]) for line in answer.split(b"\r\n")
                      if line.lower().startswith(b"content-length"))
        while len(rest) < length:
            rest += connection.recv(4096)
        connection.settimeout(0.3)
        try:
            still_open = connection.recv(1) != b""
        except TimeoutError:
            still_open = True
        except ConnectionError:
            still_open = False
        connection.settimeout(5)
        return answer, still_open

    LIVE = "GET /api/health/live HTTP/1.1\r\nHost: x"

    def test_only_a_read_that_asks_for_it_keeps_the_connection(self):
        connection = self._open()
        for _ in range(3):
            answer, still_open = self._ask(connection, self.LIVE + "\r\nConnection: keep-alive")
            self.assertTrue(still_open)
            self.assertIn(b"Connection: keep-alive", answer)
        for head, body in ((self.LIVE, b""), (self.LIVE + "\r\nConnection: close", b""),
                           (self.LIVE + "\r\nConnection: keep-alive\r\nContent-Length: 2", b"{}"),
                           ("POST /api/nothing HTTP/1.1\r\nHost: x\r\nConnection: keep-alive\r\n"
                            "Content-Length: 2", b"{}")):
            answer, still_open = self._ask(self._open(), head, body)
            self.assertFalse(still_open, head)
            self.assertNotIn(b"keep-alive", answer)

    def test_a_write_on_a_kept_connection_closes_it(self):
        connection = self._open()
        self._ask(connection, self.LIVE + "\r\nConnection: keep-alive")
        self.assertFalse(self._ask(connection, "POST /api/nothing HTTP/1.1\r\nHost: x\r\n"
                                   "Connection: keep-alive\r\nContent-Length: 2", b"{}")[1])

    def test_idle_connections_end_and_their_number_is_limited(self):
        module = "plasma_server.mock_fleet_role.kept_reads"
        with mock.patch(f"{module}.MAX_KEPT", 1), mock.patch(f"{module}.IDLE_LIMIT_S", 1.0):
            first, keep = self._open(), self.LIVE + "\r\nConnection: keep-alive"
            self.assertTrue(self._ask(first, keep)[1])
            self.assertFalse(self._ask(self._open(), keep)[1])
            first.settimeout(5)
            self.assertEqual(first.recv(1), b"")
            end = time.monotonic() + 5
            while self.handler._kept_count and time.monotonic() < end:
                time.sleep(0.02)
            self.assertEqual(self.handler._kept_count, 0)
            self.assertTrue(self._ask(self._open(), keep)[1])

    def test_only_the_windows_mock_makes_the_offer(self):
        self.assertFalse(issubclass(gateway_phase3.Phase3PlasmaWebHandler, KeptReadsMixin))
        for system, expected in (("nt", True), ("posix", False)):
            handlers = []
            with mock.patch.object(mock_fleet_role, "os", SimpleNamespace(name=system)), \
                    mock.patch.object(mock_fleet_role, "gateway_command", return_value=[]), \
                    mock.patch.object(gateway_phase3, "main",
                                      side_effect=lambda handler_class, argv: handlers.append(handler_class)), \
                    self.assertRaises(mock_fleet_role.MockPPUError):
                mock_fleet_role.run_gateways(((SimpleNamespace(alias="mock-ppu-01"), None),))
            self.assertEqual([issubclass(item, KeptReadsMixin) for item in handlers], [expected])


if __name__ == "__main__":
    unittest.main()
