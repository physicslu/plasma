"""Use open HTTP connections to the Windows Mock PPUs again, for GET only (#1912).

Every closed connection blocks a local TCP port on Windows for about two
minutes, and one connection per question used up most of them. Only reads use
this; every write keeps a connection of its own. A connection has one user at a
time. It is kept only if the PPU offered that and the answer was read to its end
without an error. Nothing is ever sent a second time.
"""
from __future__ import annotations

import ipaddress
import select
import sys
import threading
import time
from http.client import HTTPConnection, HTTPResponse
from typing import Any
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request

IDLE_LIMIT_S = 10.0  # well below the 30 s after which the Mock Gateway hangs up
MAX_IDLE_PER_PPU = 16

_LOCK = threading.Lock()
_IDLE: dict[str, list[tuple[float, HTTPConnection]]] = {}


def applies(request: Request) -> bool:
    """Only reads of a PPU address on this same Windows computer: that is where the Mock runs."""
    if sys.platform != "win32" or request.get_method() != "GET" or request.data is not None:
        return False
    target = urlsplit(request.full_url)
    try:
        return target.scheme == "http" and ipaddress.ip_address(target.hostname or "").is_loopback
    except ValueError:
        return False


def _still_open(connection: HTTPConnection) -> bool:
    # An idle connection has nothing to read. If it has, the PPU hung up (also
    # when it was restarted) or sent something nobody asked for.
    try:
        return not select.select([connection.sock], [], [], 0)[0]
    except (OSError, ValueError):
        return False


def _take(host: str, timeout_s: float) -> HTTPConnection:
    while True:
        with _LOCK:
            idle = _IDLE.get(host)
            since, connection = idle.pop() if idle else (0.0, None)
        if connection is None:
            return HTTPConnection(host, timeout=timeout_s)
        if time.monotonic() - since < IDLE_LIMIT_S and _still_open(connection):
            connection.timeout = timeout_s
            connection.sock.settimeout(timeout_s)
            return connection
        connection.close()


def _give_back(host: str, connection: HTTPConnection) -> None:
    now = time.monotonic()
    with _LOCK:
        _IDLE.setdefault(host, []).append((now, connection))
        dropped = []
        for name, idle in list(_IDLE.items()):
            keep = [item for item in idle if now - item[0] < IDLE_LIMIT_S][-MAX_IDLE_PER_PPU:]
            dropped += [item[1] for item in idle if item not in keep]
            if keep:
                _IDLE[name] = keep
            else:
                del _IDLE[name]
    for old in dropped:
        old.close()


class _Answer:
    def __init__(self, host: str, connection: HTTPConnection, response: HTTPResponse) -> None:
        self._host, self._connection, self._response = host, connection, response
        self.status, self.headers, self.read = response.status, response.headers, response.read

    def __enter__(self) -> "_Answer":
        return self

    def __exit__(self, kind: Any, _error: Any, _trace: Any) -> None:
        # ``sock`` is None if the PPU did not offer to keep the connection.
        complete = (kind is None and self._response.isclosed() and self._response.length == 0
                    and self._connection.sock is not None)
        self._response.close()
        if complete:
            _give_back(self._host, self._connection)
        else:
            self._connection.close()


def open_get(request: Request, timeout_s: float) -> _Answer:
    """Like ``OpenerDirector.open``, but an HTTP error status is returned, not raised."""
    connection = _take(request.host, timeout_s)
    try:
        try:
            connection.request("GET", request.selector,
                               headers={**dict(request.header_items()), "Connection": "keep-alive"})
        except OSError as exc:
            raise URLError(exc) from exc
        return _Answer(request.host, connection, connection.getresponse())
    except BaseException:
        connection.close()
        raise
