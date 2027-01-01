"""Windows Mock Gateway: keep a connection open after a GET if the client asks (#1912).

The Gateway of a real PPU does not use this. Writes, requests with a body and
clients that do not ask for it are answered and closed as before.
"""
from __future__ import annotations

import threading
from typing import Any

IDLE_LIMIT_S = 30.0
MAX_KEPT = 32  # every kept connection holds one thread of the Gateway process

_SLOTS_LOCK = threading.Lock()


class KeptReadsMixin:
    # Head and body of an answer are two writes. On a connection that stays
    # open the second would otherwise wait for a delayed acknowledgement.
    disable_nagle_algorithm = True
    _kept = False     # this connection holds one of the slots
    _offer = False    # the current request may keep the connection
    _answered = False
    _kept_count = 0   # per Gateway class, that is per Mock PPU

    def handle_one_request(self) -> None:
        self._offer = self._answered = False
        if self._kept:
            self.connection.settimeout(IDLE_LIMIT_S)
            try:
                waiting = self.rfile.peek(1)
            except OSError:  # idle for too long, or the client is gone
                waiting = b""
            self.close_connection = True
            if not waiting:
                return
            self.connection.settimeout(None)
        super().handle_one_request()

    def parse_request(self) -> bool:
        valid = super().parse_request()
        self._offer = bool(
            valid and self.command == "GET"
            and self.headers.get("Connection", "").strip().lower() == "keep-alive"
            and "Content-Length" not in self.headers and "Transfer-Encoding" not in self.headers)
        self.close_connection = True
        return valid

    def send_error(self, *args: Any, **kwargs: Any) -> None:
        self._offer = False
        super().send_error(*args, **kwargs)

    def end_headers(self) -> None:
        if self._offer and not self._answered and self._hold():
            self.send_header("Connection", "keep-alive")
        else:
            self.close_connection = True
        self._answered = True
        super().end_headers()

    def _hold(self) -> bool:
        with _SLOTS_LOCK:
            if not self._kept and type(self)._kept_count < MAX_KEPT:
                type(self)._kept_count += 1
                self._kept = True
            return self._kept

    def finish(self) -> None:
        try:
            super().finish()
        finally:
            with _SLOTS_LOCK:
                if self._kept:
                    type(self)._kept_count -= 1
                    self._kept = False
