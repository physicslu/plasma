#!/usr/bin/env python3
"""Read-only dual Blue Pill CDC monitor (Linux/SWPC, no third-party packages)."""
import argparse
from collections import deque
import curses
from dataclasses import dataclass, field
from datetime import datetime
import os
from pathlib import Path
import re
import select
import stat
import sys
import termios
import time
import tty

from cdc_probe import HEARTBEAT

SERIAL = re.compile(r"[0-9A-Fa-f]{12}")
MAX_LINE = 128
STALE_SECONDS = 3.0
SCAN_SECONDS = 0.5
REFRESH_SECONDS = 0.25


def stamp():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class Port:
    path: Path
    sysfs: Path
    rdev: int


def discover(root=Path("/sys/class/tty"), dev=Path("/dev")):
    """Return all matching interface-00 ports by serial; never select by order."""
    found = {}
    for entry in root.glob("ttyACM*"):
        try:
            node = (entry / "device").resolve(strict=True)
            interface = next(p for p in (node, *node.parents)
                             if (p / "bInterfaceNumber").is_file())
            if (interface / "bInterfaceNumber").read_text().strip() != "00":
                continue
            usb = next(p for p in interface.parents
                       if (p / "idVendor").is_file() and (p / "idProduct").is_file())
            if ((usb / "idVendor").read_text().strip().lower(),
                (usb / "idProduct").read_text().strip().lower()) != ("cafe", "4001"):
                continue
            serial = (usb / "serial").read_text().strip().upper()
            if not SERIAL.fullmatch(serial):
                continue
            major, minor = map(int, (entry / "dev").read_text().strip().split(":"))
            found.setdefault(serial, []).append(Port(dev / entry.name, node,
                                                      os.makedev(major, minor)))
        except (OSError, ValueError, StopIteration, RuntimeError):
            continue  # Hot unplug can invalidate any sysfs attribute mid-scan.
    return found


