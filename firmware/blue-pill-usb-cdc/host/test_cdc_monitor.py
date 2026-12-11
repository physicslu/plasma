import contextlib
import io
from collections import deque
import os
from pathlib import Path
import pty
import select
import tempfile
import unittest
from unittest.mock import patch

from cdc_monitor import Channel, Port, discover, parse_args, read_ready


A = "000000000001"
B = "000000000002"


def heartbeat(version, seq, uptime):
    return f"HB version={version} seq={seq} uptime_ms={uptime}\r\n".encode()


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.events = deque(maxlen=100)
        self.a = Channel("SITE 01", A)
        self.b = Channel("SITE 02", B)
        self.masters = []
        self.addCleanup(self.cleanup_ports)

    def cleanup_ports(self):
        for c in (self.a, self.b):
            c.close("DISCONNECTED", self.events)
        for fd in self.masters:
            os.close(fd)

    def port(self, name):
        master, slave = pty.openpty()
        self.masters.append(master)
        port = Port(Path(os.ttyname(slave)), Path(name), os.fstat(slave).st_rdev)
        os.close(slave)
        return master, port

    def attach(self, channel, port):
        channel.reconcile([port], self.events, lambda: {channel.serial: [port]})
        self.assertIsNotNone(channel.fd)

    def receive(self, channel, master, data, now):
        os.write(master, data)
        poll = select.poll()
        poll.register(channel.fd, select.POLLIN)
        ready = poll.poll(1000)
        self.assertTrue(ready)
        read_ready(channel, ready[0][1], self.events, now)

    def test_two_ports_reconnect_version_and_counters(self):
        ma, pa = self.port("first")
        mb, pb = self.port("second")
        self.attach(self.a, pa)
        self.attach(self.b, pb)
        self.receive(self.a, ma, heartbeat("0.1", 1, 500), 1.0)
        self.assertEqual(self.a.state, "WAIT_HEARTBEAT")
        self.receive(self.a, ma, heartbeat("0.1", 2, 1000), 1.5)
        self.receive(self.b, mb, heartbeat("0.2", 1, 1000), 1.5)
        self.receive(self.b, mb, heartbeat("0.2", 2, 2000), 2.5)
        self.assertEqual((self.a.state, self.b.state), ("RUNNING", "RUNNING"))
        self.assertEqual(self.a.interval, 0.5)
        self.assertEqual(self.b.interval, 1.0)
        self.assertEqual(self.b.total, 2)
        self.assertNotEqual(self.b.last_rx, "-")
        os.close(ma)
        self.masters.remove(ma)
        poll = select.poll()
        poll.register(self.a.fd, select.POLLIN | select.POLLHUP | select.POLLERR)
        ready = poll.poll(1000)
        self.assertTrue(ready)
        read_ready(self.a, ready[0][1], self.events, 2.6)
        self.assertEqual(self.a.state, "DISCONNECTED")
        self.assertEqual(self.b.state, "RUNNING")
        self.assertIsNone(self.a.version)
        ma2, pa2 = self.port("third")
        self.attach(self.a, pa2)
        self.assertEqual(self.a.reconnects, 1)
        self.receive(self.a, ma2, heartbeat("0.2", 1, 1000), 3.0)
        self.assertEqual(self.a.state, "WAIT_HEARTBEAT")
        self.receive(self.a, ma2, heartbeat("0.2", 2, 2000), 4.0)
        self.assertEqual((self.a.version, self.a.total, self.a.state),
                         ("0.2", 4, "RUNNING"))
        self.assertTrue(any("FW 0.1 -> 0.2" in e for e in self.events))
        self.b.tick(6.0, self.events)
        self.assertEqual(self.b.state, "STALE")
        self.assertNotIn("v0.2", self.b.rows()[2])

    def test_fragment_invalid_duplicate_overflow_and_reset(self):
        self.a.feed(b"HB version=0.1 seq=1", 1, self.events)
        self.assertEqual(self.a.total, 0)
        self.a.feed(b" uptime_ms=500\r\n", 1, self.events)
        self.a.feed(heartbeat("0.1", 1, 500), 2, self.events)
        self.a.feed(b"\xff\n" + b"x" * 2000 + b"\n", 2, self.events)
        self.assertEqual(self.a.total, 1)
        self.assertLessEqual(len(self.a.buffer), 128)
        self.a.feed(heartbeat("0.1", 2, 1000), 2, self.events)
        self.assertEqual(self.a.state, "RUNNING")
        self.a.feed(heartbeat("0.1", 1, 100), 3, self.events)
        self.assertEqual(self.a.state, "WAIT_HEARTBEAT")
        self.a.feed(heartbeat("0.1", 2, 600), 4, self.events)
        self.assertEqual(self.a.state, "RUNNING")

    def test_silent_connection_and_coalesced_frames(self):
        _, pa = self.port("first")
        self.attach(self.a, pa)
        start = self.a.connected_at
        self.a.tick(start + 3.1, self.events)
        self.assertEqual(self.a.state, "STALE")
        self.a.feed(heartbeat("0.1", 1, 500) + heartbeat("0.1", 2, 1000),
                    start + 4, self.events)
        self.assertEqual(self.a.state, "WAIT_HEARTBEAT")
        self.a.feed(heartbeat("0.1", 3, 1500), start + 4.5, self.events)
        self.assertEqual(self.a.state, "RUNNING")
        self.a.feed(heartbeat("0.1", 4, 2000) + heartbeat("0.1", 5, 2500),
                    start + 5.5, self.events)
        self.assertEqual(self.a.state, "RUNNING")
        self.assertEqual(self.a.total, 5)

    def test_duplicate_and_open_failure_do_not_select_other_port(self):
        _, pa = self.port("first")
        _, pb = self.port("second")
        self.attach(self.a, pa)
        self.a.reconcile([pa, pb], self.events)
        self.assertEqual(self.a.state, "IDENTITY_CONFLICT")
        self.assertIsNone(self.a.fd)
        with patch("cdc_monitor.open_port", side_effect=PermissionError):
            self.a.reconcile([pa], self.events)
        self.assertEqual(self.a.state, "PORT_ERROR")
        self.assertIsNone(self.a.fd)

    def test_identity_change_after_open_closes_fd(self):
        _, pa = self.port("first")
        self.a.reconcile([pa], self.events, lambda: {B: [pa]})
        self.assertEqual(self.a.state, "PORT_ERROR")
        self.assertIsNone(self.a.fd)

    def test_cli_rejects_duplicate_or_bad_serial(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parse_args(["--site1-serial", A, "--site2-serial", A])
            with self.assertRaises(SystemExit):
                parse_args(["--site1-serial", "bad", "--site2-serial", B])
        self.assertEqual(parse_args(["--site1-serial", A, "--site2-serial", B]), [A, B])

    def test_discovery_filters_vid_pid_interface_and_keeps_duplicates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tty = root / "tty"
            tty.mkdir()
            for i, (serial, vid, interface) in enumerate(
                [(A, "cafe", "00"), (B, "cafe", "00"), (A, "cafe", "00"),
                 (B, "ffff", "00"), (B, "cafe", "01")]
            ):
                usb = root / f"usb{i}"
                usb.mkdir()
                for key, value in (("serial", serial), ("idVendor", vid),
                                   ("idProduct", "4001")):
                    (usb / key).write_text(value)
                intf = usb / "interface"
                intf.mkdir()
                (intf / "bInterfaceNumber").write_text(interface)
                entry = tty / f"ttyACM{i}"
                entry.mkdir()
                (entry / "device").symlink_to(intf, target_is_directory=True)
                (entry / "dev").write_text(f"166:{i}")
            found = discover(tty, root / "dev")
            self.assertEqual(len(found[A]), 2)
            self.assertEqual(len(found[B]), 1)
            self.assertEqual(found[B][0].path.name, "ttyACM1")


if __name__ == "__main__":
    unittest.main()