def open_port(port):
    fd = os.open(port.path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISCHR(info.st_mode) or info.st_rdev != port.rdev:
            raise OSError("device node changed")
        tty.setraw(fd)
        termios.tcflush(fd, termios.TCIFLUSH)
        return fd
    except BaseException:
        os.close(fd)
        raise


@dataclass
class Channel:
    label: str
    serial: str
    fd: int | None = None
    port: Port | None = None
    state: str = "WAIT_DEVICE"
    total: int = 0
    reconnects: int = 0
    opened: bool = False
    connected_at: float | None = None
    version: str | None = None
    prior_version: str | None = None
    seq: int | None = None
    uptime: int | None = None
    last: float | None = None
    last_rx: str = "-"
    interval: float | None = None
    line: str = "-"
    buffer: bytearray = field(default_factory=bytearray)
    dropping: bool = False
    streak: int = 0

    def transition(self, state, events):
        if state != self.state:
            self.state = state
            events.append(f"{stamp()} {self.label} {state}")

    def clear_live(self):
        self.buffer.clear()
        self.dropping = False
        self.version = self.seq = self.uptime = self.last = self.interval = None
        self.last_rx = self.line = "-"
        self.streak = 0

    def close(self, state, events):
        if self.fd is not None:
            os.close(self.fd)
        self.fd = None
        self.port = None
        self.connected_at = None
        self.clear_live()
        self.transition(state, events)

    def connect(self, port, events, lookup=discover):
        self.transition("CONNECTING", events)
        fd = None
        try:
            fd = open_port(port)
            # Revalidate identity after open, including duplicate serials.
            if lookup().get(self.serial, []) != [port]:
                raise OSError("USB identity changed during open")
        except OSError:
            if fd is not None:
                os.close(fd)
            self.transition("PORT_ERROR", events)
            return
        self.fd, self.port = fd, port
        self.connected_at = time.monotonic()
        self.clear_live()
        if self.opened:
            self.reconnects += 1
            events.append(f"{stamp()} {self.label} RECONNECTED")
        self.opened = True
        self.transition("WAIT_HEARTBEAT", events)

    def reconcile(self, ports, events, lookup=discover):
        if len(ports) != 1:
            self.close("IDENTITY_CONFLICT" if ports else
                       ("DISCONNECTED" if self.opened else "WAIT_DEVICE"), events)
            return
        if self.fd is not None and self.port != ports[0]:
            self.close("DISCONNECTED", events)
        if self.fd is None:
            self.connect(ports[0], events, lookup)

    def accept(self, line, now, events):
        match = HEARTBEAT.fullmatch(line)
        if not match:
            return
        version, sequence, uptime = match.groups()
        sequence, uptime = int(sequence), int(uptime)
        if not (0 <= sequence <= 0xffffffff and 0 <= uptime <= 0xffffffff):
            return
        # Exact duplicates cannot extend liveness. A restart/version change
        # invalidates the current streak; a gap alone does not imply reboot.
        if (version, sequence, uptime) == (self.version, self.seq, self.uptime):
            return
        consecutive = (self.last is not None and version == self.version
                       and 0 < ((sequence - self.seq) & 0xffffffff) < 0x80000000
                       and 0 < ((uptime - self.uptime) & 0xffffffff) < 0x80000000
                       and 0 <= now - self.last <= STALE_SECONDS)
        if consecutive and now > self.last:
            self.interval = now - self.last
            self.streak = min(2, self.streak + 1)
        elif not consecutive:
            self.interval = None
            self.streak = 1
        # Frames read together have the same receive time; retain the live
        # streak but do not invent an interval or prove new timed liveness.
        self.version, self.seq, self.uptime = version, sequence, uptime
        self.last, self.last_rx, self.line = now, stamp(), line
        self.total += 1
        if self.streak == 2:
            if self.prior_version is not None and self.prior_version != version:
                events.append(f"{stamp()} {self.label} FW {self.prior_version} -> {version}")
            self.prior_version = version
            self.transition("RUNNING", events)
        else:
            self.transition("WAIT_HEARTBEAT", events)

    def feed(self, data, now, events):
        # Bound partial frames and discard overlong lines until the delimiter.
        for byte in data:
            if byte == 10:
                if not self.dropping:
                    try:
                        self.accept(self.buffer.decode("ascii").removesuffix("\r"),
                                    now, events)
                    except UnicodeDecodeError:
                        pass
                self.buffer.clear()
                self.dropping = False
            elif not self.dropping:
                if len(self.buffer) == MAX_LINE:
                    self.buffer.clear()
                    self.dropping = True
                else:
                    self.buffer.append(byte)

    def tick(self, now, events):
        reference = self.last if self.last is not None else self.connected_at
        if self.fd is not None and reference is not None and now - reference > STALE_SECONDS:
            self.streak = 0
            self.interval = None
            self.transition("STALE", events)

    def rows(self):
        live = self.state == "RUNNING"
        return [
            f"{self.label}  {self.state}",
            f"USB {self.serial}  {self.port.path.name if self.port else '-'}",
            f"FW v{self.version if live else '-'}   RX {self.total}   reconnect {self.reconnects}",
            f"Seq {self.seq if live else '-'}   uptime {self.uptime if live else '-'} ms",
            f"Interval {f'{self.interval * 1000:.0f}' if live and self.interval is not None else '-'} ms",
            f"Last RX {self.last_rx if live else '-'}",
            self.line if live else "Waiting for fresh heartbeat...",
        ]


def read_ready(channel, flags, events, now):
    if flags & (select.POLLERR | select.POLLHUP | select.POLLNVAL):
        channel.close("DISCONNECTED", events)
        return
    try:
        data = os.read(channel.fd, 4096)
        if data:
            channel.feed(data, now, events)
        else:
            channel.close("DISCONNECTED", events)
    except BlockingIOError:
        pass
    except OSError:
        channel.close("DISCONNECTED", events)


def draw(screen, channels, events, colors=False):
    height, width = screen.getmaxyx()
    screen.erase()

    def put(y, x, text, limit, attr=0):
        if y < height and x < width - 1:
            screen.addnstr(y, x, text, max(0, min(limit, width - x - 1)), attr)

    put(0, 0, "PLASMA CDC HEARTBEAT | Q: Quit", width, curses.A_BOLD)
    put(1, 0, stamp(), width)
    columns = width >= 116
    for i, channel in enumerate(channels):
        x, y = (i * (width // 2), 3) if columns else (0, 3 + 8 * i)
        limit = width // 2 - 1 if columns else width - 1
        for row, line in enumerate(channel.rows()):
            attr = curses.A_BOLD if row in (0, 2) else 0
            if colors and row in (0, 2):
                attr |= curses.color_pair(1 if channel.state == "RUNNING" else 2)
            put(y + row, x, line, limit, attr)
    start = 11 if columns else 19
    put(start, 0, "EVENTS (latest first)", width, curses.A_BOLD)
    for i, event in enumerate(reversed(events)):
        if start + 1 + i >= height:
            break
        put(start + 1 + i, 0, event, width)
    screen.refresh()


def run(screen, channels):
    events = deque(maxlen=100)
    screen.nodelay(True)
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    colors = curses.has_colors()
    if colors:
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_GREEN, -1)
        curses.init_pair(2, curses.COLOR_YELLOW, -1)
    next_scan = next_draw = 0.0
    try:
        while screen.getch() not in (ord("q"), ord("Q")):
            now = time.monotonic()
            if now >= next_scan:
                devices = discover()
                for channel in channels:
                    channel.reconcile(devices.get(channel.serial, []), events)
                next_scan = now + SCAN_SECONDS
            poller = select.poll()
            active = {c.fd: c for c in channels if c.fd is not None}
            for fd in active:
                poller.register(fd, select.POLLIN | select.POLLERR | select.POLLHUP)
            for fd, flags in poller.poll(100):
                read_ready(active[fd], flags, events, time.monotonic())
            now = time.monotonic()
            for channel in channels:
                channel.tick(now, events)
            if now >= next_draw:
                draw(screen, channels, events, colors)
                next_draw = now + REFRESH_SECONDS
    finally:
        for channel in channels:
            channel.close("DISCONNECTED", events)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site1-serial", required=True)
    parser.add_argument("--site2-serial", required=True)
    args = parser.parse_args(argv)
    serials = [args.site1_serial.upper(), args.site2_serial.upper()]
    if not all(SERIAL.fullmatch(s) for s in serials) or serials[0] == serials[1]:
        parser.error("provide two distinct 12-hex USB serial numbers")
    return serials


def main():
    serials = parse_args()
    if sys.platform != "linux":
        raise SystemExit("Run on SWPC Linux (Mac may connect using SSH).")
    curses.wrapper(run, [Channel(f"SITE {i + 1:02}", serial)
                         for i, serial in enumerate(serials)])


if __name__ == "__main__":
    main()
